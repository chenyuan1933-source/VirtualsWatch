"""
Virtuals Protocol 打新监控脚本
================================
条件: 代币上线 ≤ 4小时 AND 持有人数 ≥ 20
告警: 终端输出 + Telegram 机器人推送 + 飞书 Webhook 推送

依赖安装:
    pip install requests

运行:
    python virtuals_monitor.py
"""

import copy
import json
import logging
import math
import os
import re
import sqlite3
import sys
import time
from datetime import datetime, timedelta, timezone
from logging.handlers import RotatingFileHandler
from urllib.parse import quote, urlparse

import requests

# 每日北京时间19:00汇报一次；19点这一小时内允许延迟补发。
SUMMARY_START_HOUR = 19
SUMMARY_END_HOUR   = 19
SUMMARY_END_MINUTE = 59
HEALTH_ALERT_SECONDS = 10 * 60
_fetch_issue = ""

# ============================================================
#  配置从系统环境变量读取，无需修改此文件
#  环境变量对应关系：
#    TelegramBotAPI   → Telegram Bot Token
#    TelegramChatID   → Telegram Chat ID
#    Feishubot        → 飞书 Webhook 地址
#    FeishubotMY      → 飞书签名密钥
#    XBearerToken     → X API Bearer Token（可选，用于获取粉丝数）
# ============================================================

TELEGRAM_BOT_TOKEN = os.environ.get("TelegramBotAPI", "")
TELEGRAM_CHAT_ID   = os.environ.get("TelegramChatID", "")
FEISHU_WEBHOOK     = os.environ.get("Feishubot", "")
FEISHU_SECRET      = os.environ.get("FeishubotMY", "")
X_BEARER_TOKEN     = os.environ.get("XBearerToken", "")

# ── 告警条件 ──────────────────────────────────────────────────
MAX_HOURS    = 4     # 上线时间不超过 N 小时
MAX_AGENT_PAGES = 10  # 高峰期继续翻页，确保覆盖完整监控时间窗
MIN_HOLDERS  = 20    # 持有人数大于19人后开始提醒
HOLDER_MILESTONE_STEP = 5  # 此后每增加 N 人提醒一次
MIN_X_FOLLOWERS_ALERT = 100  # 项目方 X 粉丝数大于此值时提醒
X_SCAN_LIMIT_PER_CYCLE = 5   # 每轮最多进行 N 次联网抓取，避免阻塞主循环
LOG_MAX_BYTES = 10 * 1024 * 1024
LOG_BACKUP_COUNT = 7
WARNING_REPEAT_SECONDS = 5 * 60

# ── 刷新间隔（秒），建议 30~60 ────────────────────────────────
POLL_INTERVAL = 15

# ============================================================

API_BASE = "https://api.virtuals.io/api"
HEADERS  = {
    "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                  "AppleWebKit/537.36 (KHTML, like Gecko) "
                  "Chrome/124.0.0.0 Safari/537.36",
    "Accept": "application/json",
    "Referer": "https://app.virtuals.io/",
}

# ── VIRTUAL 官方代币行情监控 ─────────────────────────────────
VIRTUAL_BINANCE_URL = (
    "https://data-api.binance.vision/api/v3/ticker/24hr?symbol=VIRTUALUSDT"
)
VIRTUAL_OFFICIAL_PRICE_URLS = (
    ("Virtuals 官方", "https://api.virtuals.io/api/dex/prices"),
    ("Virtuals 镜像", "https://api2.virtuals.io/api/dex/prices"),
)
VIRTUAL_GATE_URL = (
    "https://api.gateio.ws/api/v4/spot/tickers?currency_pair=VIRTUAL_USDT"
)
VIRTUAL_MARKET_LINK = "https://www.gate.com/trade/VIRTUAL_USDT"
VIRTUAL_PRICE_CACHE_SECONDS = 20
VIRTUAL_PRICE_RETENTION_SECONDS = 27 * 3600  # 至少保留完整26小时
VIRTUAL_DIRECTION_COOLDOWN = 30 * 60
VIRTUAL_CONTINUATION_MIN_SECONDS = 15 * 60
VIRTUAL_LEVEL_COOLDOWN = 4 * 3600
VIRTUAL_JUMP_THRESHOLD = 0.03
VIRTUAL_LEVEL_CONFIRM_BAND = 0.003
VIRTUAL_LEVEL_REARM_DISTANCE = 0.01
BEIJING_TZ = timezone(timedelta(hours=8))

# key、显示名、窗口秒数、上涨阈值、下跌阈值
VIRTUAL_MOMENTUM_WINDOWS = (
    ("5m", "5分钟", 5 * 60, 0.03, 0.03),
    ("15m", "15分钟", 15 * 60, 0.05, 0.05),
    ("1h", "1小时", 60 * 60, 0.08, 0.08),
    ("6h", "6小时", 6 * 3600, 0.15, 0.12),
    ("24h", "24小时", 24 * 3600, 0.20, 0.18),
)
VIRTUAL_FIXED_LEVELS = (0.50, 0.55, 0.60, 0.70, 0.80, 1.00)
VIRTUAL_STATE_DB = os.path.expanduser(
    os.environ.get(
        "VirtualsWatchStateDB",
        "~/.virtualswatch/virtualswatch.db",
    )
)

# key: agent_id, value: 上次推送时的持有人里程碑（5的倍数）
alerted_milestones: dict = {}

# 记录已发过整点汇报的小时（避免重复发送）
last_summary_hour: int = -1

# 本小时内的统计数据
hour_stats: dict = {
    "triggered": [],   # 本小时触发过的代币列表
    "total_seen": 0,   # 本小时扫描到的代币总数
}

# key: X 用户名, value: 首次告警时抓到的粉丝数（失败则为 None）
# 同一程序运行期间只抓一次，后续里程碑推送始终复用首次结果。
_x_followers_cache: dict = {}
_x_followers_cache_loaded = False
_warning_states: dict = {}


# ─── 日志 ────────────────────────────────────────────────────

def redact_sensitive(value) -> str:
    """隐藏日志中的机器人 Token、Webhook 和环境变量密钥。"""
    text = str(value)
    for secret in (
        TELEGRAM_BOT_TOKEN,
        TELEGRAM_CHAT_ID,
        FEISHU_WEBHOOK,
        FEISHU_SECRET,
        X_BEARER_TOKEN,
    ):
        if secret:
            text = text.replace(secret, "<redacted>")
    text = re.sub(
        r"(api\.telegram\.org/bot)[^/\s'\"]+",
        r"\1<redacted>",
        text,
        flags=re.IGNORECASE,
    )
    text = re.sub(
        r"(open\.feishu\.cn/open-apis/bot/v2/hook/)[^?\s'\"]+",
        r"\1<redacted>",
        text,
        flags=re.IGNORECASE,
    )
    return text


class _LogStream:
    """把现有 print 输出送入可轮转日志，并按内容分流告警和错误。"""

    def __init__(self, app_logger, error_logger, alert_logger, is_error=False):
        self.app_logger = app_logger
        self.error_logger = error_logger
        self.alert_logger = alert_logger
        self.is_error = is_error
        self._buffer = ""

    def write(self, text):
        self._buffer += str(text)
        while "\n" in self._buffer:
            line, self._buffer = self._buffer.split("\n", 1)
            self._emit(line)
        return len(text)

    def _emit(self, line):
        line = redact_sensitive(line.rstrip())
        if not line:
            return
        self.app_logger.info(line)
        if self.is_error or "⚠️" in line or "❌" in line:
            self.error_logger.error(line)
        if "🚨" in line or "⚡" in line:
            self.alert_logger.info(line)

    def flush(self):
        if self._buffer:
            self._emit(self._buffer)
            self._buffer = ""
        for logger in (self.app_logger, self.error_logger, self.alert_logger):
            for handler in logger.handlers:
                handler.flush()

    def isatty(self):
        return False


def _make_rotating_logger(name: str, path: str, max_bytes: int, backups: int):
    logger = logging.getLogger(name)
    logger.setLevel(logging.INFO)
    logger.propagate = False
    logger.handlers.clear()
    handler = RotatingFileHandler(
        path,
        maxBytes=max_bytes,
        backupCount=backups,
        encoding="utf-8",
    )
    handler.setFormatter(logging.Formatter("%(message)s"))
    logger.addHandler(handler)
    return logger


def configure_runtime_logging():
    """后台运行时启用主日志、错误日志和告警日志自动轮转。"""
    log_dir = os.environ.get("VirtualsWatchLogDir", "").strip()
    if not log_dir:
        return
    os.makedirs(log_dir, exist_ok=True)
    app_logger = _make_rotating_logger(
        "virtualswatch.app",
        os.path.join(log_dir, "virtualswatch.out.log"),
        LOG_MAX_BYTES,
        LOG_BACKUP_COUNT,
    )
    error_logger = _make_rotating_logger(
        "virtualswatch.error",
        os.path.join(log_dir, "virtualswatch.error.log"),
        5 * 1024 * 1024,
        5,
    )
    alert_logger = _make_rotating_logger(
        "virtualswatch.alert",
        os.path.join(log_dir, "virtualswatch.alert.log"),
        5 * 1024 * 1024,
        10,
    )
    sys.stdout = _LogStream(app_logger, error_logger, alert_logger)
    sys.stderr = _LogStream(
        app_logger, error_logger, alert_logger, is_error=True
    )


def warn_throttled(key: str, message: str):
    """同类连续警告五分钟最多输出一次，并累计被省略次数。"""
    timestamp = time.monotonic()
    state = _warning_states.setdefault(
        key, {"last": 0.0, "suppressed": 0, "active": False}
    )
    state["active"] = True
    if state["last"] and timestamp - state["last"] < WARNING_REPEAT_SECONDS:
        state["suppressed"] += 1
        return
    suffix = (
        f"（期间另有 {state['suppressed']} 次同类错误已合并）"
        if state["suppressed"] else ""
    )
    print(f"[{now()}] ⚠️  {redact_sensitive(message)}{suffix}")
    state["last"] = timestamp
    state["suppressed"] = 0


def warning_recovered(key: str, label: str):
    state = _warning_states.get(key)
    if not state or not state["active"]:
        return
    suffix = (
        f"，另合并 {state['suppressed']} 次重复错误"
        if state["suppressed"] else ""
    )
    print(f"[{now()}] ✅ {label}已恢复{suffix}")
    state.update({"last": 0.0, "suppressed": 0, "active": False})


# ─── Virtuals API ────────────────────────────────────────────

def _agent_age_hours(raw: dict):
    """返回项目上线小时数；时间缺失时返回 None。"""
    attr = raw.get("attributes", raw)
    created_raw = attr.get("launchedAt") or attr.get("createdAt")
    if not created_raw:
        return None
    try:
        created_dt = datetime.fromisoformat(created_raw.replace("Z", "+00:00"))
        age = (datetime.now(timezone.utc) - created_dt).total_seconds() / 3600
        return max(age, 0.0)
    except (TypeError, ValueError):
        return None


def _fetch_agents_page(page: int, page_size: int) -> list:
    # pageSize=50 近期会触发 Virtuals 服务端 500；40 是已验证的安全上限。
    # 图片不参与监控，移除 populate=image 可减少接口负载和失败概率。
    params = {
        "filters[status][$eq]": "1",
        "sort[0]": "createdAt:desc",
        "pagination[pageSize]": page_size,
        "pagination[page]": page,
    }
    resp = requests.get(
        f"{API_BASE}/virtuals",
        headers=HEADERS,
        params=params,
        timeout=15,
    )
    resp.raise_for_status()
    data = resp.json().get("data", [])
    return data if isinstance(data, list) else []


def fetch_new_agents(page_size: int = 40) -> list:
    global _fetch_issue
    _fetch_issue = ""
    safe_size = min(max(int(page_size), 1), 40)

    try:
        agents = _fetch_agents_page(1, safe_size)
        warning_recovered("api_primary", "Virtuals API")
    except (requests.RequestException, ValueError) as first_error:
        # 服务端暂时不接受较大页面时，立即降到20条再试一次。
        fallback_size = min(safe_size, 20)
        if fallback_size == safe_size:
            _fetch_issue = redact_sensitive(first_error)
            warn_throttled("api_primary", f"API 请求失败: {first_error}")
            return []
        warn_throttled(
            "api_primary",
            f"API 首次请求失败，降级为 {fallback_size} 条重试: "
            f"{first_error}",
        )
        try:
            agents = _fetch_agents_page(1, fallback_size)
            safe_size = fallback_size
        except (requests.RequestException, ValueError) as fallback_error:
            _fetch_issue = redact_sensitive(fallback_error)
            warn_throttled(
                "api_unavailable",
                f"API 降级请求仍失败: {fallback_error}",
            )
            return []
        warning_recovered("api_unavailable", "Virtuals API 降级请求")

    # 持续翻页，直到最旧项目已经超出监控窗口或达到安全页数上限。
    page = 2
    while len(agents) >= safe_size and page <= MAX_AGENT_PAGES:
        oldest_age = _agent_age_hours(agents[-1])
        if oldest_age is not None and oldest_age > MAX_HOURS + 0.5:
            break
        try:
            page_agents = _fetch_agents_page(page, safe_size)
            warning_recovered("api_pagination", "Virtuals API 分页")
        except (requests.RequestException, ValueError) as e:
            _fetch_issue = f"项目列表第 {page} 页获取失败: {redact_sensitive(e)}"
            warn_throttled(
                "api_pagination",
                f"API 第 {page} 页请求失败，继续处理已获取数据: {e}",
            )
            break
        if not page_agents:
            break
        agents.extend(page_agents)
        if len(page_agents) < safe_size:
            break
        page += 1

    return agents


# 设为 True 可打印第一条原始数据，用于排查字段名
DEBUG_FIELDS = False
_debug_printed = False

# 最近一次通过校验的 VIRTUAL 行情；打新 FDV 换算直接复用，20秒后才重取。
_virtual_price_cache = {"price": 0.0, "ts": 0.0, "source": ""}
_virtual_market_store = None


def _positive_float(value):
    """把 API 字段安全转成正浮点数；无效值返回 None。"""
    try:
        number = float(value)
        return number if math.isfinite(number) and number > 0 else None
    except (TypeError, ValueError):
        return None


def extract_virtuals_official_price(payload):
    """纯函数：读取 /api/dex/prices 的 data.BASE.virtual。"""
    if not isinstance(payload, dict):
        return None
    data = payload.get("data") or {}
    base = data.get("BASE") or {}
    return _positive_float(base.get("virtual"))


def extract_gate_virtual_price(payload):
    """纯函数：读取 Gate VIRTUAL_USDT ticker 的 last。"""
    if not isinstance(payload, list) or not payload:
        return None
    row = payload[0] if isinstance(payload[0], dict) else {}
    return _positive_float(row.get("last"))


class VirtualMarketStore:
    """SQLite 持久化；任何建库/写库异常都会自动降级到内存。"""

    def __init__(self, db_path):
        self.db_path = db_path
        self.conn = None
        self.samples = []
        self.states = {}
        self.level_states = {}
        self._db_warning_printed = False
        self._open_database()

    def _open_database(self):
        try:
            parent = os.path.dirname(self.db_path)
            if parent:
                os.makedirs(parent, exist_ok=True)
            self.conn = sqlite3.connect(self.db_path, timeout=5)
            self.conn.execute("PRAGMA journal_mode=WAL")
            self.conn.execute("PRAGMA synchronous=NORMAL")
            self.conn.execute(
                """
                CREATE TABLE IF NOT EXISTS virtual_price_samples (
                    ts REAL PRIMARY KEY,
                    price REAL NOT NULL,
                    source TEXT NOT NULL,
                    official_price REAL,
                    gate_price REAL,
                    binance_price REAL
                )
                """
            )
            self.conn.execute(
                """
                CREATE TABLE IF NOT EXISTS virtual_monitor_state (
                    key TEXT PRIMARY KEY,
                    value_json TEXT NOT NULL,
                    updated_at REAL NOT NULL
                )
                """
            )
            self.conn.execute(
                """
                CREATE TABLE IF NOT EXISTS virtual_level_state (
                    level REAL PRIMARY KEY,
                    value_json TEXT NOT NULL,
                    updated_at REAL NOT NULL
                )
                """
            )
            cutoff = time.time() - VIRTUAL_PRICE_RETENTION_SECONDS
            self.conn.execute(
                "DELETE FROM virtual_price_samples WHERE ts < ?", (cutoff,)
            )
            self.conn.commit()
            self._load_database_state()
        except Exception as exc:
            self._disable_database("初始化", exc)

    def _load_database_state(self):
        rows = self.conn.execute(
            """
            SELECT ts, price, source, official_price, gate_price, binance_price
            FROM virtual_price_samples ORDER BY ts
            """
        ).fetchall()
        self.samples = [
            {
                "ts": float(row[0]),
                "price": float(row[1]),
                "source": row[2],
                "official_price": row[3],
                "gate_price": row[4],
                "binance_price": row[5],
            }
            for row in rows
        ]
        for key, raw_value in self.conn.execute(
            "SELECT key, value_json FROM virtual_monitor_state"
        ):
            try:
                self.states[key] = json.loads(raw_value)
            except (TypeError, ValueError):
                continue
        for level, raw_value in self.conn.execute(
            "SELECT level, value_json FROM virtual_level_state"
        ):
            try:
                value = json.loads(raw_value)
                if isinstance(value, dict):
                    self.level_states[round(float(level), 12)] = value
            except (TypeError, ValueError):
                continue

    def _disable_database(self, action, exc):
        if self.conn is not None:
            try:
                self.conn.close()
            except Exception:
                pass
        self.conn = None
        if not self._db_warning_printed:
            print(
                f"[{datetime.now().strftime('%H:%M:%S')}] ⚠️  "
                f"VIRTUAL 状态库{action}失败，已降级为内存模式: {exc}"
            )
            self._db_warning_printed = True

    def add_sample(self, sample):
        cutoff = float(sample["ts"]) - VIRTUAL_PRICE_RETENTION_SECONDS
        self.samples.append(dict(sample))
        self.samples = [row for row in self.samples if row["ts"] >= cutoff]
        if self.conn is None:
            return
        try:
            self.conn.execute(
                """
                INSERT OR REPLACE INTO virtual_price_samples
                (ts, price, source, official_price, gate_price, binance_price)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    sample["ts"], sample["price"], sample["source"],
                    sample.get("official_price"), sample.get("gate_price"),
                    sample.get("binance_price"),
                ),
            )
            self.conn.execute(
                "DELETE FROM virtual_price_samples WHERE ts < ?", (cutoff,)
            )
            self.conn.commit()
        except Exception as exc:
            self._disable_database("写入价格", exc)

    def last_sample(self):
        return self.samples[-1] if self.samples else None

    def get_state(self, key, default=None):
        if key not in self.states:
            return copy.deepcopy(default)
        return copy.deepcopy(self.states[key])

    def set_state(self, key, value, updated_at):
        self.states[key] = copy.deepcopy(value)
        if self.conn is None:
            return
        try:
            self.conn.execute(
                """
                INSERT OR REPLACE INTO virtual_monitor_state
                (key, value_json, updated_at) VALUES (?, ?, ?)
                """,
                (key, json.dumps(value, ensure_ascii=False), updated_at),
            )
            self.conn.commit()
        except Exception as exc:
            self._disable_database("写入信号状态", exc)

    def save_level_states(self, updates, updated_at):
        if not updates:
            return
        for level, value in updates.items():
            self.level_states[round(float(level), 12)] = copy.deepcopy(value)
        if self.conn is None:
            return
        try:
            self.conn.executemany(
                """
                INSERT OR REPLACE INTO virtual_level_state
                (level, value_json, updated_at) VALUES (?, ?, ?)
                """,
                [
                    (
                        float(level),
                        json.dumps(value, ensure_ascii=False),
                        updated_at,
                    )
                    for level, value in updates.items()
                ],
            )
            self.conn.commit()
        except Exception as exc:
            self._disable_database("写入关键价位状态", exc)


def get_virtual_market_store():
    global _virtual_market_store
    if _virtual_market_store is None:
        _virtual_market_store = VirtualMarketStore(VIRTUAL_STATE_DB)
    return _virtual_market_store


def fetch_virtual_market_quote():
    """同时获取多源行情；Binance优先，官方/镜像和Gate负责校验与兜底。"""
    errors = []
    prices = {}

    try:
        resp = requests.get(
            VIRTUAL_BINANCE_URL,
            headers={"Accept": "application/json", "User-Agent": HEADERS["User-Agent"]},
            timeout=7,
        )
        resp.raise_for_status()
        price = _positive_float(resp.json().get("lastPrice"))
        if price is None:
            raise ValueError("lastPrice 缺失")
        prices["Binance"] = price
    except (requests.RequestException, ValueError, AttributeError) as exc:
        errors.append(f"Binance: {exc}")

    official_price = None
    official_label = ""
    for label, url in VIRTUAL_OFFICIAL_PRICE_URLS:
        try:
            resp = requests.get(url, headers=HEADERS, timeout=7)
            resp.raise_for_status()
            official_price = extract_virtuals_official_price(resp.json())
            if official_price is None:
                raise ValueError("data.BASE.virtual 缺失")
            official_label = label
            prices[label] = official_price
            break
        except (requests.RequestException, ValueError, AttributeError) as exc:
            errors.append(f"{label}: {exc}")

    gate_price = None
    try:
        resp = requests.get(
            VIRTUAL_GATE_URL,
            headers={"Accept": "application/json", "User-Agent": HEADERS["User-Agent"]},
            timeout=7,
        )
        resp.raise_for_status()
        gate_price = extract_gate_virtual_price(resp.json())
        if gate_price is None:
            raise ValueError("last 缺失")
        prices["Gate"] = gate_price
    except (requests.RequestException, ValueError, AttributeError) as exc:
        errors.append(f"Gate: {exc}")

    selection_order = ("Binance", official_label, "Gate")
    selected_label = next(
        (label for label in selection_order if label and label in prices), ""
    )
    if not selected_label:
        return {"price": None, "errors": errors, "source_prices": {}}

    validators = [name for name in prices if name != selected_label]
    source = selected_label
    if validators:
        source += f"（{'+'.join(validators)} 复核）"
    return {
        "ts": time.time(),
        "price": prices[selected_label],
        "source": source,
        "selected_source": selected_label,
        "source_prices": prices,
        "official_price": official_price,
        "gate_price": gate_price,
        "binance_price": prices.get("Binance"),
        "errors": errors,
    }


def market_sources_disagree(previous_price, source_prices):
    """纯函数：判断多个来源在大跳时是否出现明显方向冲突或价差。"""
    valid = [
        float(price) for price in source_prices.values()
        if _positive_float(price) is not None
    ]
    if len(valid) < 2:
        return False, ""
    spread = (max(valid) - min(valid)) / min(valid)
    if spread >= 0.03:
        return True, f"多源报价价差 {spread * 100:.1f}%"
    if previous_price and previous_price > 0:
        changes = [price / previous_price - 1 for price in valid]
        has_clear_up = any(change >= 0.01 for change in changes)
        has_clear_down = any(change <= -0.01 for change in changes)
        if has_clear_up and has_clear_down:
            return True, "多源报价方向相反"
    return False, ""


def validate_virtual_market_sample(previous_price, quote, pending, now_ts):
    """纯函数：校验异常跳变，返回 (接受, 新pending, 原因)。"""
    candidate = _positive_float(quote.get("price"))
    if candidate is None:
        return False, None, "报价无效"
    if not previous_price or previous_price <= 0:
        return True, None, "首个样本"

    jump = candidate / previous_price - 1
    source_prices = quote.get("source_prices") or {}
    source_count = len(
        [price for price in source_prices.values() if _positive_float(price)]
    )

    pending_valid = (
        isinstance(pending, dict)
        and now_ts - float(pending.get("ts") or 0) <= max(180, POLL_INTERVAL * 4)
    )

    # 上轮的单源大跳，必须由下一轮仍处于同方向的新报价确认。
    if pending_valid and source_count == 1:
        direction = 1 if jump > 0 else -1 if jump < 0 else 0
        pending_direction = int(pending.get("direction") or 0)
        pending_price = _positive_float(pending.get("price")) or candidate
        still_displaced = abs(jump) >= VIRTUAL_JUMP_THRESHOLD * 0.83
        did_not_retrace = (
            candidate >= pending_price * 0.985
            if direction > 0 else candidate <= pending_price * 1.015
        )
        if direction == pending_direction and still_displaced and did_not_retrace:
            return True, None, "单源大跳已由下一轮确认"

    if abs(jump) < VIRTUAL_JUMP_THRESHOLD:
        return True, None, "正常波动"

    if source_count >= 2:
        disagree, reason = market_sources_disagree(previous_price, source_prices)
        if disagree:
            return False, None, reason
        return True, None, "大跳已获多源确认"

    direction = 1 if jump > 0 else -1
    new_pending = {
        "ts": now_ts,
        "price": candidate,
        "direction": direction,
        "source": quote.get("selected_source") or quote.get("source") or "单一来源",
    }
    return False, new_pending, "单一数据源大跳，等待下一轮确认"


def calculate_virtual_window_changes(samples, current_price, now_ts):
    """纯函数：按时间附近的历史样本计算各窗口涨跌；历史不足则省略。"""
    usable = []
    for row in samples:
        try:
            sample_ts = float(row["ts"] if isinstance(row, dict) else row[0])
            sample_price = float(
                row["price"] if isinstance(row, dict) else row[1]
            )
            if sample_price > 0 and sample_ts <= now_ts + 5:
                usable.append((sample_ts, sample_price))
        except (KeyError, IndexError, TypeError, ValueError):
            continue
    usable.sort(key=lambda item: item[0])
    if not usable or current_price <= 0:
        return {}

    changes = {}
    oldest_ts = usable[0][0]
    for key, label, seconds, up_threshold, down_threshold in VIRTUAL_MOMENTUM_WINDOWS:
        target_ts = now_ts - seconds
        if oldest_ts > target_ts:
            continue
        nearest_ts, baseline = min(
            usable, key=lambda item: abs(item[0] - target_ts)
        )
        tolerance = max(90, min(300, seconds * 0.05))
        if abs(nearest_ts - target_ts) > tolerance:
            continue
        changes[key] = {
            "key": key,
            "label": label,
            "seconds": seconds,
            "change": current_price / baseline - 1,
            "baseline": baseline,
            "baseline_ts": nearest_ts,
            "up_threshold": up_threshold,
            "down_threshold": down_threshold,
        }
    return changes


def collect_virtual_momentum_hits(changes):
    """纯函数：把已达到阈值的窗口按上涨/下跌分组。"""
    grouped = {"up": [], "down": []}
    for key, _label, _seconds, up_threshold, down_threshold in VIRTUAL_MOMENTUM_WINDOWS:
        row = changes.get(key)
        if not row:
            continue
        change = float(row["change"])
        # 给阈值比较留极小浮点容差，例如 0.50 → 0.60 应准确命中 +20%。
        if change + 1e-12 >= up_threshold:
            hit = dict(row)
            hit["threshold"] = up_threshold
            grouped["up"].append(hit)
        elif change - 1e-12 <= -down_threshold:
            hit = dict(row)
            hit["threshold"] = down_threshold
            grouped["down"].append(hit)
    return grouped


def virtual_momentum_severity(hits):
    """纯函数：窗口数优先，其次按超出阈值的幅度离散升级。"""
    if not hits:
        return 0
    max_ratio = max(abs(row["change"]) / row["threshold"] for row in hits)
    overshoot_band = min(9, max(0, int((max_ratio - 1) / 0.25)))
    return len(hits) * 10 + overshoot_band


def _default_momentum_state():
    direction = {
        "active": False,
        "recovery_count": 0,
        "last_alert_ts": 0.0,
        "last_alert_price": 0.0,
        "last_severity": 0,
    }
    return {"up": dict(direction), "down": dict(direction)}


def evaluate_virtual_momentum(changes, current_price, now_ts, state=None):
    """纯函数：应用方向冷却、延续幅度、严重度升级和连续恢复规则。"""
    new_state = _default_momentum_state()
    if isinstance(state, dict):
        for direction in ("up", "down"):
            if isinstance(state.get(direction), dict):
                new_state[direction].update(state[direction])

    grouped = collect_virtual_momentum_hits(changes)
    alerts = []
    for direction in ("up", "down"):
        hits = grouped[direction]
        direction_state = new_state[direction]

        if hits:
            direction_state["recovery_count"] = 0
            severity = virtual_momentum_severity(hits)
            last_ts = float(direction_state.get("last_alert_ts") or 0)
            elapsed = now_ts - last_ts if last_ts else float("inf")
            last_price = float(direction_state.get("last_alert_price") or 0)
            continued = (
                current_price >= last_price * 1.05
                if direction == "up" else current_price <= last_price * 0.95
            ) if last_price > 0 else True
            severity_upgraded = severity > int(
                direction_state.get("last_severity") or 0
            )

            if not direction_state.get("active"):
                should_send = elapsed >= VIRTUAL_DIRECTION_COOLDOWN
            else:
                # 同方向至少冷却30分钟，且必须继续5%（观察至少15分钟）
                # 或进入更高严重度，避免只因阈值仍满足而周期性刷屏。
                meaningful = (
                    continued and elapsed >= VIRTUAL_CONTINUATION_MIN_SECONDS
                ) or severity_upgraded
                should_send = (
                    elapsed >= VIRTUAL_DIRECTION_COOLDOWN and meaningful
                )

            if should_send:
                alerts.append({
                    "direction": direction,
                    "hits": copy.deepcopy(hits),
                    "severity": severity,
                })
                direction_state.update({
                    "active": True,
                    "last_alert_ts": now_ts,
                    "last_alert_price": current_price,
                    "last_severity": severity,
                    "recovery_count": 0,
                })
            continue

        # 所有可判断窗口都回到对应阈值一半以内，连续6轮才重置。
        if direction_state.get("active") and changes:
            ratios = []
            for row in changes.values():
                threshold = (
                    row["up_threshold"] if direction == "up"
                    else row["down_threshold"]
                )
                directional_change = (
                    max(0.0, row["change"]) if direction == "up"
                    else max(0.0, -row["change"])
                )
                ratios.append(directional_change / threshold)
            if ratios and max(ratios) < 0.5:
                direction_state["recovery_count"] = int(
                    direction_state.get("recovery_count") or 0
                ) + 1
                if direction_state["recovery_count"] >= 6:
                    direction_state["active"] = False
                    direction_state["recovery_count"] = 0
                    direction_state["last_severity"] = 0
            else:
                direction_state["recovery_count"] = 0

    return alerts, new_state


def nice_virtual_grid_step(price):
    """纯函数：选择约等于现价10%的 1/2/2.5/5 nice step。"""
    if not price or price <= 0:
        return 0.05
    target = price * 0.10
    exponent = math.floor(math.log10(target))
    candidates = []
    for exp in (exponent - 1, exponent, exponent + 1):
        scale = 10 ** exp
        candidates.extend(multiplier * scale for multiplier in (1, 2, 2.5, 5, 10))
    return min(candidates, key=lambda value: abs(math.log(value / target)))


def virtual_critical_levels(price):
    """纯函数：生成当前价上下的 nice grid，并合入固定重要价位。"""
    step = nice_virtual_grid_step(price)
    low = max(step, price * 0.35)
    high = max(price * 1.8, max(VIRTUAL_FIXED_LEVELS) * 1.1)
    first = max(1, int(math.floor(low / step)))
    last = min(first + 200, int(math.ceil(high / step)))
    levels = {round(index * step, 12) for index in range(first, last + 1)}
    levels.update(VIRTUAL_FIXED_LEVELS)
    return sorted(level for level in levels if level > 0)


def advance_virtual_level_state(level, price, now_ts, state=None):
    """纯函数：0.3%确认、1%重新武装、单方向4小时冷却。"""
    upper_confirm = level * (1 + VIRTUAL_LEVEL_CONFIRM_BAND)
    lower_confirm = level * (1 - VIRTUAL_LEVEL_CONFIRM_BAND)
    upper_rearm = level * (1 + VIRTUAL_LEVEL_REARM_DISTANCE)
    lower_rearm = level * (1 - VIRTUAL_LEVEL_REARM_DISTANCE)

    if not isinstance(state, dict) or not state.get("initialized"):
        return {
            "initialized": True,
            "up_armed": price <= lower_confirm,
            "down_armed": price >= upper_confirm,
            "last_up_ts": 0.0,
            "last_down_ts": 0.0,
        }, []

    new_state = dict(state)
    last_up_ts = float(new_state.get("last_up_ts") or 0)
    last_down_ts = float(new_state.get("last_down_ts") or 0)

    # 第一次穿越只需离开确认带；发过该方向后必须回撤1%才重新武装。
    if price <= (lower_confirm if last_up_ts <= 0 else lower_rearm):
        new_state["up_armed"] = True
    if price >= (upper_confirm if last_down_ts <= 0 else upper_rearm):
        new_state["down_armed"] = True

    events = []
    if new_state.get("up_armed") and price >= upper_confirm:
        new_state["up_armed"] = False
        if last_up_ts <= 0 or now_ts - last_up_ts >= VIRTUAL_LEVEL_COOLDOWN:
            new_state["last_up_ts"] = now_ts
            events.append({"direction": "up", "level": level})
    elif new_state.get("down_armed") and price <= lower_confirm:
        new_state["down_armed"] = False
        if last_down_ts <= 0 or now_ts - last_down_ts >= VIRTUAL_LEVEL_COOLDOWN:
            new_state["last_down_ts"] = now_ts
            events.append({"direction": "down", "level": level})
    return new_state, events


def evaluate_virtual_critical_levels(price, now_ts, store):
    events = []
    updates = {}
    for level in virtual_critical_levels(price):
        key = round(float(level), 12)
        old_state = store.level_states.get(key)
        new_state, level_events = advance_virtual_level_state(
            level, price, now_ts, old_state
        )
        if old_state != new_state:
            updates[key] = new_state
        events.extend(level_events)
    store.save_level_states(updates, now_ts)
    return events


def get_virtual_price() -> float:
    """获取 VIRTUAL 美元价；优先复用20秒内行情监控的已校验价格。"""
    now_ts = time.time()
    if (
        now_ts - _virtual_price_cache["ts"] < VIRTUAL_PRICE_CACHE_SECONDS
        and _virtual_price_cache["price"] > 0
    ):
        return _virtual_price_cache["price"]

    quote_data = fetch_virtual_market_quote()
    price = _positive_float(quote_data.get("price"))
    if price is not None:
        _virtual_price_cache.update({
            "price": price,
            "ts": now_ts,
            "source": quote_data.get("source", ""),
        })
        return price
    # 行情源暂时全失败时，FDV 换算仍可使用最后一次缓存值。
    return _virtual_price_cache["price"] or 0.0


def _social_value(socials: dict, *names):
    """兼容 Virtuals API 社交字段的不同大小写。"""
    if not isinstance(socials, dict):
        return ""
    lowered = {str(k).lower(): v for k, v in socials.items()}
    for name in names:
        value = lowered.get(name.lower())
        if value:
            return value
    return ""


def _as_nonnegative_int(value):
    try:
        number = int(value)
        return number if number >= 0 else None
    except (TypeError, ValueError):
        return None


def parse_x_profile(attr: dict) -> tuple:
    """从 Virtuals 数据中提取项目方 X 地址、用户名及可用的粉丝数。"""
    socials = attr.get("socials") or {}
    links = socials.get("VERIFIED_LINKS") or socials.get("verified_links") or {}
    usernames = (
        socials.get("VERIFIED_USERNAMES")
        or socials.get("verified_usernames")
        or {}
    )

    x_url = _social_value(links, "TWITTER", "X")
    username = _social_value(usernames, "TWITTER", "X")

    # 兼容部分接口直接把字段放在 agent 根节点。
    x_url = x_url or attr.get("twitterUrl") or attr.get("xUrl") or ""
    username = (
        username
        or attr.get("twitterUsername")
        or attr.get("xUsername")
        or ""
    )

    if x_url and not username:
        try:
            path = urlparse(str(x_url)).path.strip("/")
            if path:
                username = path.split("/")[0]
        except ValueError:
            pass

    username = str(username).strip().lstrip("@")
    if username and not x_url:
        x_url = f"https://x.com/{username}"

    follower_candidates = (
        attr.get("twitterFollowerCount"),
        attr.get("twitterFollowers"),
        attr.get("xFollowerCount"),
        attr.get("xFollowers"),
        socials.get("twitterFollowerCount"),
        socials.get("twitterFollowers"),
        socials.get("xFollowerCount"),
        socials.get("xFollowers"),
    )
    followers = next(
        (count for value in follower_candidates
         if (count := _as_nonnegative_int(value)) is not None),
        None,
    )
    return str(x_url), username, followers


def load_persisted_x_followers_cache():
    """加载跨重启的 X 粉丝数缓存；包括首次抓取失败得到的 None。"""
    global _x_followers_cache_loaded
    if _x_followers_cache_loaded:
        return
    persisted = get_virtual_market_store().get_state("x_followers_cache", {})
    if isinstance(persisted, dict):
        for username, followers in persisted.items():
            _x_followers_cache[str(username).lower()] = followers
    _x_followers_cache_loaded = True


def cache_x_followers(username: str, followers):
    """同时写入内存和 SQLite，确保以后推送始终使用第一次的数据。"""
    cache_key = username.lower()
    _x_followers_cache[cache_key] = followers
    store = get_virtual_market_store()
    persisted = store.get_state("x_followers_cache", {})
    if not isinstance(persisted, dict):
        persisted = {}
    if cache_key not in persisted:
        persisted[cache_key] = followers
        store.set_state("x_followers_cache", persisted, time.time())


def fetch_x_followers(username: str):
    """首次扫描时获取一次粉丝数，之后跨程序重启永久复用。"""
    if not username:
        return None

    load_persisted_x_followers_cache()
    cache_key = username.lower()
    if cache_key in _x_followers_cache:
        return _x_followers_cache[cache_key]

    followers = None
    encoded_username = quote(username, safe="")

    # 配置了 Token 时优先使用官方 X API。
    if X_BEARER_TOKEN:
        try:
            resp = requests.get(
                f"https://api.x.com/2/users/by/username/{encoded_username}",
                headers={"Authorization": f"Bearer {X_BEARER_TOKEN}"},
                params={"user.fields": "public_metrics"},
                timeout=8,
            )
            if resp.status_code == 200:
                followers = _as_nonnegative_int(
                    resp.json().get("data", {})
                    .get("public_metrics", {})
                    .get("followers_count")
                )
        except requests.RequestException as e:
            warn_throttled("x_official", f"官方 X 粉丝数接口失败: {e}")

    # 未配置 Token 或官方接口失败时，使用公开的 FxTwitter 兼容接口。
    if followers is None:
        try:
            resp = requests.get(
                f"https://api.fxtwitter.com/{encoded_username}",
                headers={
                    "Accept": "application/json",
                    "User-Agent": "VirtualsWatch/1.0",
                },
                timeout=6,
            )
            if resp.status_code == 200:
                user_data = resp.json().get("user") or {}
                followers = _as_nonnegative_int(
                    user_data.get("followers")
                    if user_data.get("followers") is not None
                    else user_data.get("followers_count")
                )
        except (requests.RequestException, ValueError) as e:
            warn_throttled("x_public", f"X 粉丝数抓取失败: {e}")

    cache_x_followers(username, followers)
    if followers is not None:
        warning_recovered("x_official", "官方 X 粉丝数接口")
        warning_recovered("x_public", "X 粉丝数公开接口")
    else:
        warn_throttled(
            "x_no_result",
            f"@{username} 首次粉丝数未获取到，后续不再抓取",
        )
    return followers


def ensure_x_followers(agent: dict):
    """仅在首次告警时抓取，之后所有推送复用第一次的数据。"""
    username = agent.get("x_username", "")
    if not username:
        return

    cache_key = username.lower()
    if agent.get("x_followers") is not None:
        load_persisted_x_followers_cache()
        if cache_key not in _x_followers_cache:
            cache_x_followers(username, agent["x_followers"])
        agent["x_followers"] = _x_followers_cache[cache_key]
    else:
        agent["x_followers"] = fetch_x_followers(username)


def parse_chain(attr: dict) -> str:
    """使用接口声明的链，不通过项目名称或合约地址猜测。"""
    value = attr.get("chain") or attr.get("network")
    if isinstance(value, dict):
        value = value.get("name") or value.get("slug")
    if not isinstance(value, str) or not value.strip():
        return "未知链"
    value = value.strip()
    return {
        "BASE": "Base", "ARC": "Arc", "ROBINHOOD": "Robinhood",
        "SOLANA": "Solana", "ETHEREUM": "Ethereum",
        "ARBITRUM": "Arbitrum", "BSC": "BSC",
    }.get(value.upper(), value)


def parse_launch_mode(attr: dict) -> str:
    """依据官网 launchInfo 枚举显示发射及防狙击配置。"""
    info = attr.get("launchInfo")
    if not isinstance(info, dict):
        return "未知（接口未提供）"
    mode = info.get("launchMode")
    mode_text = "普通发射" if mode == 0 else (
        f"发射类型 {mode}（未识别）" if mode is not None else "发射类型未提供"
    )
    tax_type = info.get("antiSniperTaxType")
    tax_text = {
        0: "无防狙击税",
        1: "买入防狙击税（60秒）",
        2: "买入防狙击税（98分钟）",
        3: "卖出防狙击税（98分钟）",
        4: "买卖双向防狙击税（98分钟）",
        5: "买入防狙击税（10分钟）",
    }.get(tax_type, "防狙击税设置未提供" if tax_type is None
          else f"防狙击税类型 {tax_type}（未识别）")
    parts = [mode_text, tax_text]
    if info.get("needAcf") is True:
        parts.append("ACF自动资本形成")
    if info.get("isProject60days") is True:
        parts.append("60天实验")
    return "；".join(parts)


def parse_agent(agent: dict):
    global _debug_printed
    try:
        attr        = agent.get("attributes", agent)

        # 调试模式：只打印价值相关字段
        if DEBUG_FIELDS and not _debug_printed:
            print("\n[DEBUG] 价值相关字段:")
            keywords = ["mcap", "fdv", "value", "price", "cap", "usd", "market", "virtual", "liquidity", "tvl"]
            for k, v in attr.items():
                if any(kw in k.lower() for kw in keywords):
                    print(f"  {k}: {v}")
            print()
            _debug_printed = True

        name        = attr.get("name", "Unknown")
        symbol      = attr.get("symbol", "???")
        created_raw = attr.get("launchedAt") or attr.get("createdAt", "")
        holders     = int(attr.get("holderCount") or 0)
        # mcapInVirtual 单位是 VIRTUAL 数量，乘以实时价格换算为美元
        mcap_virtual = float(attr.get("mcapInVirtual") or attr.get("fdvInVirtual") or 0)
        mcap         = mcap_virtual * get_virtual_price()
        liquidity   = float(attr.get("liquidityUsd") or 0)
        token_addr  = attr.get("preToken") or attr.get("tokenAddress") or ""
        x_url, x_username, x_followers = parse_x_profile(attr)
        # numeric_id 用于拼接 Virtuals 官网链接（/prototypes/{id}）
        numeric_id  = attr.get("id") or agent.get("id") or ""
        agent_id    = str(numeric_id) or attr.get("uid", "")

        if created_raw:
            created_dt  = datetime.fromisoformat(created_raw.replace("Z", "+00:00"))
            hours_since = (datetime.now(timezone.utc) - created_dt).total_seconds() / 3600
            time_anomaly = hours_since < -(5 / 60)
            if time_anomaly:
                hours_since = 999
            else:
                hours_since = max(hours_since, 0.0)
        else:
            hours_since = 999
            time_anomaly = True

        return {
            "id": agent_id, "name": name, "symbol": symbol,
            "hours_since": hours_since, "holders": holders,
            "mcap": mcap, "liquidity": liquidity,
            "token_addr": token_addr, "numeric_id": str(numeric_id),
            "x_url": x_url, "x_username": x_username,
            "x_followers": x_followers,
            "time_anomaly": time_anomaly,
            "chain": parse_chain(attr),
            "launch_mode": parse_launch_mode(attr),
            "launch_info": attr.get("launchInfo") or {},
            "launched_at": attr.get("launchedAt"),
        }
    except Exception as e:
        print(f"[{now()}] ⚠️  解析失败: {e}")
        return None


# ─── 条件判断 ────────────────────────────────────────────────

# 上限持有人数，超过后不再提醒
MAX_HOLDERS = 200

def current_milestone(holders: int) -> int:
    """计算当前持有人数对应的里程碑；越过200时返回封顶标记200。"""
    if holders < MIN_HOLDERS:
        return 0
    if holders >= MAX_HOLDERS:
        return MAX_HOLDERS  # 首次达到或越过200时用于发送最后一次提醒
    return (holders // HOLDER_MILESTONE_STEP) * HOLDER_MILESTONE_STEP

def should_alert(agent: dict) -> bool:
    """达到新5人里程碑时提醒；首次达到/越过200后再永久静默。"""
    if agent["hours_since"] > MAX_HOURS:
        return False
    milestone = current_milestone(agent["holders"])
    if milestone == 0:
        return False
    last = alerted_milestones.get(agent["id"], 0)
    return milestone > last


def should_alert_x_followers(agent: dict, alerted_agents: dict) -> bool:
    """X 粉丝数大于100时提醒一次；仅限上线4小时内的新项目。"""
    followers = agent.get("x_followers")
    return (
        agent.get("hours_since", 999) <= MAX_HOURS
        and followers is not None
        and int(followers) > MIN_X_FOLLOWERS_ALERT
        and agent.get("id") not in alerted_agents
    )


# ─── 格式化工具 ──────────────────────────────────────────────

def fmt_launch_brief(agent: dict, timestamp=None) -> str:
    """推送时重新计算狙击税剩余时长，向上取整到分钟。"""
    info = agent.get("launch_info") or {}
    tax = info.get("antiSniperTaxType")
    definitions = {
        1: ("买入狙击税", 60),
        2: ("买入狙击税", 98 * 60),
        3: ("卖出狙击税", 98 * 60),
        4: ("买卖狙击税", 98 * 60),
        5: ("买入狙击税", 10 * 60),
    }
    if tax in definitions:
        side, duration = definitions[tax]
        total = "60秒" if duration == 60 else f"{duration // 60}分钟"
        try:
            launched = datetime.fromisoformat(
                agent["launched_at"].replace("Z", "+00:00")
            )
            if launched.tzinfo is None:
                raise ValueError("上线时间没有时区")
            current = time.time() if timestamp is None else timestamp
            if launched.timestamp() > current:
                remaining = "尚未开始"
            else:
                seconds_left = max(0, launched.timestamp() + duration - current)
                remaining = (
                    f"余{math.ceil(seconds_left / 60)}分钟"
                    if seconds_left > 0 else "已结束"
                )
        except (KeyError, AttributeError, TypeError, ValueError):
            remaining = "剩余未知"
        result = f"{side}：总{total}，{remaining}"
    elif tax == 0:
        result = "无狙击税"
    else:
        result = "狙击税未知" if tax is None else f"狙击税类型{tax}"
    extras = []
    if info.get("launchMode") not in (None, 0):
        extras.append(f"模式{info['launchMode']}")
    if info.get("needAcf") is True:
        extras.append("ACF")
    if info.get("isProject60days") is True:
        extras.append("60天实验")
    return "｜".join([result] + extras)


def fmt_time(h: float) -> str:
    if not math.isfinite(h) or h < 0 or h >= 999:
        return "时间异常"
    return f"{int(h*60)} 分钟" if h < 1 else f"{h:.1f} 小时"

def fmt_mcap(m: float) -> str:
    """FDV 已换算为美元。"""
    if m >= 1_000_000: return f"${m/1_000_000:.2f}M"
    if m >= 1_000:     return f"${m/1_000:.1f}K"
    return f"${m:.0f}"

def fmt_usd(m: float) -> str:
    """流动性单位为美元。"""
    if m >= 1_000_000: return f"${m/1_000_000:.2f}M"
    if m >= 1_000:     return f"${m/1_000:.1f}K"
    return f"${m:.0f}"

def fmt_count(n: int) -> str:
    if n >= 1_000_000: return f"{n/1_000_000:.1f}M"
    if n >= 1_000:     return f"{n/1_000:.1f}K"
    return str(n)

def fmt_link(agent: dict) -> str:
    """统一使用 app.virtuals.io/virtuals/{numeric_id} 格式。"""
    if agent.get("numeric_id"):
        return f"https://app.virtuals.io/virtuals/{agent['numeric_id']}"
    return "https://app.virtuals.io/prototypes"

def now() -> str:
    return datetime.now().strftime("%H:%M:%S")


def fmt_push_time(timestamp=None) -> str:
    """返回北京时间，用于所有对外推送。"""
    if timestamp is None:
        current = datetime.now(BEIJING_TZ)
    else:
        current = datetime.fromtimestamp(float(timestamp), BEIJING_TZ)
    return current.strftime("%Y-%m-%d %H:%M:%S")


def fmt_virtual_market_price(price: float) -> str:
    if price >= 10:
        return f"${price:,.2f}"
    if price >= 0.1:
        return f"${price:.4f}"
    return f"${price:.6f}"


def _virtual_event_direction(event: dict) -> tuple:
    directions = {
        item["direction"] for item in event.get("momentum_alerts", [])
    }
    directions.update(
        item["direction"] for item in event.get("level_events", [])
    )
    if directions == {"up"}:
        return "📈 上涨异动", "red"
    if directions == {"down"}:
        return "📉 下跌异动", "green"
    return "⚡ 多周期异动", "orange"


def _virtual_window_lines(event: dict) -> list:
    hits = event.get("window_hits") or []
    if not hits:
        return ["无（本次由关键价位触发）"]
    seen = set()
    lines = []
    for hit in hits:
        key = (hit.get("key"), "up" if hit.get("change", 0) >= 0 else "down")
        if key in seen:
            continue
        seen.add(key)
        lines.append(f"{hit['label']} {hit['change'] * 100:+.2f}%")
    return lines


def _virtual_level_lines(event: dict) -> list:
    lines = []
    for item in event.get("level_events") or []:
        action = "突破" if item["direction"] == "up" else "跌破"
        lines.append(f"{action} {fmt_virtual_market_price(item['level'])}")
    return lines or ["无"]


def build_virtual_market_text(event: dict) -> str:
    """纯函数：生成 Telegram/日志可读的独立行情消息。"""
    direction_text, _template = _virtual_event_direction(event)
    window_text = "；".join(_virtual_window_lines(event))
    level_text = "；".join(_virtual_level_lines(event))
    market_time = fmt_push_time(event["ts"])
    push_time = fmt_push_time()
    return (
        f"📊 *VIRTUAL 官方代币异动*\n"
        f"━━━━━━━━━━━━━━\n"
        f"方向: {direction_text}\n"
        f"现价: *{fmt_virtual_market_price(event['price'])}*\n"
        f"命中窗口涨跌: {window_text}\n"
        f"关键价位: {level_text}\n"
        f"数据源: {event['source']}\n"
        f"行情时间（北京）: {market_time}\n"
        f"推送时间（北京）: {push_time}\n"
        f"━━━━━━━━━━━━━━\n"
        f"[查看 VIRTUAL 行情]({VIRTUAL_MARKET_LINK})"
    )


# ─── Telegram 推送 ───────────────────────────────────────────

def send_telegram(agent: dict) -> bool:
    if not TELEGRAM_BOT_TOKEN:
        print(f"[{now()}] ⚠️  Telegram 未配置，跳过推送")
        return False

    addr = agent["token_addr"] or "暂无"
    reasons = agent.get("alert_reasons") or []
    reason_line = f"🎯 {'；'.join(reasons)}\n" if reasons else ""
    x_line = ""
    if agent.get("x_url"):
        x_name = (
            f"@{agent['x_username'].replace('_', chr(92) + '_')}"
            if agent.get("x_username") else "项目方 X"
        )
        followers = agent.get("x_followers")
        follower_text = (
            f"（粉丝 {fmt_count(followers)}）"
            if followers is not None else ""
        )
        x_line = f"🐦 X: [{x_name}]({agent['x_url']}) {follower_text}\n"

    push_time = fmt_push_time()
    text = (
        f"🚨 *{agent['name']}* (${agent['symbol']})｜{agent.get('chain', '未知链')}\n"
        f"🚀 {fmt_launch_brief(agent)}\n"
        f"{reason_line}"
        f"👥 {agent['holders']}人｜上线 {fmt_time(agent['hours_since'])}\n"
        f"📈 FDV {fmt_mcap(agent['mcap'])}｜流动性 {fmt_usd(agent['liquidity'])}\n"
        f"🕐 {push_time}（北京）\n"
        f"{x_line}"
        f"CA: `{addr}`\n"
        f"[在 Virtuals 查看]({fmt_link(agent)})"
    )
    try:
        resp = requests.post(
            f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage",
            json={"chat_id": TELEGRAM_CHAT_ID, "text": text,
                  "parse_mode": "Markdown", "disable_web_page_preview": False},
            timeout=10
        )
        if resp.status_code == 200:
            print(f"[{now()}] ✅ Telegram 推送成功: {agent['name']}")
            return True
        print(f"[{now()}] ❌ Telegram 失败 {resp.status_code}: {resp.text[:200]}")
        return False
    except requests.RequestException as e:
        print(f"[{now()}] ❌ Telegram 网络错误: {redact_sensitive(e)}")
        return False


# ─── 飞书推送 ────────────────────────────────────────────────

def _feishu_sign(timestamp: str) -> str:
    """生成飞书签名（仅在开启签名校验时使用）。"""
    import hmac, hashlib, base64
    key = f"{timestamp}\n{FEISHU_SECRET}".encode("utf-8")
    sign = hmac.new(key, digestmod=hashlib.sha256).digest()
    return base64.b64encode(sign).decode("utf-8")


def send_virtual_market_telegram(event: dict) -> bool:
    """发送独立的 VIRTUAL 行情消息，不借用打新 agent 字段。"""
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        print(f"[{now()}] ⚠️  Telegram 未配置，跳过 VIRTUAL 行情推送")
        return False
    try:
        resp = requests.post(
            f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage",
            json={
                "chat_id": TELEGRAM_CHAT_ID,
                "text": build_virtual_market_text(event),
                "parse_mode": "Markdown",
                "disable_web_page_preview": False,
            },
            timeout=10,
        )
        if resp.status_code == 200:
            print(f"[{now()}] ✅ Telegram VIRTUAL 行情推送成功")
            return True
        print(
            f"[{now()}] ❌ Telegram VIRTUAL 行情推送失败 "
            f"{resp.status_code}: {resp.text[:200]}"
        )
        return False
    except requests.RequestException as exc:
        print(
            f"[{now()}] ❌ Telegram VIRTUAL 行情网络错误: "
            f"{redact_sensitive(exc)}"
        )
        return False


def send_virtual_market_feishu(event: dict) -> bool:
    """发送独立的 VIRTUAL 行情飞书卡片，并保持签名校验。"""
    if not FEISHU_WEBHOOK:
        print(f"[{now()}] ⚠️  飞书未配置，跳过 VIRTUAL 行情推送")
        return False

    direction_text, template = _virtual_event_direction(event)
    window_text = "\n".join(f"• {line}" for line in _virtual_window_lines(event))
    level_text = "\n".join(f"• {line}" for line in _virtual_level_lines(event))
    market_time = fmt_push_time(event["ts"])
    push_time = fmt_push_time()
    card = {
        "config": {"wide_screen_mode": True},
        "header": {
            "title": {
                "tag": "plain_text",
                "content": f"{direction_text}｜VIRTUAL 官方代币",
            },
            "template": template,
        },
        "elements": [
            {
                "tag": "div",
                "fields": [
                    {
                        "is_short": True,
                        "text": {
                            "tag": "lark_md",
                            "content": (
                                f"**💵 当前价格**\n"
                                f"{fmt_virtual_market_price(event['price'])}"
                            ),
                        },
                    },
                    {
                        "is_short": True,
                        "text": {
                            "tag": "lark_md",
                            "content": f"**🕐 行情时间（北京）**\n{market_time}",
                        },
                    },
                    {
                        "is_short": True,
                        "text": {
                            "tag": "lark_md",
                            "content": f"**📨 推送时间（北京）**\n{push_time}",
                        },
                    },
                ],
            },
            {
                "tag": "div",
                "text": {
                    "tag": "lark_md",
                    "content": f"**📊 命中窗口涨跌**\n{window_text}",
                },
            },
            {
                "tag": "div",
                "text": {
                    "tag": "lark_md",
                    "content": f"**🎯 关键价位**\n{level_text}",
                },
            },
            {
                "tag": "div",
                "text": {
                    "tag": "lark_md",
                    "content": f"**🔎 数据源**\n{event['source']}",
                },
            },
            {
                "tag": "action",
                "actions": [
                    {
                        "tag": "button",
                        "text": {"tag": "plain_text", "content": "查看行情 →"},
                        "type": "primary",
                        "url": VIRTUAL_MARKET_LINK,
                    }
                ],
            },
        ],
    }
    payload = {"msg_type": "interactive", "card": card}
    if FEISHU_SECRET:
        timestamp = str(int(time.time()))
        payload["timestamp"] = timestamp
        payload["sign"] = _feishu_sign(timestamp)
    try:
        resp = requests.post(FEISHU_WEBHOOK, json=payload, timeout=10)
        data = resp.json()
        if data.get("code") == 0 or data.get("StatusCode") == 0:
            print(f"[{now()}] ✅ 飞书 VIRTUAL 行情推送成功")
            return True
        print(f"[{now()}] ❌ 飞书 VIRTUAL 行情推送失败: {data}")
        return False
    except (requests.RequestException, ValueError) as exc:
        print(f"[{now()}] ❌ 飞书 VIRTUAL 行情网络错误: {exc}")
        return False


def send_feishu(agent: dict) -> bool:
    if not FEISHU_WEBHOOK:
        print(f"[{now()}] ⚠️  飞书未配置，跳过推送")
        return False

    link     = fmt_link(agent)
    addr     = agent["token_addr"] or "暂无"
    dex_chain = {
        "Base": "base", "Solana": "solana", "Ethereum": "ethereum",
        "Arbitrum": "arbitrum", "BSC": "bsc",
    }.get(agent.get("chain"))
    dex_link = (
        f"https://dexscreener.com/{dex_chain}/{agent['token_addr']}"
        if dex_chain and agent["token_addr"] else ""
    )

    action_buttons = [
        {
            "tag": "button",
            "text": {"tag": "plain_text", "content": "Virtuals 页面 →"},
            "type": "primary",
            "url": link
        }
    ]
    if dex_link:
        action_buttons.append({
            "tag": "button",
            "text": {"tag": "plain_text", "content": "DEX Screener →"},
            "type": "default",
            "url": dex_link
        })
    if agent.get("x_url"):
        action_buttons.append({
            "tag": "button",
            "text": {"tag": "plain_text", "content": "项目方 X →"},
            "type": "default",
            "url": agent["x_url"]
        })

    x_fields = []
    if agent.get("x_url"):
        x_name = (
            f"@{agent['x_username']}"
            if agent.get("x_username") else "项目方 X"
        )
        followers = agent.get("x_followers")
        follower_text = (
            f"\n粉丝 {fmt_count(followers)}"
            if followers is not None else ""
        )
        x_fields.append({
            "is_short": True,
            "text": {
                "tag": "lark_md",
                "content": (
                    f"**🐦 项目方 X**\n"
                    f"[{x_name}]({agent['x_url']}){follower_text}"
                )
            }
        })

    reason_fields = []
    reasons = agent.get("alert_reasons") or []
    if reasons:
        reason_fields.append({
            "is_short": False,
            "text": {
                "tag": "lark_md",
                "content": f"**🎯 触发条件**\n{'；'.join(reasons)}",
            },
        })

    push_time = fmt_push_time()
    card = {
        "config": {"wide_screen_mode": True},
        "header": {
            "title": {"tag": "plain_text", "content": f"🚨 {agent['symbol']}｜{agent.get('chain', '未知链')}"},
            "template": "red"
        },
        "elements": [
            {
                "tag": "div",
                "fields": [
                    {
                        "is_short": True,
                        "text": {"tag": "lark_md",
                                 "content": f"**🤖 代币**\n{agent['name']} (${agent['symbol']})"}
                    },
                    {
                        "is_short": True,
                        "text": {"tag": "lark_md",
                                 "content": f"**📈 FDV**\n{fmt_mcap(agent['mcap'])}"}
                    },
                    {
                        "is_short": True,
                        "text": {"tag": "lark_md",
                                 "content": f"**💧 流动性**\n{fmt_usd(agent['liquidity'])}"}
                    },
                    {
                        "is_short": True,
                        "text": {"tag": "lark_md",
                                 "content": f"**⏱ 上线时间**\n{fmt_time(agent['hours_since'])}"}
                    },
                    {
                        "is_short": True,
                        "text": {"tag": "lark_md",
                                 "content": f"**👥 持有人数**\n{agent['holders']} 人"}
                    },
                    {
                        "is_short": True,
                        "text": {"tag": "lark_md",
                                 "content": f"**📨 推送时间（北京）**\n{push_time}"}
                    },
                ] + x_fields + reason_fields
            },
            {
                "tag": "div",
                "text": {"tag": "lark_md",
                         "content": f"**🌐 所属链**\n{agent.get('chain', '未知链')}"}
            },
            {
                "tag": "div",
                "text": {"tag": "lark_md",
                         "content": f"**🚀 发射**\n{fmt_launch_brief(agent)}"}
            },
            {
                "tag": "div",
                "text": {"tag": "lark_md",
                         "content": f"**📋 合约地址**\n`{addr}`"}
            },
            {"tag": "hr"},
            {
                "tag": "action",
                "actions": action_buttons
            }
        ]
    }

    payload = {"msg_type": "interactive", "card": card}

    # 如果配置了签名校验，加入签名
    if FEISHU_SECRET:
        ts = str(int(time.time()))
        payload["timestamp"] = ts
        payload["sign"]      = _feishu_sign(ts)

    try:
        resp = requests.post(FEISHU_WEBHOOK, json=payload, timeout=10)
        data = resp.json()
        if data.get("code") == 0 or data.get("StatusCode") == 0:
            print(f"[{now()}] ✅ 飞书推送成功: {agent['name']}")
            return True
        print(f"[{now()}] ❌ 飞书推送失败: {data}")
        return False
    except requests.RequestException as e:
        print(f"[{now()}] ❌ 飞书网络错误: {e}")
        return False


# ─── VIRTUAL 行情单轮检查 ────────────────────────────────────

def monitor_virtual_market() -> bool:
    """独立执行一轮 VIRTUAL 行情检查；失败不会抛到打新监控。"""
    store = get_virtual_market_store()
    quote_data = fetch_virtual_market_quote()
    candidate = _positive_float(quote_data.get("price"))
    if candidate is None:
        errors = "；".join(quote_data.get("errors") or []) or "所有行情源均无有效报价"
        warn_throttled("virtual_quote", f"VIRTUAL 行情获取失败: {errors}")
        return False
    warning_recovered("virtual_quote", "VIRTUAL 行情")

    sample_ts = float(quote_data.get("ts") or time.time())
    previous = store.last_sample()
    previous_price = float(previous["price"]) if previous else 0.0
    pending = store.get_state("jump_pending")
    accepted, new_pending, reason = validate_virtual_market_sample(
        previous_price, quote_data, pending, sample_ts
    )
    store.set_state("jump_pending", new_pending, sample_ts)

    if not accepted:
        # 暂缓的异常报价不得污染FDV；本轮沿用最后一个已校验价格。
        if previous_price > 0:
            _virtual_price_cache.update({
                "price": previous_price,
                "ts": sample_ts,
                "source": previous.get("source", "历史已校验行情"),
            })
        print(
            f"[{now()}] ⚠️  VIRTUAL 候选价 {fmt_virtual_market_price(candidate)} "
            f"未入库（{reason}，来源: {quote_data.get('source', '未知')}）"
        )
        return False

    _virtual_price_cache.update({
        "price": candidate,
        "ts": sample_ts,
        "source": quote_data.get("source", ""),
    })
    sample = {
        "ts": sample_ts,
        "price": candidate,
        "source": quote_data.get("source", "未知"),
        "official_price": quote_data.get("official_price"),
        "gate_price": quote_data.get("gate_price"),
        "binance_price": quote_data.get("binance_price"),
    }
    store.add_sample(sample)

    changes = calculate_virtual_window_changes(
        store.samples, candidate, sample_ts
    )
    momentum_state = store.get_state("momentum_state", _default_momentum_state())
    momentum_alerts, momentum_state = evaluate_virtual_momentum(
        changes, candidate, sample_ts, momentum_state
    )
    store.set_state("momentum_state", momentum_state, sample_ts)
    level_events = evaluate_virtual_critical_levels(candidate, sample_ts, store)

    if not momentum_alerts and not level_events:
        return True

    grouped_hits = collect_virtual_momentum_hits(changes)
    if momentum_alerts:
        window_hits = [
            hit for alert in momentum_alerts for hit in alert["hits"]
        ]
    else:
        # 单独由关键价位触发时，也附上当前已命中的窗口信息。
        window_hits = grouped_hits["up"] + grouped_hits["down"]
    event = {
        "ts": sample_ts,
        "price": candidate,
        "source": quote_data.get("source", "未知"),
        "momentum_alerts": momentum_alerts,
        "window_hits": window_hits,
        "level_events": level_events,
    }
    directions = sorted({
        item["direction"] for item in momentum_alerts + level_events
    })
    print(
        f"[{now()}] 🚨 VIRTUAL 行情异动: {','.join(directions)}，"
        f"合并为一条消息推送"
    )
    send_virtual_market_telegram(event)
    send_virtual_market_feishu(event)
    return True


# ─── 主循环 ──────────────────────────────────────────────────

def print_banner():
    tg = "✅ 已配置" if TELEGRAM_BOT_TOKEN else "⚠️  未配置（环境变量 TelegramBotAPI 未设置）"
    fs = "✅ 已配置" if FEISHU_WEBHOOK     else "⚠️  未配置（环境变量 Feishubot 未设置）"
    print("=" * 55)
    print("  Virtuals Protocol 打新监控")
    print("=" * 55)
    print(f"  条件1 : 上线时间 ≤ {MAX_HOURS} 小时")
    print(
        f"  条件2 : 持有人数从 {MIN_HOLDERS} 人起，"
        f"每增加 {HOLDER_MILESTONE_STEP} 人提醒一次"
    )
    print(f"  条件3 : 项目方 X 粉丝数 > {MIN_X_FOLLOWERS_ALERT} 人")
    print(
        f"  范围  : {MIN_HOLDERS} 人起；首次达到/越过 "
        f"{MAX_HOLDERS} 人最后提醒一次，之后静默"
    )
    print(f"  刷新  : 每 {POLL_INTERVAL} 秒")
    print("  VIRTUAL 行情: 5m ±3%｜15m ±5%｜1h ±8%")
    print("                 6h +15%/-12%｜24h +20%/-18%")
    print("  行情防刷屏: 同方向30分钟冷却；关键价位单方向4小时冷却")
    print(f"  Telegram : {tg}")
    print(f"  飞书     : {fs}")
    print("=" * 55)
    print()


def in_summary_window() -> bool:
    """当前时间是否在 19:00~23:30 的整点汇报窗口内。"""
    t = datetime.now()
    if t.hour < SUMMARY_START_HOUR:
        return False
    if t.hour > SUMMARY_END_HOUR:
        return False
    if t.hour == SUMMARY_END_HOUR and t.minute > SUMMARY_END_MINUTE:
        return False
    return True


def send_hourly_summary():
    """发送整点汇报到 Telegram 和飞书。"""
    t        = datetime.now(BEIJING_TZ)
    hour_str = t.strftime("%H:00")
    triggered = hour_stats["triggered"]
    total     = hour_stats["total_seen"]
    count     = len(triggered)
    push_time = fmt_push_time()

    # ── Telegram ──────────────────────────────────────────────
    if TELEGRAM_BOT_TOKEN:
        if count > 0:
            token_lines = "\n".join(
                f"  • {a['name']} (${a['symbol']}) — {a['holders']} 人"
                for a in triggered[-10:]  # 最多显示10条
            )
            body = f"共 {count} 个代币触发条件：\n{token_lines}"
        else:
            body = "本统计周期无代币触发告警条件。"

        text = (
            f"🕐 *每日19:00监控汇报*\n"
            f"━━━━━━━━━━━━━━\n"
            f"📊 扫描代币数: {total}\n"
            f"🔔 触发告警数: {count}\n"
            f"📨 推送时间（北京）: {push_time}\n"
            f"━━━━━━━━━━━━━━\n"
            f"{body}\n"
            f"━━━━━━━━━━━━━━\n"
            f"✅ 监控程序运行中"
        )
        try:
            resp = requests.post(
                f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage",
                json={"chat_id": TELEGRAM_CHAT_ID, "text": text,
                      "parse_mode": "Markdown"},
                timeout=10
            )
            if resp.status_code == 200:
                print(f"[{now()}] ✅ Telegram 整点汇报已发送")
            else:
                print(f"[{now()}] ❌ Telegram 汇报失败: {resp.text[:100]}")
        except Exception as e:
            print(f"[{now()}] ❌ Telegram 汇报错误: {e}")

    # ── 飞书 ──────────────────────────────────────────────────
    if FEISHU_WEBHOOK:
        if count > 0:
            token_lines = "\n".join(
                f"• {a['name']} (${a['symbol']}) — {a['holders']} 人"
                for a in triggered[-10:]
            )
            detail_text = f"**触发代币**\n{token_lines}"
        else:
            detail_text = "本统计周期无代币触发告警条件。"

        card = {
            "config": {"wide_screen_mode": True},
            "header": {
                "title": {"tag": "plain_text", "content": "🕐 每日19:00监控汇报"},
                "template": "blue"
            },
            "elements": [
                {
                    "tag": "div",
                    "fields": [
                        {
                            "is_short": True,
                            "text": {"tag": "lark_md",
                                     "content": f"**📊 扫描代币数**\n{total}"}
                        },
                        {
                            "is_short": True,
                            "text": {"tag": "lark_md",
                                     "content": f"**🔔 触发告警数**\n{count}"}
                        },
                        {
                            "is_short": False,
                            "text": {"tag": "lark_md",
                                     "content": f"**📨 推送时间（北京）**\n{push_time}"}
                        },
                    ]
                },
                {"tag": "hr"},
                {
                    "tag": "div",
                    "text": {"tag": "lark_md", "content": detail_text}
                },
                {"tag": "hr"},
                {
                    "tag": "div",
                    "text": {"tag": "lark_md", "content": "✅ 监控程序运行中"}
                }
            ]
        }
        payload = {"msg_type": "interactive", "card": card}
        if FEISHU_SECRET:
            ts = str(int(time.time()))
            payload["timestamp"] = ts
            payload["sign"]      = _feishu_sign(ts)
        try:
            resp = requests.post(FEISHU_WEBHOOK, json=payload, timeout=10)
            data = resp.json()
            if data.get("code") == 0 or data.get("StatusCode") == 0:
                print(f"[{now()}] ✅ 飞书整点汇报已发送")
            else:
                print(f"[{now()}] ❌ 飞书汇报失败: {data}")
        except Exception as e:
            print(f"[{now()}] ❌ 飞书汇报错误: {e}")

    # 重置本小时统计
    hour_stats["triggered"] = []
    hour_stats["total_seen"] = 0


def check_program_health(store, issues, timestamp=None):
    """每个核心监控模块独立计时；持续异常十分钟后告警，成功发送后静默。"""
    timestamp = time.time() if timestamp is None else timestamp
    states = store.get_state("program_health", {})
    for key, reason in issues.items():
        state = states.get(key)
        if not reason:
            if state:
                if not state.get("recovered_at"):
                    print(f"[{now()}] ✅ {key}异常已恢复")
                    state["recovered_at"] = timestamp
                if (state["notified"]
                        or state["recovered_at"] - state["since"] < HEALTH_ALERT_SECONDS):
                    states.pop(key, None)
                    continue
                # 断网期间飞书也不可达时，恢复后补发已达到阈值的异常通知。
                reason = state["reason"]
            else:
                continue
        elif state and state.get("recovered_at") and state["notified"]:
            state = None
        if not state:
            state = {"since": timestamp, "notified": False, "last_attempt": 0}
        state["reason"] = redact_sensitive(reason)
        states[key] = state
        if (timestamp - state["since"] < HEALTH_ALERT_SECONDS
                or state["notified"]
                or timestamp - state["last_attempt"] < 60):
            continue
        state["last_attempt"] = timestamp
        end_time = state.get("recovered_at", timestamp)
        recovery_text = (
            f"异常已恢复（北京）：{fmt_push_time(state['recovered_at'])}"
            if state.get("recovered_at") else "程序正在继续重试。"
        )
        message = (
            f"🚨 VirtualsWatch 程序持续异常\n"
            f"异常模块：{key}\n异常原因：{state['reason'][:500]}\n"
            f"开始时间（北京）：{fmt_push_time(state['since'])}\n"
            f"持续时间：{int((end_time - state['since']) / 60)}分钟\n"
            f"推送时间（北京）：{fmt_push_time(timestamp)}\n"
            f"{recovery_text}"
        )
        if not FEISHU_WEBHOOK:
            warn_throttled("health_no_webhook", "未配置飞书，无法发送程序异常通知")
            continue
        payload = {"msg_type": "text", "content": {"text": message}}
        if FEISHU_SECRET:
            ts = str(int(time.time()))
            payload.update(timestamp=ts, sign=_feishu_sign(ts))
        try:
            response = requests.post(FEISHU_WEBHOOK, json=payload, timeout=10)
            response.raise_for_status()
            result = response.json()
            if result.get("code") == 0 or result.get("StatusCode") == 0:
                state["notified"] = True
                print(f"[{now()}] 🚨 {key}持续异常通知已发送到飞书")
            else:
                warn_throttled("health_push", f"飞书异常通知发送失败: {result}")
        except (requests.RequestException, ValueError) as exc:
            warn_throttled("health_push", f"飞书异常通知网络错误: {exc}")
    store.set_state("program_health", states, timestamp)


def send_startup_self_check(store, issues, project_count, started_at) -> bool:
    """新进程完成首次数据检查后，只尝试发送一条飞书启动自检。"""
    if not FEISHU_WEBHOOK:
        print(f"[{now()}] ⚠️  飞书未配置，无法发送启动自检")
        return False

    scan_issue = issues.get("项目扫描", "")
    market_issue = issues.get("VIRTUAL行情", "")
    scan_status = (
        f"⚠️ {redact_sensitive(scan_issue)[:120]}"
        if scan_issue else f"✅ 正常（获取 {project_count} 个项目）"
    )
    market_status = (
        f"⚠️ {redact_sensitive(market_issue)[:120]}"
        if market_issue else "✅ 正常"
    )
    price = _positive_float(_virtual_price_cache.get("price"))
    if not market_issue and price is not None:
        market_status += f"（{fmt_virtual_market_price(price)}）"
    database_ok = store.conn is not None
    database_status = "✅ 已连接" if database_ok else "⚠️ 已降级为内存，缓存无法持久保存"
    icon = "⚠️" if scan_issue or market_issue or not database_ok else "✅"
    message = (
        f"{icon} VirtualsWatch 启动自检\n"
        f"启动时间（北京）：{fmt_push_time(started_at)}\n"
        f"项目扫描：{scan_status}\n"
        f"VIRTUAL 行情：{market_status}\n"
        f"缓存数据库：{database_status}\n"
        f"扫描间隔：{POLL_INTERVAL}秒｜新项目窗口：{MAX_HOURS}小时\n"
        f"推送时间（北京）：{fmt_push_time()}\n"
        "收到此消息表示飞书推送通道正常；程序继续监控。"
    )
    payload = {"msg_type": "text", "content": {"text": message}}
    if FEISHU_SECRET:
        ts = str(int(time.time()))
        payload.update(timestamp=ts, sign=_feishu_sign(ts))
    try:
        response = requests.post(FEISHU_WEBHOOK, json=payload, timeout=10)
        response.raise_for_status()
        result = response.json()
        if isinstance(result, dict) and (
            result.get("code") == 0 or result.get("StatusCode") == 0
        ):
            print(f"[{now()}] ✅ 飞书启动自检已发送")
            return True
        print(f"[{now()}] ❌ 飞书启动自检发送失败：接口未确认成功，监控继续")
    except (requests.RequestException, ValueError) as exc:
        print(f"[{now()}] ❌ 飞书启动自检发送失败：{redact_sensitive(exc)}，监控继续")
    return False


def run():
    started_at = time.time()
    print_banner()
    cycle = 0

    global last_summary_hour

    # X 粉丝数和已触发项目都跨重启保存，防止后台重启后重新抓取或重复提醒。
    load_persisted_x_followers_cache()
    market_store = get_virtual_market_store()
    x_alerted_agents = market_store.get_state("x_follower_alerted_agents", {})
    if not isinstance(x_alerted_agents, dict):
        x_alerted_agents = {}
    saved_holder_milestones = market_store.get_state(
        "holder_alerted_milestones", None
    )
    holder_state_initialized = isinstance(saved_holder_milestones, dict)
    if holder_state_initialized:
        for agent_id, milestone in saved_holder_milestones.items():
            try:
                alerted_milestones[str(agent_id)] = int(milestone)
            except (TypeError, ValueError):
                continue

    while True:
        cycle += 1
        cycle_started = time.monotonic()

        # 行情检查与打新 API 完全独立；无论结果如何都继续本轮打新扫描。
        issues = {}
        try:
            market_ok = monitor_virtual_market()
            issues["VIRTUAL行情"] = "无法获取或校验有效行情" if not market_ok else ""
        except Exception as e:
            issues["VIRTUAL行情"] = redact_sensitive(e)
            print(f"[{now()}] ⚠️  VIRTUAL 行情检查内部错误，继续打新监控: {e}")

        # ── 整点汇报检查 ──────────────────────────────────────
        t = datetime.now(BEIJING_TZ)
        summary_date = t.strftime("%Y-%m-%d")
        if t.hour == 19:
            if market_store.get_state("daily_summary_date") != summary_date:
                market_store.set_state("daily_summary_date", summary_date, time.time())
                print(f"[{now()}] 📊 每日19:00汇报发送中...")
                send_hourly_summary()

        # ── 拉取数据 ──────────────────────────────────────────
        try:
            agents_raw = fetch_new_agents()
            issues["项目扫描"] = _fetch_issue or ("未获取到项目数据" if not agents_raw else "")
        except Exception as exc:
            agents_raw = []
            issues["项目扫描"] = redact_sensitive(exc)
            warn_throttled("scan_exception", f"项目扫描内部错误: {exc}")
        check_program_health(market_store, issues)
        if cycle == 1:
            send_startup_self_check(market_store, issues, len(agents_raw), started_at)
        if not agents_raw:
            elapsed = time.monotonic() - cycle_started
            sleep_for = max(0.0, POLL_INTERVAL - elapsed)
            print(
                f"[{now()}] ⚠️  第 {cycle} 轮｜未获取到项目｜"
                f"耗时 {elapsed:.1f}s｜{sleep_for:.1f}s 后重试"
            )
            time.sleep(sleep_for)
            continue

        triggered_this_round = []
        x_scans_this_round = 0
        x_alert_state_dirty = False
        holder_state_dirty = False
        monitored_count = 0
        anomaly_count = 0
        hour_stats["total_seen"] += len(agents_raw)

        for raw in agents_raw:
            agent = parse_agent(raw)
            if not agent:
                continue
            if agent.get("time_anomaly"):
                anomaly_count += 1
                continue
            if agent["hours_since"] > MAX_HOURS + 0.5:
                continue
            monitored_count += 1

            milestone = current_milestone(agent["holders"])
            if not holder_state_initialized:
                # 首次升级只建立当前基线，避免部署重启造成重复推送。
                if milestone:
                    alerted_milestones[agent["id"]] = milestone
                    holder_state_dirty = True
                holder_alert = False
            else:
                holder_alert = should_alert(agent)

            # 所有4小时内的新项目都扫描一次 X；联网抓取按轮限速，剩余项目下轮继续。
            x_alert = False
            username = agent.get("x_username", "")
            if username and agent["hours_since"] <= MAX_HOURS:
                cache_key = username.lower()
                needs_network = (
                    agent.get("x_followers") is None
                    and cache_key not in _x_followers_cache
                )
                if not needs_network or holder_alert or x_scans_this_round < X_SCAN_LIMIT_PER_CYCLE:
                    if needs_network:
                        x_scans_this_round += 1
                    ensure_x_followers(agent)

                x_alert = should_alert_x_followers(agent, x_alerted_agents)

            alert = holder_alert or x_alert
            if alert:
                reasons = []
                if holder_alert:
                    alerted_milestones[agent["id"]] = milestone
                    holder_state_dirty = True
                    if agent["holders"] >= MAX_HOLDERS:
                        reasons.append(
                            f"持有人升至 {agent['holders']} 人（达到/越过 "
                            f"{MAX_HOLDERS} 人上限，最后提醒一次）"
                        )
                    else:
                        reasons.append(f"持有人达到 {milestone} 人")
                if x_alert:
                    followers = int(agent["x_followers"])
                    reasons.append(f"项目方 X 粉丝 {fmt_count(followers)}（> {MIN_X_FOLLOWERS_ALERT}）")
                    x_alerted_agents[agent["id"]] = {
                        "followers": followers,
                        "username": agent.get("x_username", ""),
                        "alerted_at": time.time(),
                    }
                    x_alert_state_dirty = True
                agent["alert_reasons"] = reasons
                triggered_this_round.append(agent)
                # 记入本小时统计
                if not any(a["id"] == agent["id"] for a in hour_stats["triggered"]):
                    hour_stats["triggered"].append(agent)

        if x_alert_state_dirty:
            market_store.set_state(
                "x_follower_alerted_agents", x_alerted_agents, time.time()
            )
        if holder_state_dirty or not holder_state_initialized:
            market_store.set_state(
                "holder_alerted_milestones",
                alerted_milestones,
                time.time(),
            )
        holder_state_initialized = True

        if triggered_this_round:
            print(
                f"[{now()}] ⚡ 发现 {len(triggered_this_round)} "
                f"个新代币满足条件，发送推送"
            )
            for agent in triggered_this_round:
                print(
                    f"[{now()}] 🚨 {agent['name']} ${agent['symbol']}｜"
                    f"所属链 {agent.get('chain', '未知链')}｜"
                    f"{fmt_launch_brief(agent)}｜"
                    f"{'；'.join(agent['alert_reasons'])}｜"
                    f"上线 {fmt_time(agent['hours_since'])}｜"
                    f"持有人 {agent['holders']}"
                )
                send_telegram(agent)
                send_feishu(agent)

        elapsed = time.monotonic() - cycle_started
        sleep_for = max(0.0, POLL_INTERVAL - elapsed)
        price = _positive_float(_virtual_price_cache.get("price"))
        price_text = (
            fmt_virtual_market_price(price) if price is not None else "暂无"
        )
        anomaly_text = (
            f"｜时间异常 {anomaly_count}" if anomaly_count else ""
        )
        print(
            f"[{now()}] ✅ 第 {cycle} 轮｜获取 {len(agents_raw)}｜"
            f"监控 {monitored_count}｜X扫描 {x_scans_this_round}｜"
            f"告警 {len(triggered_this_round)}{anomaly_text}｜"
            f"VIRTUAL {price_text}｜耗时 {elapsed:.1f}s｜"
            f"休眠 {sleep_for:.1f}s"
        )
        time.sleep(sleep_for)


if __name__ == "__main__":
    configure_runtime_logging()
    try:
        run()
    except KeyboardInterrupt:
        print("\n\n监控已停止。")
