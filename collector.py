"""
OKX + Bitget USDT 永续 盘口采集器（只用公开行情，不需要 API Key）

记录每个品种两边的最优买卖价 (BBO) 和资金费率，供 analyze.py 回测。
输出：
  data/bbo_YYYYMMDD_HH.csv   ts_local_ms,venue,symbol,bid,bid_sz_usd,ask,ask_sz_usd,ts_exch_ms
  data/funding.csv           ts_local_ms,venue,symbol,funding_rate,interval_h,next_funding_ms
每小时自动切文件，旧文件压缩成 .csv.gz。

用法：
  python collector.py                      # 用 config.json 里的品种
  python collector.py --symbols BTC ETH SOL
"""
import argparse
import asyncio
import gzip
import json
import logging
import os
import shutil
import time
import urllib.request
from collections import defaultdict

import websockets

OKX_WS = "wss://ws.okx.com:8443/ws/v5/public"
BG_WS = "wss://ws.bitget.com/v2/ws/public"
OKX_REST = "https://www.okx.com"
BG_REST = "https://api.bitget.com"

log = logging.getLogger("collector")


def http_json(url, timeout=10):
    req = urllib.request.Request(url, headers={"User-Agent": "perp-arb-collector"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode())


def now_ms():
    return int(time.time() * 1000)


# ---------------------------------------------------------------- 写文件
class Recorder:
    def __init__(self, outdir):
        self.outdir = outdir
        os.makedirs(outdir, exist_ok=True)
        self.cur_hour = None
        self.f = None
        self.funding_path = os.path.join(outdir, "funding.csv")
        if not os.path.exists(self.funding_path):
            with open(self.funding_path, "w") as f:
                f.write("ts_local_ms,venue,symbol,funding_rate,interval_h,next_funding_ms\n")

    def _rotate(self):
        hour = time.strftime("%Y%m%d_%H", time.gmtime())
        if hour == self.cur_hour:
            return
        old = self.f.name if self.f else None
        if self.f:
            self.f.close()
        path = os.path.join(self.outdir, f"bbo_{hour}.csv")
        new = not os.path.exists(path)
        self.f = open(path, "a", buffering=1 << 16)
        if new:
            self.f.write("ts_local_ms,venue,symbol,bid,bid_sz_usd,ask,ask_sz_usd,ts_exch_ms\n")
        self.cur_hour = hour
        if old:
            with open(old, "rb") as src, gzip.open(old + ".gz", "wb") as dst:
                shutil.copyfileobj(src, dst)
            os.remove(old)

    def bbo(self, venue, symbol, bid, bid_sz_usd, ask, ask_sz_usd, ts_exch):
        self._rotate()
        self.f.write(f"{now_ms()},{venue},{symbol},{bid},{bid_sz_usd:.0f},{ask},{ask_sz_usd:.0f},{ts_exch}\n")

    def funding(self, venue, symbol, rate, interval_h, next_ms):
        with open(self.funding_path, "a") as f:
            f.write(f"{now_ms()},{venue},{symbol},{rate},{interval_h},{next_ms}\n")

    def flush(self):
        if self.f:
            self.f.flush()


# ---------------------------------------------------------------- 消息解析（纯函数，方便测试）
def okx_inst(sym):
    return f"{sym}-USDT-SWAP"


def bg_inst(sym):
    return f"{sym}USDT"


def parse_okx(msg, ct_val):
    """返回 [(symbol, bid, bid_sz_usd, ask, ask_sz_usd, ts_exch)]。OKX 的数量单位是张，要乘 ctVal。"""
    if msg == "pong":
        return []
    d = json.loads(msg)
    if "data" not in d:
        if d.get("event") == "error":
            log.error("OKX error: %s", d)
        return []
    inst = d["arg"]["instId"]
    sym = inst.split("-")[0]
    cv = ct_val.get(sym, 1.0)
    out = []
    for x in d["data"]:
        if not x.get("bids") or not x.get("asks"):
            continue
        bid, bsz = float(x["bids"][0][0]), float(x["bids"][0][1])
        ask, asz = float(x["asks"][0][0]), float(x["asks"][0][1])
        out.append((sym, bid, bid * bsz * cv, ask, ask * asz * cv, int(x["ts"])))
    return out


def parse_bitget(msg):
    """Bitget books1：数量单位是币。"""
    if msg == "pong":
        return []
    d = json.loads(msg)
    if "data" not in d:
        if d.get("event") == "error":
            log.error("Bitget error: %s", d)
        return []
    inst = d["arg"]["instId"]
    sym = inst[:-4] if inst.endswith("USDT") else inst
    out = []
    for x in d["data"]:
        if not x.get("bids") or not x.get("asks"):
            continue
        bid, bsz = float(x["bids"][0][0]), float(x["bids"][0][1])
        ask, asz = float(x["asks"][0][0]), float(x["asks"][0][1])
        out.append((sym, bid, bid * bsz, ask, ask * asz, int(x["ts"])))
    return out


# ---------------------------------------------------------------- 品种信息
def okx_contract_values(symbols):
    """OKX 每张合约代表多少币；拿不到就报错退出，否则数量会算错。"""
    d = http_json(f"{OKX_REST}/api/v5/public/instruments?instType=SWAP")
    cv = {}
    for x in d["data"]:
        if x["instId"].endswith("-USDT-SWAP"):
            cv[x["instId"].split("-")[0]] = float(x["ctVal"])
    missing = [s for s in symbols if s not in cv]
    return cv, missing


def bitget_symbols():
    d = http_json(f"{BG_REST}/api/v2/mix/market/contracts?productType=USDT-FUTURES")
    return {x["symbol"][:-4] for x in d["data"] if x["symbol"].endswith("USDT")}


# ---------------------------------------------------------------- WebSocket 循环
class Stats:
    def __init__(self):
        self.n = defaultdict(int)           # 本周期消息数
        self.total = defaultdict(int)       # 累计消息数
        self.connected = {}                 # venue -> bool
        self.last_error = {}


async def ws_loop(name, url, sub_msgs, handler, stats, ping_every=20):
    backoff = 1
    while True:
        try:
            async with websockets.connect(url, ping_interval=None, max_size=2 ** 22) as ws:
                for m in sub_msgs:
                    await ws.send(json.dumps(m))
                log.info("%s 已连接并订阅", name)
                stats.connected[name] = True
                backoff = 1
                last_ping = time.time()
                while True:
                    try:
                        msg = await asyncio.wait_for(ws.recv(), timeout=ping_every)
                    except asyncio.TimeoutError:
                        msg = None
                    if time.time() - last_ping >= ping_every:
                        await ws.send("ping")
                        last_ping = time.time()
                    if msg is None:
                        continue
                    k = handler(msg)
                    stats.n[name] += k
                    stats.total[name] += k
        except asyncio.CancelledError:
            raise
        except Exception as e:
            stats.connected[name] = False
            stats.last_error[name] = f"{time.strftime('%H:%M:%S')} {e!r}"
            log.warning("%s 断线: %r，%ds 后重连", name, e, backoff)
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, 60)


def chunks(lst, n):
    for i in range(0, len(lst), n):
        yield lst[i:i + n]


async def funding_loop(symbols, sinks, every_s=300):
    while True:
        for s in symbols:
            try:
                d = http_json(f"{OKX_REST}/api/v5/public/funding-rate?instId={okx_inst(s)}")["data"][0]
                ft, nft = int(d.get("fundingTime") or 0), int(d.get("nextFundingTime") or 0)
                interval = round((nft - ft) / 3.6e6, 2) if ft and nft else ""
                for k in sinks:
                    k.funding("okx", s, d["fundingRate"], interval, ft)
            except Exception as e:
                log.debug("OKX funding %s: %r", s, e)
            try:
                d = http_json(f"{BG_REST}/api/v2/mix/market/current-fund-rate"
                              f"?symbol={bg_inst(s)}&productType=USDT-FUTURES")["data"][0]
                for k in sinks:
                    k.funding("bitget", s, d["fundingRate"], d.get("fundingRateInterval", ""),
                              d.get("nextUpdate", ""))
            except Exception as e:
                log.debug("Bitget funding %s: %r", s, e)
            await asyncio.sleep(0.2)
        await asyncio.sleep(every_s)


async def report_loop(stats, rec, every_s=60):
    while True:
        await asyncio.sleep(every_s)
        rec.flush()
        log.info("过去 %ds 消息数: %s", every_s, dict(stats.n))
        stats.n.clear()


def resolve_symbols(symbols):
    """查两边的合约列表，去掉任一边没有的品种。返回 (可用品种, OKX ctVal, 被跳过的品种)。"""
    ct_val, okx_missing = okx_contract_values(symbols)
    bg_have = bitget_symbols()
    skipped = []
    for s in symbols:
        if s in okx_missing:
            log.warning("OKX 没有 %s-USDT-SWAP，跳过", s)
            skipped.append(s)
        elif s not in bg_have:
            log.warning("Bitget 没有 %sUSDT，跳过", s)
            skipped.append(s)
    return [s for s in symbols if s not in skipped], ct_val, skipped


def feed_tasks(symbols, ct_val, sinks, stats, okx_channel="bbo-tbt"):
    """返回行情相关的协程列表。sinks：有 bbo(...) 和 funding(...) 方法的对象。"""
    def on_okx(msg):
        rows = parse_okx(msg, ct_val)
        for r in rows:
            for k in sinks:
                k.bbo("okx", *r)
        return len(rows)

    def on_bg(msg):
        rows = parse_bitget(msg)
        for r in rows:
            for k in sinks:
                k.bbo("bitget", *r)
        return len(rows)

    okx_subs = [{"op": "subscribe", "args": [{"channel": okx_channel, "instId": okx_inst(s)} for s in c]}
                for c in chunks(symbols, 20)]
    bg_subs = [{"op": "subscribe", "args": [{"instType": "USDT-FUTURES", "channel": "books1",
                                             "instId": bg_inst(s)} for s in c]}
               for c in chunks(symbols, 20)]
    return [
        ws_loop("okx", OKX_WS, okx_subs, on_okx, stats),
        ws_loop("bitget", BG_WS, bg_subs, on_bg, stats, ping_every=25),
        funding_loop(symbols, sinks),
    ]


async def main(args):
    cfg = json.load(open(args.config)) if os.path.exists(args.config) else {}
    symbols = [s.upper() for s in (args.symbols or cfg.get("symbols", []))]
    if not symbols:
        raise SystemExit("没有品种：在 config.json 里写 symbols，或者用 --symbols")
    symbols, ct_val, _ = resolve_symbols(symbols)
    log.info("采集 %d 个品种: %s", len(symbols), " ".join(symbols))
    rec = Recorder(args.out)
    stats = Stats()
    await asyncio.gather(*feed_tasks(symbols, ct_val, [rec], stats, cfg.get("okx_channel", "bbo-tbt")),
                         report_loop(stats, rec))


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--config", default="config.json")
    p.add_argument("--symbols", nargs="*")
    p.add_argument("--out", default="data")
    p.add_argument("-v", action="store_true")
    a = p.parse_args()
    logging.basicConfig(level=logging.DEBUG if a.v else logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s")
    try:
        asyncio.run(main(a))
    except KeyboardInterrupt:
        pass
