"""Budget-based buyback estimates, durable rhythm events and a Feishu outbox."""
import base64
import hashlib
import hmac
import json
import os
import sqlite3
import subprocess
import time
from contextlib import closing
from datetime import datetime, timedelta, timezone
from decimal import Decimal, localcontext
from functools import lru_cache
from statistics import median

import requests

BJ = timezone(timedelta(hours=8))
WINDOW = 20
MIN_SAMPLES = 5
PAUSE_FLOOR = 300
DISCLAIMER = (
    "时间仅为历史链上数据的条件预估，不是官方承诺或投资建议，也不保证回购执行或收益。"
    "回购可随时暂停、调整金额或间隔；新增资金、资金转出、税款结算、币价/滑点及数据延迟均可能改变结果。"
    "项目账面差额不等于钱包可用余额；请独立核实并自行判断、承担风险。"
)


def timestamp(value):
    return int(datetime.strptime(value, "%Y-%m-%d %H:%M:%S").replace(tzinfo=BJ).timestamp())


def clock_text(value):
    return datetime.fromtimestamp(float(value), BJ).strftime("%Y-%m-%d %H:%M:%S")


def project_key(project):
    return f"{project['chain']}:{project['ca'].lower()}:{project['collector'].lower()}"


def buybacks(result):
    # A transaction is one observation, even if an imported report repeats a row.
    unique = {r["tx"]: r for r in result["evidence"] if r["kind"].startswith("回购")}
    return sorted((dict(r, timestamp=timestamp(r["time"])) for r in unique.values()),
                  key=lambda r: (r["timestamp"], r["tx"]))


def quantile(values, fraction):
    values = sorted(values)
    position = Decimal(str(fraction)) * (len(values) - 1)
    left = int(position)
    right = min(left + 1, len(values) - 1)
    return values[left] + (values[right] - values[left]) * (position - left)


def estimate(result):
    with localcontext() as context:
        context.prec = 60
        series = buybacks(result)
        snapshot = timestamp(result["window"]["snapshot"])
        totals = result["totals"]
        gap_budget = Decimal(totals["tax_received"]) - Decimal(totals["buyback_spent"])
        remaining = max(Decimal(0), gap_budget)
        model = {
            "status": "not_started", "label": "尚未观察到回购", "samples": len(series),
            "budget_gap": str(gap_budget), "remaining_model_budget": str(remaining),
            "budget_basis": "仅假设：税期实收全部用于本项目回购，减去已识别回购支出；不是实际可用余额",
            "currency": totals["currency"], "first": None, "last": None,
            "budget_status": "mismatch" if gap_budget < 0 else "exhausted" if not remaining else "positive",
            "median_spend": None, "median_tokens": None, "median_interval_seconds": None,
            "spend_per_hour": None, "conditional_seconds": None, "remaining_seconds": None,
            "range_seconds": None, "estimated_end": None, "equivalent_batches": None,
            "pause_threshold_seconds": None, "quiet_seconds": None, "confidence": "不可估算",
            "elapsed_seconds": 0, "tax_still_collecting": not result["window"]["finished"],
            "disclaimer": DISCLAIMER,
        }
        if not series:
            return model
        model.update(first=series[0]["time"], last=series[-1]["time"], last_tx=series[-1]["tx"],
                     last_timestamp=series[-1]["timestamp"],
                     elapsed_seconds=series[-1]["timestamp"] - series[0]["timestamp"],
                     quiet_seconds=max(0, snapshot - series[-1]["timestamp"]))
        phase_start = 0
        old_interval = None
        for i in range(5, len(series)):
            recent_gaps = [series[j]["timestamp"] - series[j - 1]["timestamp"]
                           for j in range(max(1, i - WINDOW), i) if series[j]["timestamp"] > series[j - 1]["timestamp"]]
            if recent_gaps:
                old_interval = median(recent_gaps)
                if series[i]["timestamp"] - series[i - 1]["timestamp"] >= max(PAUSE_FLOOR, old_interval * 3):
                    phase_start = i
        phase = series[phase_start:]
        model["phase_samples"] = len(phase)
        tail = phase[-WINDOW - 1:]
        # Same-second bursts cannot establish a recurring cadence.
        intervals = [Decimal(b["timestamp"] - a["timestamp"]) for a, b in zip(tail, tail[1:])
                     if b["timestamp"] > a["timestamp"]]
        if len(phase) < MIN_SAMPLES or len(intervals) < MIN_SAMPLES - 1:
            model.update(status="insufficient", label="回购样本不足，暂不估算")
            if phase_start:
                model["label"] = "长间断后刚恢复，新一段回购样本不足，暂不估算"
                threshold = max(PAUSE_FLOOR, int((old_interval or PAUSE_FLOOR) * 3))
                model["pause_threshold_seconds"] = threshold
                if model["quiet_seconds"] >= threshold:
                    model.update(status="paused", label="恢复后再次长时间未见回购（新段样本不足）")
            return model
        spends = [Decimal(r["amount"]) for r in tail[-WINDOW:]]
        tokens = [Decimal(r.get("tokens", "0")) for r in tail[-WINDOW:]]
        amount, interval = median(spends), median(intervals)
        if amount <= 0 or interval <= 0:
            model.update(status="insufficient", label="无法识别有效的固定节奏")
            return model
        rate = amount / interval
        rates = [Decimal(b["amount"]) / (b["timestamp"] - a["timestamp"])
                 for a, b in zip(tail, tail[1:]) if b["timestamp"] > a["timestamp"]]
        slow, fast = min(quantile(rates, .1), rate), max(quantile(rates, .9), rate)
        spend_mad = median([abs(x - amount) for x in spends]) / amount
        gap_mad = median([abs(x - interval) for x in intervals]) / interval
        confidence = "较稳定（仍为预估）" if len(intervals) >= 9 and max(spend_mad, gap_mad) <= Decimal("0.2") else "样本少或节奏波动，可信度较低"
        threshold = max(PAUSE_FLOOR, int(interval * 3))
        seconds = remaining * interval / amount
        model.update(median_spend=str(amount), median_tokens=str(median(tokens)),
                     used_samples=len(spends),
                     median_interval_seconds=float(interval), spend_per_hour=str(amount * 3600 / interval),
                     conditional_seconds=float(seconds),
                     range_seconds=[float(remaining / fast), float(remaining / slow)],
                     equivalent_batches=str(remaining / amount), confidence=confidence,
                     pause_threshold_seconds=threshold)
        if gap_budget < 0:
            model.update(status="budget_mismatch", label="回购已超出已识别税收，资金口径不足以推算",
                         conditional_seconds=None, range_seconds=None, equivalent_batches=None)
        if model["quiet_seconds"] >= threshold:
            model.update(status="paused", label="疑似暂停 / 未见按原节奏继续回购")
        elif gap_budget < 0:
            pass
        elif not remaining:
            model.update(status="budget_used", label="账面税收差额已耗尽，无法确认是否还有其他资金")
        else:
            model.update(status="active", label="近期仍有回购（条件预估）",
                         remaining_seconds=float(seconds), estimated_end=clock_text(snapshot + seconds))
        return model


def event(kind, row, message, metric=""):
    return {"type": kind, "tx": row["tx"], "time": row["time"],
            "timestamp": row["timestamp"], "metric": metric, "message": message}


def history_events(result):
    with localcontext() as context:
        context.prec = 60
        return _history_events(result)


def _history_events(result):
    series = buybacks(result)
    events = []
    latches = {}
    currency = result["totals"]["currency"]
    specs = ((f"{currency}支出", "amount", currency), ("代币到手数量", "tokens", result["project"]["symbol"]),
             ("间隔", "gap", "秒"))
    for index, row in enumerate(series):
        if index < MIN_SAMPLES:
            continue
        for metric, field, unit in specs:
            def values(begin, end):
                if field == "gap":
                    return [Decimal(series[j]["timestamp"] - series[j - 1]["timestamp"])
                            for j in range(max(1, begin), end)
                            if series[j]["timestamp"] > series[j - 1]["timestamp"]]
                return [Decimal(r.get(field, "0")) for r in series[begin:end]]
            prior = values(max(0, index - WINDOW), index)
            current = (Decimal(row["timestamp"] - series[index - 1]["timestamp"])
                       if field == "gap" else Decimal(row.get(field, "0")))
            if len(prior) < MIN_SAMPLES - 1:
                continue
            baseline = median(prior)
            if baseline <= 0:
                continue
            # 50% deviation avoids normal batch jitter; interval jitter also needs >10 seconds.
            def record(item, reference):
                direction = 1 if current > reference else -1
                latch = latches.get(field)
                if not latch or direction != latch[0] or (latch[1] > 0 and abs(current / latch[1] - 1) >= Decimal("0.3")):
                    events.append(item)
                    latches[field] = (direction, current)
            if abs(current / baseline - 1) >= Decimal("0.5") and (field != "gap" or abs(current - baseline) > 10):
                suffix = "；币价/滑点也会影响到手数量，不等于回购预算调整" if field == "tokens" else ""
                record(event("单笔节奏偏离", row,
                             f"{metric} {current:,.4f}{unit}，此前中位数 {baseline:,.4f}{unit}（偏离≥50%）{suffix}", field), baseline)
                continue
            # Three consecutive observations shifted >=30%, relative to a separate earlier baseline.
            if index < 8:
                if abs(current / baseline - 1) < Decimal("0.2"):
                    latches.pop(field, None)
                continue
            old = values(max(0, index - WINDOW - 2), index - 2)
            recent = values(index - 2, index + 1)
            if len(old) < 5 or len(recent) < 3:
                continue
            reference = median(old)
            if reference <= 0:
                continue
            changes = [v / reference - 1 for v in recent]
            if all(v >= Decimal("0.3") for v in changes) or all(v <= Decimal("-0.3") for v in changes):
                if field == "gap" and abs(median(recent) - reference) <= 10:
                    continue
                suffix = "；也可能由币价/滑点变化造成" if field == "tokens" else ""
                record(event("持续节奏变化", row,
                             f"{metric}连续3笔偏离此前节奏≥30%：{reference:,.4f} → {median(recent):,.4f}{unit}{suffix}", field), reference)
            elif abs(current / baseline - 1) < Decimal("0.2"):
                latches.pop(field, None)
    return events


class RhythmStore:
    def __init__(self, root):
        self.path = root / "rhythm.sqlite3"
        with closing(self.connect()) as db, db:
            db.execute("CREATE TABLE IF NOT EXISTS projects (key TEXT PRIMARY KEY, project TEXT, enabled INTEGER, latest TEXT, checked INTEGER DEFAULT 0, error TEXT DEFAULT '')")
            db.execute("CREATE TABLE IF NOT EXISTS events (id TEXT PRIMARY KEY, project_key TEXT, event_time INTEGER, observed_at INTEGER, payload TEXT, delivery TEXT, attempts INTEGER DEFAULT 0, next_try INTEGER DEFAULT 0)")

    def connect(self):
        db = sqlite3.connect(self.path, timeout=15)
        db.row_factory = sqlite3.Row
        return db

    def enable(self, project, enabled=True):
        key = project_key(project)
        with closing(self.connect()) as db, db:
            db.execute("INSERT INTO projects (key,project,enabled) VALUES (?,?,?) ON CONFLICT(key) DO UPDATE SET enabled=excluded.enabled",
                       (key, json.dumps(project), int(enabled)))

    def observe(self, result, notify=False):
        model = estimate(result)
        result["buyback_model"] = model
        key = project_key(result["project"])
        events = history_events(result)
        if model["status"] == "paused":
            at = model["last_timestamp"] + model["pause_threshold_seconds"]
            events.append({"type": "疑似暂停", "tx": model["last_tx"], "metric": "pause", "timestamp": at,
                           "time": clock_text(at), "message": f"截至 {result['window']['snapshot']}，距最后一笔回购已 {model['quiet_seconds']} 秒，超过阈值 {model['pause_threshold_seconds']} 秒；只确认未见新回购，不确认永久结束或原因"})
        now = int(time.time())
        with closing(self.connect()) as db, db:
            old = db.execute("SELECT * FROM projects WHERE key=?", (key,)).fetchone()
            previous = json.loads(old["latest"]) if old and old["latest"] else None
            if previous and previous.get("buyback_model", {}).get("status") == "paused":
                last_ts = previous["buyback_model"]["last_timestamp"]
                resumed = next((r for r in buybacks(result) if r["timestamp"] > last_ts), None)
                if resumed:
                    events.append(event("回购恢复", resumed, "疑似暂停之后再次观察到本项目回购；新一段样本足够时才重新估算续航", "resume"))
            for item in events:
                identity = hashlib.sha256(f"{key}:{item['type']}:{item['metric']}:{item['tx']}".encode()).hexdigest()
                fresh = previous and item["timestamp"] > timestamp(previous["window"]["snapshot"])
                delivery = "待发送" if notify and old and old["enabled"] and fresh else "仅记录"
                db.execute("INSERT OR IGNORE INTO events (id,project_key,event_time,observed_at,payload,delivery) VALUES (?,?,?,?,?,?)",
                           (identity, key, item["timestamp"], now, json.dumps(item, ensure_ascii=False), delivery))
            rows = db.execute("SELECT * FROM events WHERE project_key=? ORDER BY event_time DESC,id LIMIT 200", (key,)).fetchall()
            result["rhythm_events"] = [dict(json.loads(r["payload"]), id=r["id"], detected_at=clock_text(r["observed_at"]), delivery=r["delivery"]) for r in rows]
            db.execute("INSERT INTO projects (key,project,enabled,latest,checked) VALUES (?,?,0,?,?) ON CONFLICT(key) DO UPDATE SET latest=excluded.latest,checked=excluded.checked,error=''",
                       (key, json.dumps(result["project"]), json.dumps(result, ensure_ascii=False), now))
        return result

    def projects(self, enabled_only=False):
        with closing(self.connect()) as db:
            rows = db.execute("SELECT * FROM projects" + (" WHERE enabled=1" if enabled_only else "")).fetchall()
            return [dict(row, project=json.loads(row["project"]), latest=json.loads(row["latest"]) if row["latest"] else None) for row in rows]

    def failed(self, key, message):
        with closing(self.connect()) as db, db:
            db.execute("UPDATE projects SET checked=?,error=? WHERE key=?", (int(time.time()), message, key))

    def pending(self):
        with closing(self.connect()) as db:
            return [dict(r) for r in db.execute("SELECT e.*,p.project,p.latest FROM events e JOIN projects p ON p.key=e.project_key WHERE p.enabled=1 AND e.delivery IN ('待发送','发送失败') AND e.attempts<5 AND e.next_try<=? ORDER BY e.event_time LIMIT 5", (int(time.time()),))]

    def delivered(self, identity, success):
        with closing(self.connect()) as db, db:
            row = db.execute("SELECT attempts FROM events WHERE id=?", (identity,)).fetchone()
            count = row["attempts"] + 1
            db.execute("UPDATE events SET delivery=?,attempts=?,next_try=? WHERE id=?",
                       ("已发送" if success else "发送失败", count, int(time.time()) + 60 * 2 ** min(count, 5), identity))

    def delivery_events(self, key):
        with closing(self.connect()) as db:
            return [dict(json.loads(r["payload"]), id=r["id"], detected_at=clock_text(r["observed_at"]), delivery=r["delivery"]) for r in db.execute("SELECT * FROM events WHERE project_key=? ORDER BY event_time DESC,id LIMIT 200", (key,))]


@lru_cache(maxsize=1)
def feishu_credentials():
    def secret(env_names, account):
        for name in env_names:
            if os.environ.get(name):
                return os.environ[name]
        try:
            result = subprocess.run(["/usr/bin/security", "find-generic-password", "-a", account,
                                     "-s", "VirtualsWatch", "-w"], capture_output=True, timeout=4, text=True)
            return result.stdout.strip() if result.returncode == 0 else ""
        except (OSError, subprocess.TimeoutExpired):
            return ""
    return (secret(("TAX_STATS_FEISHU_WEBHOOK", "FEISHU_WEBHOOK", "Feishubot"), "Feishubot"),
            secret(("TAX_STATS_FEISHU_SECRET", "FEISHU_SECRET", "FeishubotMY"), "FeishubotMY"))


def alert_text(project, item, model):
    text = f"[VirtualsWatch 回购节奏] {project['name']} | {project['chain']}\n{item['type']}：{item['message']}\n事件时间：{item['time']}（北京）"
    if model.get("remaining_seconds") is not None:
        text += f"\n条件预估剩余约 {model['remaining_seconds'] / 3600:.2f} 小时，预计至 {model['estimated_end']}"
    else:
        text += f"\n当前：{model['label']}，不作持续回购倒计时"
    return text + f"\nCA：{project['ca']}\n推送时间：{clock_text(time.time())}（北京）\n" + DISCLAIMER


def feishu_configured():
    return feishu_credentials()[0].startswith("https://open.feishu.cn/open-apis/bot/v2/hook/")


def send_feishu(text):
    webhook, secret = feishu_credentials()
    if not webhook.startswith("https://open.feishu.cn/open-apis/bot/v2/hook/"):
        return False
    payload = {"msg_type": "text", "content": {"text": text}}
    if secret:
        ts = str(int(time.time()))
        payload.update(timestamp=ts, sign=base64.b64encode(hmac.new(f"{ts}\n{secret}".encode(), digestmod=hashlib.sha256).digest()).decode())
    try:
        response = requests.post(webhook, json=payload, timeout=(5, 10))
        response.raise_for_status()
        data = response.json()
        return isinstance(data, dict) and (data.get("code") == 0 or data.get("StatusCode") == 0)
    except (requests.RequestException, ValueError):
        # Do not log URLs, credentials, or server response bodies.
        return False


def dispatch(store):
    if not feishu_configured():
        return  # Leave the outbox intact rather than consuming retries without configuration.
    groups = {}
    for row in store.pending():
        item = json.loads(row["payload"])
        groups.setdefault((row["project_key"], item["tx"]), []).append(row)
    for rows in groups.values():
        row = rows[0]
        latest = json.loads(row["latest"])
        item, project = json.loads(row["payload"]), json.loads(row["project"])
        if len(rows) > 1:
            item["type"] = " / ".join(dict.fromkeys(json.loads(r["payload"])["type"] for r in rows))
            item["message"] = "；".join(json.loads(r["payload"])["message"] for r in rows)
        success = send_feishu(alert_text(project, item, latest["buyback_model"]))
        for r in rows:
            store.delivered(r["id"], success)
