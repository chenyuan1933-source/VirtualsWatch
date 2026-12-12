#!/usr/bin/env python3
"""Read-only Virtuals sniper-tax receipts and buyback reconciliation."""
import argparse
import csv
import io
import json
import os
import re
import sqlite3
import threading
import time
import uuid
import webbrowser
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone, timedelta
from decimal import Decimal, getcontext
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse, parse_qs

import requests
from Crypto.Hash import keccak
from buyback_rhythm import DISCLAIMER, RhythmStore, dispatch, feishu_configured, project_key

getcontext().prec = 60
ROOT = Path(__file__).resolve().parent
DEFAULT_CA = "0x6457dA6FCA3C807b7f430770DbBe8aB5a767234A"
DEFAULT_COLLECTOR = "0x32487287c65f11d53bbca89c2472171eb09bf337"
TRANSFER = "0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef"
ZERO = "0x" + "0" * 40
CHAINS = {
    "ROBINHOOD": (4663, "https://rpc.mainnet.chain.robinhood.com", "https://robinscan.io"),
    "BASE": (8453, "https://mainnet.base.org", "https://basescan.org"),
    "ARC": (5042, "https://rpc.mainnet.arc.io", "https://arcscan.app"),
}
DURATIONS = {0: 0, 1: 60, 2: 5880, 3: 5880, 4: 5880, 5: 600}
SIDES = {0: "无狙击税", 1: "买入", 2: "买入", 3: "卖出", 4: "买卖双向", 5: "买入"}
BJ = timezone(timedelta(hours=8))


class QueryError(Exception):
    pass


def address(value):
    if not isinstance(value, str) or not re.fullmatch(r"0x[0-9a-fA-F]{40}", value):
        raise QueryError("请输入完整的 EVM 合约/钱包地址（0x加40位字符）")
    return value.lower()


def selector(signature):
    return "0x" + keccak.new(digest_bits=256, data=signature.encode()).hexdigest()[:8]


def topic_address(value):
    return "0x" + address(value)[2:].rjust(64, "0")


def bj_time(value):
    return datetime.fromtimestamp(value, BJ).strftime("%Y-%m-%d %H:%M:%S")


def decode_text(raw):
    data = bytes.fromhex(raw[2:])
    if len(data) == 32:
        return data.rstrip(b"\0").decode("utf-8", errors="replace")
    offset = int.from_bytes(data[:32], "big")
    length = int.from_bytes(data[offset:offset + 32], "big")
    return data[offset + 32:offset + 32 + length].decode("utf-8", errors="replace")


class Rpc:
    def __init__(self, url, chain_id):
        self.url = url
        self.chain_id = chain_id
        self.lock = threading.Lock()
        self.cache = sqlite3.connect(ROOT / "cache.sqlite3", check_same_thread=False)
        self.cache.execute("CREATE TABLE IF NOT EXISTS cache (key TEXT PRIMARY KEY, value TEXT)")
        self.cache.commit()

    def close(self):
        self.cache.close()

    def cached(self, key, fetch):
        key = f"{self.chain_id}:{key}"
        with self.lock:
            row = self.cache.execute("SELECT value FROM cache WHERE key=?", (key,)).fetchone()
        if row:
            return json.loads(row[0])
        value = fetch()
        if value is not None:
            with self.lock:
                self.cache.execute("INSERT OR REPLACE INTO cache VALUES (?,?)", (key, json.dumps(value)))
                self.cache.commit()
        return value

    def call(self, method, params):
        failure = None
        for attempt in range(3):
            try:
                response = requests.post(self.url, json={
                    "jsonrpc": "2.0", "id": 1, "method": method, "params": params,
                }, timeout=(8, 35))
                response.raise_for_status()
                data = response.json()
                if "error" in data:
                    raise QueryError(f"RPC {method}: {data['error'].get('message', '未知错误')}")
                if "result" not in data:
                    raise QueryError("RPC返回数据不完整")
                return data["result"]
            except QueryError:
                raise
            except (requests.RequestException, ValueError) as exc:
                failure = type(exc).__name__
                time.sleep(0.5 * (attempt + 1))
        raise QueryError(f"链节点请求失败：{failure}，请稍后重试")

    def eth_call(self, contract, signature):
        return self.call("eth_call", [{"to": contract, "data": selector(signature)}, "latest"])

    def block(self, number):
        block = self.cached(f"block:{number}", lambda: self.call("eth_getBlockByNumber", [hex(number), False]))
        if not block:
            raise QueryError(f"未返回区块 {number}")
        return block

    def block_time(self, number):
        return int(self.block(number)["timestamp"], 16)

    def first_block_at(self, timestamp, latest):
        # Genesis often has timestamp zero, so do not interpolate from genesis.
        if self.block_time(latest) < timestamp:
            raise QueryError("目标时间尚未到达，无法缓存区块边界")
        def find():
            low, high = 1, latest
            # Warm queries reuse confirmed block bounds from previous binary searches.
            with self.lock:
                known = self.cache.execute("SELECT key,value FROM cache WHERE key LIKE ?",
                                           (f"{self.chain_id}:block:%",)).fetchall()
            for key, raw in known:
                number = int(key.rsplit(":", 1)[1])
                if not 1 <= number <= latest:
                    continue
                ts = int(json.loads(raw)["timestamp"], 16)
                if ts < timestamp:
                    low = max(low, number + 1)
                else:
                    high = min(high, number)
            while low < high:
                middle = (low + high) // 2
                if self.block_time(middle) < timestamp:
                    low = middle + 1
                else:
                    high = middle
            return low
        return self.cached(f"first_block_at:{timestamp}", find)

    def logs(self, contract, start, end, topics, report, label):
        if end < start:
            return []
        def fetch_range(a, b):
            query = {"address": contract, "fromBlock": hex(a), "toBlock": hex(b), "topics": topics}
            try:
                return self.cached("logs:" + json.dumps(query, sort_keys=True),
                                   lambda: self.call("eth_getLogs", [query]))
            except QueryError as exc:
                message = str(exc).lower()
                # Only split on explicit provider range/result-size errors.
                if b > a and any(word in message for word in ("range", "limit", "too many", "too large", "size", "response")):
                    mid = (a + b) // 2
                    return fetch_range(a, mid) + fetch_range(mid + 1, b)
                raise
        report(label)
        chunks = [(a, min(a + 99999, end)) for a in range(start, end + 1, 100000)]
        result = []
        with ThreadPoolExecutor(max_workers=3) as pool:
            for rows in pool.map(lambda bounds: fetch_range(*bounds), chunks):
                result.extend(rows)
        unique = {}
        for log in result:
            if not log.get("removed", False):
                unique[(log["transactionHash"], log["logIndex"])] = log
        return sorted(unique.values(), key=lambda x: (int(x["blockNumber"], 16), int(x["logIndex"], 16)))

    def receipts(self, hashes, report):
        hashes = sorted(set(hashes))
        report(f"核对 {len(hashes)} 笔交易回执…")
        def fetch(tx):
            receipt = self.cached(f"receipt:{tx}", lambda: self.call("eth_getTransactionReceipt", [tx]))
            if not receipt or int(receipt.get("status", "0x0"), 16) != 1:
                raise QueryError(f"交易回执缺失或失败：{tx}")
            return tx, receipt
        result = {}
        with ThreadPoolExecutor(max_workers=4) as pool:
            for tx, receipt in pool.map(fetch, hashes):
                result[tx] = receipt
                if len(result) % 50 == 0 or len(result) == len(hashes):
                    report(f"核对交易回执：{len(result)}/{len(hashes)}…")
        return result

    def receipt_time(self, receipt):
        timestamps = {int(log.get("blockTimestamp", "0x0"), 16)
                      for log in receipt.get("logs", [])}
        timestamps.discard(0)
        if len(timestamps) == 1:
            return timestamps.pop()
        return self.block_time(int(receipt["blockNumber"], 16))


def transfers(receipt):
    rows = []
    seen = set()
    for log in receipt.get("logs", []):
        if len(log.get("topics", [])) != 3 or log["topics"][0].lower() != TRANSFER:
            continue
        index = int(log["logIndex"], 16)
        if index in seen or log.get("removed", False):
            continue
        seen.add(index)
        rows.append({
            "token": log["address"].lower(),
            "from": "0x" + log["topics"][1][-40:].lower(),
            "to": "0x" + log["topics"][2][-40:].lower(),
            "raw": int(log["data"], 16),
            "index": index,
        })
    return rows


def receipt_collections(receipt, token, quote, collector):
    # A refund in the wallet's own buyback is not third-party tax income.
    if receipt.get("from", "").lower() == collector:
        return [], []
    rows = transfers(receipt)
    project_rows = [r for r in rows if r["token"] == token and r["raw"] > 0]
    peers = {r[key] for r in project_rows for key in ("from", "to")} - {ZERO, collector}
    accepted, unclear = [], []
    for row in rows:
        if row["token"] == quote and row["to"] == collector and row["from"] != collector and row["raw"] > 0:
            (accepted if row["from"] in peers else unclear).append(row)
    return accepted, unclear


def receipt_buyback(receipt, token, quote, collector):
    if receipt.get("from", "").lower() != collector:
        return 0, 0
    rows = transfers(receipt)
    incoming = [r for r in rows if r["token"] == token and r["to"] == collector
                and r["from"] not in (collector, ZERO)]
    if not incoming:
        return 0, 0
    peers = {r["from"] for r in incoming}
    outgoing = [r for r in rows if r["token"] == quote and r["from"] == collector
                and r["to"] != collector]
    if not any(r["to"] in peers for r in outgoing):
        return 0, 0
    refund = sum(r["raw"] for r in rows if r["token"] == quote
                 and r["to"] == collector and r["from"] in peers)
    spent = sum(r["raw"] for r in outgoing) - refund
    # Count net tokens kept, rather than an intermediate transfer that was returned.
    token_out = sum(r["raw"] for r in rows if r["token"] == token
                    and r["from"] == collector and r["to"] != collector)
    kept = sum(r["raw"] for r in incoming) - token_out
    return (spent, kept) if spent > 0 and kept > 0 else (0, 0)


def project_info(ca):
    for field in ("preToken", "tokenAddress"):
        try:
            response = requests.get("https://api.virtuals.io/api/virtuals", params={
                f"filters[{field}][$eqi]": ca, "pagination[pageSize]": 10,
            }, timeout=(8, 20))
            response.raise_for_status()
            rows = response.json().get("data", [])
        except (requests.RequestException, ValueError) as exc:
            raise QueryError(f"Virtuals项目查询失败：{type(exc).__name__}") from exc
        for raw in rows:
            attr = raw.get("attributes", raw)
            if ca in {str(attr.get("preToken", "")).lower(), str(attr.get("tokenAddress", "")).lower()}:
                return attr
    raise QueryError("Virtuals接口未找到此合约，请核对CA")


def analyse(ca=DEFAULT_CA, collector=DEFAULT_COLLECTOR, report=lambda message: None, rpc_override=None, notify_changes=False):
    getcontext().prec = 60  # Decimal contexts are thread-local (including the HTTP worker).
    ca, collector = address(ca), address(collector)
    report("查询项目、链和发射配置…")
    info = project_info(ca)
    chain = info.get("chain", "").upper()
    if chain not in CHAINS:
        raise QueryError(f"当前仅支持 Robinhood、Base、Arc 的 EVM 项目，收到：{chain}")
    if info.get("factory") != "BONDING_V5":
        raise QueryError("当前统计器支持 BONDING_V5 发射；旧版/其他发射合约需单独核对税收逻辑")
    tax_type = (info.get("launchInfo") or {}).get("antiSniperTaxType")
    if tax_type not in DURATIONS:
        raise QueryError("未知狙击税类型，无法确定统计时间窗")
    pair = address(info.get("preTokenPair"))
    chain_id, default_rpc, explorer = CHAINS[chain]
    rpc = Rpc(rpc_override or os.environ.get(f"{chain}_RPC_URL") or default_rpc, chain_id)
    try:
        if int(rpc.call("eth_chainId", []), 16) != chain_id:
            raise QueryError("RPC所属链与项目不一致，已停止统计")
        report("读取链上起税时间、交易对和计价币…")
        token_a = "0x" + rpc.eth_call(pair, "tokenA()")[-40:].lower()
        quote = "0x" + rpc.eth_call(pair, "tokenB()")[-40:].lower()
        if token_a != ca:
            raise QueryError("项目CA与链上交易对tokenA不一致，不能可靠归属税款")
        launch_ts = int(rpc.eth_call(pair, "startTime()"), 16)
        if not launch_ts:
            raise QueryError("项目尚未开始交易")
        decimals = int(rpc.eth_call(quote, "decimals()"), 16)
        project_decimals = int(rpc.eth_call(ca, "decimals()"), 16)
        quote_symbol = decode_text(rpc.eth_call(quote, "symbol()"))
        latest = int(rpc.call("eth_blockNumber", []), 16)
        snapshot_block = max(1, latest - 30)
        snapshot_ts = rpc.block_time(snapshot_block)
        if launch_ts > snapshot_ts:
            raise QueryError("项目刚上线，等待30个区块确认后重试")
        duration = DURATIONS[tax_type]
        end_ts = launch_ts + duration
        report("定位链上起税、结束区块…")
        start_block = rpc.first_block_at(launch_ts, snapshot_block)
        tax_end_block = (rpc.first_block_at(end_ts, snapshot_block) - 1
                         if end_ts <= snapshot_ts else snapshot_block)
        # Find only this project's Transfer transactions and intersect them with collector inflows.
        token_logs = rpc.logs(ca, start_block, snapshot_block, [TRANSFER], report, "扫描项目转账记录…")
        quote_logs = rpc.logs(quote, start_block, snapshot_block,
                              [TRANSFER, None, topic_address(collector)], report, "扫描收款地址入账…")
        project_hashes = {r["transactionHash"] for r in token_logs}
        incoming_hashes = {r["transactionHash"] for r in quote_logs} & project_hashes
        buyback_hashes = {r["transactionHash"] for r in token_logs
                          if "0x" + r["topics"][2][-40:].lower() == collector
                          and "0x" + r["topics"][1][-40:].lower() != ZERO}
        receipts = rpc.receipts(incoming_hashes | buyback_hashes, report)
        evidence = []
        tax_total = late_total = buyback_spent = bought_tokens = 0
        unclear_count = 0
        for index, (tx, receipt) in enumerate(sorted(receipts.items(), key=lambda item: (int(item[1]["blockNumber"], 16), int(item[1]["transactionIndex"], 16))), 1):
            block = int(receipt["blockNumber"], 16)
            ts = rpc.receipt_time(receipt)
            if not launch_ts <= ts <= snapshot_ts:
                raise QueryError("回执时间不在所查询的快照范围内，已停止统计")
            if index % 100 == 0:
                report(f"汇总收款、回购：{index}/{len(receipts)}…")
            accepted, unclear = receipt_collections(receipt, ca, quote, collector)
            unclear_count += len(unclear)
            for row in accepted:
                inside = duration > 0 and start_block <= block <= tax_end_block
                if inside:
                    tax_total += row["raw"]
                else:
                    late_total += row["raw"]
                evidence.append({"kind": "税期实收" if inside else "税期外入账（单列）", "time": bj_time(ts),
                                 "amount": str(Decimal(row["raw"]) / 10 ** decimals), "currency": quote_symbol,
                                 "tx": tx, "log_index": row["index"], "from": row["from"], "to": collector,
                                 "link": explorer + "/tx/" + tx})
            spent, token_in = receipt_buyback(receipt, ca, quote, collector)
            if spent:
                rows = transfers(receipt)
                project_peers = {r["from"] for r in rows if r["token"] == ca and r["to"] == collector}
                buyback_spent += spent
                bought_tokens += token_in
                evidence.append({"kind": "回购支出（含该笔手续费）", "time": bj_time(ts),
                                 "amount": str(Decimal(spent) / 10 ** decimals), "currency": quote_symbol,
                                 "tx": tx, "log_index": "", "from": collector, "to": ",".join(sorted(project_peers)),
                                 "tokens": str(Decimal(token_in) / 10 ** project_decimals), "link": explorer + "/tx/" + tx})
            for row in unclear:
                evidence.append({"kind": "归属待复核（未计入）", "time": bj_time(ts),
                                 "amount": str(Decimal(row["raw"]) / 10 ** decimals), "currency": quote_symbol,
                                 "tx": tx, "log_index": row["index"], "from": row["from"], "to": collector,
                                 "link": explorer + "/tx/" + tx})
        # Do not infer a treasury balance: the same collector serves many projects.
        report("汇总并保存逐笔明细…")
        tax_count = sum(r["kind"] == "税期实收" for r in evidence)
        buyback_count = sum(r["kind"].startswith("回购") for r in evidence)
        warnings = []
        if unclear_count:
            warnings.append(f"{unclear_count}笔收款无法可靠归属本项目，已排除")
        if late_total:
            warnings.append("存在税期外入账，可能包含延迟结算；单独列出，未并入税期实收")
        warnings.append("实收口径为指定地址收到的计价币；未兑换/未结算的项目代币税款不包含在内")
        warnings.append("多项目混合路由交易需人工复核；回购支出不是总税收，也不能当作项目剩余税款")
        result = {
            "project": {"name": info.get("name"), "symbol": info.get("symbol"), "id": info.get("id"),
                        "chain": chain, "ca": ca, "pair": pair, "quote": quote, "collector": collector},
            "window": {"start": bj_time(launch_ts), "end": bj_time(end_ts), "duration_minutes": duration / 60,
                       "side": SIDES[tax_type], "finished": snapshot_ts >= end_ts,
                       "snapshot": bj_time(snapshot_ts), "snapshot_block": snapshot_block,
                       "start_block": start_block, "tax_end_block": tax_end_block},
            "totals": {"tax_received": str(Decimal(tax_total) / 10 ** decimals),
                       "late_received": str(Decimal(late_total) / 10 ** decimals),
                       "buyback_spent": str(Decimal(buyback_spent) / 10 ** decimals),
                       "bought_tokens": str(Decimal(bought_tokens) / 10 ** project_decimals),
                       "currency": quote_symbol, "tax_transfers": tax_count, "buybacks": buyback_count},
            "warnings": warnings, "evidence": evidence,
        }
        report("计算回购续航，记录节奏变化…")
        RhythmStore(ROOT).observe(result, notify=notify_changes)
        save_report(result)
        return result
    finally:
        rpc.close()


def save_report(result):
    reports = ROOT / "reports"
    reports.mkdir(exist_ok=True)
    name = f"{result['project']['chain'].lower()}-{result['project']['ca']}"
    (reports / (name + ".json")).write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    (reports / (name + ".csv")).write_text(csv_text(result), encoding="utf-8-sig")


def csv_text(result):
    out = io.StringIO()
    writer = csv.DictWriter(out, fieldnames=["kind", "time", "amount", "currency", "tx", "log_index", "from", "to", "tokens", "link"])
    writer.writeheader()
    for row in result["evidence"]:
        writer.writerow(row)
    return out.getvalue()


def rhythm_csv_text(result):
    out = io.StringIO()
    fields = ["type", "time", "message", "tx", "detected_at", "delivery", "disclaimer"]
    writer = csv.DictWriter(out, fieldnames=fields)
    writer.writeheader()
    for row in result.get("rhythm_events", []):
        writer.writerow({key: DISCLAIMER if key == "disclaimer" else row.get(key, "") for key in fields})
    return out.getvalue()


JOBS = {}
JOBS_LOCK = threading.Lock()
QUERY_LOCK = threading.Lock()
MONITOR = None


class Monitor:
    interval = 60

    def __init__(self, root):
        self.store = RhythmStore(root)
        self.stop = threading.Event()

    def start(self):
        # Upgrade the previous Arvo report without sending retrospective notifications.
        saved = ROOT / "reports" / f"robinhood-{address(DEFAULT_CA)}.json"
        if saved.exists():
            try:
                result = json.loads(saved.read_text(encoding="utf-8"))
                existing = self.store.projects()
                if not any(p["key"] == project_key(result["project"]) for p in existing):
                    self.store.observe(result, notify=False)
                    self.store.enable(result["project"])
                    save_report(result)
            except (ValueError, KeyError, OSError):
                pass
        threading.Thread(target=self.loop, name="buyback-rhythm", daemon=True).start()

    def loop(self):
        while not self.stop.is_set():
            try:
                for project in self.store.projects(enabled_only=True):
                    if self.stop.is_set():
                        break
                    if time.time() - project["checked"] < self.interval:
                        continue
                    if not QUERY_LOCK.acquire(blocking=False):
                        break
                    try:
                        p = project["project"]
                        analyse(p["ca"], p["collector"], notify_changes=True)
                    except Exception as exc:
                        message = str(exc) if isinstance(exc, QueryError) else f"检测异常：{type(exc).__name__}"
                        self.store.failed(project["key"], message)
                    finally:
                        QUERY_LOCK.release()
                dispatch(self.store)
            except Exception as exc:
                print(f"回购监控异常：{type(exc).__name__}（暂不判断节奏，请查看页面）", flush=True)
            self.stop.wait(3)


def run_job(job_id, ca, collector):
    def progress(message):
        with JOBS_LOCK:
            JOBS[job_id]["progress"] = message
    try:
        with QUERY_LOCK:
            known = MONITOR and any(p["project"]["ca"] == ca and p["project"]["collector"] == collector
                                    for p in MONITOR.store.projects())
            result = analyse(ca, collector, progress, notify_changes=True)
            if MONITOR and not known:
                MONITOR.store.enable(result["project"])
        with JOBS_LOCK:
            JOBS[job_id].update(status="done", result=result, progress="查询完成，按页面开关运行节奏监控")
    except Exception as exc:
        message = str(exc) if isinstance(exc, QueryError) else f"查询异常：{type(exc).__name__}"
        with JOBS_LOCK:
            JOBS[job_id].update(status="error", error=message)


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def send(self, value, status=200, mime="application/json; charset=utf-8"):
        data = value if isinstance(value, bytes) else (value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)).encode()
        self.send_response(status)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        path = urlparse(self.path).path
        if path == "/":
            return self.send((ROOT / "index.html").read_bytes(), mime="text/html; charset=utf-8")
        if path == "/api/version":
            return self.send({"app": "virtuals-sniper-tax-stats"})
        if path == "/api/monitor":
            params = parse_qs(urlparse(self.path).query)
            ca, collector = params.get("ca", [DEFAULT_CA])[0].lower(), params.get("collector", [DEFAULT_COLLECTOR])[0].lower()
            store = MONITOR.store if MONITOR else RhythmStore(ROOT)
            project = next((p for p in store.projects() if p["project"]["ca"] == ca and p["project"]["collector"] == collector), None)
            configured = feishu_configured()
            if not project:
                return self.send({"enabled": False, "result": None, "interval": 60, "feishu_configured": configured})
            result = project["latest"]
            if result:
                result["rhythm_events"] = store.delivery_events(project["key"])
                job_id = "monitor-" + uuid.uuid5(uuid.NAMESPACE_URL, project["key"]).hex
                with JOBS_LOCK:
                    JOBS[job_id] = {"status": "done", "result": result}
            else:
                job_id = None
            return self.send({"enabled": bool(project["enabled"]), "interval": 60, "result": result,
                              "id": job_id, "checked": project["checked"], "error": project["error"],
                              "feishu_configured": configured})
        if path == "/api/saved":
            saved = ROOT / "reports" / f"robinhood-{address(DEFAULT_CA)}.json"
            if not saved.exists():
                return self.send({"result": None})
            try:
                result = json.loads(saved.read_text(encoding="utf-8"))
                if result["project"]["collector"] != address(DEFAULT_COLLECTOR):
                    return self.send({"result": None})
                job_id = "saved-arvo"
                with JOBS_LOCK:
                    JOBS[job_id] = {"status": "done", "result": result, "progress": "上次统计结果"}
                return self.send({"id": job_id, "result": result})
            except (ValueError, KeyError, OSError):
                return self.send({"result": None})
        if path.startswith("/api/jobs/"):
            job_id = path.split("/")[3]
            with JOBS_LOCK:
                job = JOBS.get(job_id)
                if not job:
                    return self.send({"error": "查询不存在"}, 404)
                data = dict(job)
            if path.endswith("/csv") and data.get("result"):
                return self.send(("\ufeff" + csv_text(data["result"])).encode(), mime="text/csv; charset=utf-8")
            if path.endswith("/rhythm.csv") and data.get("result"):
                return self.send(("\ufeff" + rhythm_csv_text(data["result"])).encode(), mime="text/csv; charset=utf-8")
            return self.send(data)
        return self.send({"error": "Not found"}, 404)

    def do_POST(self):
        if self.path not in ("/api/query", "/api/monitor"):
            return self.send({"error": "Not found"}, 404)
        # Accept same-origin local UI only, with bounded input.
        origin = self.headers.get("Origin")
        if origin and origin != f"http://127.0.0.1:{self.server.server_port}":
            return self.send({"error": "Origin rejected"}, 403)
        try:
            size = int(self.headers.get("Content-Length", "0"))
            if not 0 < size <= 4096:
                raise QueryError("请求大小不正确")
            data = json.loads(self.rfile.read(size))
            if not isinstance(data, dict):
                raise QueryError("请求必须是JSON对象")
            ca = address(data.get("ca", ""))
            collector = address(data.get("collector", DEFAULT_COLLECTOR))
            if self.path == "/api/monitor":
                if not isinstance(data.get("enabled"), bool):
                    raise QueryError("enabled必须是布尔值")
                store = MONITOR.store if MONITOR else RhythmStore(ROOT)
                project = next((p for p in store.projects() if p["project"]["ca"] == ca and p["project"]["collector"] == collector), None)
                if not project:
                    raise QueryError("请先查询此项目，再启停监控")
                store.enable(project["project"], data["enabled"])
                return self.send({"enabled": data["enabled"]})
            with JOBS_LOCK:
                if any(job["status"] == "running" for job in JOBS.values()):
                    return self.send({"error": "已有查询正在进行，请等待完成"}, 409)
                job_id = uuid.uuid4().hex
                JOBS[job_id] = {"status": "running", "progress": "准备查询…"}
            threading.Thread(target=run_job, args=(job_id, ca, collector), daemon=True).start()
            return self.send({"id": job_id}, 202)
        except (ValueError, QueryError) as exc:
            return self.send({"error": str(exc)}, 400)


def main():
    global MONITOR
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ca", help="命令行查询CA，省略时打开本机页面")
    parser.add_argument("--collector", default=DEFAULT_COLLECTOR)
    parser.add_argument("--rpc", help="命令行查询的自定义RPC")
    parser.add_argument("--port", type=int, default=8766)
    parser.add_argument("--no-browser", action="store_true")
    args = parser.parse_args()
    if args.ca:
        try:
            result = analyse(args.ca, args.collector, print, args.rpc)
            print(json.dumps({k: v for k, v in result.items() if k != "evidence"}, ensure_ascii=False, indent=2))
        except QueryError as exc:
            parser.exit(1, f"查询失败：{exc}\n")
        return
    url = f"http://127.0.0.1:{args.port}"
    try:
        server = ThreadingHTTPServer(("127.0.0.1", args.port), Handler)
    except OSError:
        try:
            existing = requests.get(url + "/api/version", timeout=2).json()
        except (requests.RequestException, ValueError):
            existing = {}
        if not isinstance(existing, dict) or existing.get("app") != "virtuals-sniper-tax-stats":
            parser.exit(1, f"端口 {args.port} 已占用，请用 --port 更换端口。\n")
        print(f"程序已经运行：{url}")
        if not args.no_browser:
            webbrowser.open(url)
        return
    print(f"狙击税统计：{url}\n此窗口保持打开，Ctrl+C退出。", flush=True)
    MONITOR = Monitor(ROOT)
    MONITOR.start()
    if not args.no_browser:
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        MONITOR.stop.set()
        server.server_close()


if __name__ == "__main__":
    main()
