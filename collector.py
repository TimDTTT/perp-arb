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
import threading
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
    """
    行情写盘。为了控制数据量：
      - 每 flush_ms 毫秒把每个 (交易所, 品种) 的最新盘口写一次（中间的变化只保留最后一个）
      - 价格没变时最多每秒写一次
      - 心跳：某个币的盘口超过 heartbeat_ms 没变化、但它的连接还活着时，把最后的盘口再写一行。
        这样回测能区分"价格没变"（有心跳）和"断线"（没有数据）。
    每小时切一个文件，旧文件在后台线程压缩成 .csv.gz，超过 keep_days 天的自动删除。
    """
    HEADER = "ts_local_ms,venue,symbol,bid,bid_sz_usd,ask,ask_sz_usd,ts_exch_ms\n"

    def __init__(self, outdir, flush_ms=100, keep_days=30, alive=None, heartbeat_ms=5000):
        self.outdir = outdir
        os.makedirs(outdir, exist_ok=True)
        self.flush_s = flush_ms / 1000
        self.keep_days = keep_days
        self.cur_hour = None
        self.f = None
        self.alive = alive      # alive(venue, symbol) -> 这个币的连接是否正常；None = 不写心跳
        self.heartbeat_ms = heartbeat_ms
        self.last_hb_scan = 0
        self.pending = {}       # (venue, symbol) -> (t, bid, ask, 行内容（不含时间戳）)
        self.last = {}          # (venue, symbol) -> (bid, ask, t_written, 行内容)
        self.rows_written = 0
        self.funding_path = os.path.join(outdir, "funding.csv")
        self._last_funding = {}
        if not os.path.exists(self.funding_path):
            with open(self.funding_path, "w") as f:
                f.write("ts_local_ms,venue,symbol,funding_rate,interval_h,next_funding_ms\n")
        for name in os.listdir(outdir):           # 上次异常退出留下的未压缩文件
            p = os.path.join(outdir, name)
            if name.startswith("bbo_") and name.endswith(".csv") and \
                    name != f"bbo_{time.strftime('%Y%m%d_%H', time.gmtime())}.csv":
                self._compress_async(p)

    @staticmethod
    def _compress(path):
        try:
            with open(path, "rb") as src, gzip.open(path + ".gz.tmp", "wb", compresslevel=6) as dst:
                shutil.copyfileobj(src, dst, 1 << 20)
            os.replace(path + ".gz.tmp", path + ".gz")
            os.remove(path)
        except Exception as e:
            log.warning("压缩 %s 失败: %r", path, e)

    def _compress_async(self, path):
        threading.Thread(target=self._compress, args=(path,), daemon=True).start()

    @staticmethod
    def _hour():
        return time.strftime("%Y%m%d_%H", time.gmtime())

    def _rotate(self):
        hour = self._hour()
        if hour == self.cur_hour:
            return
        old = self.f.name if self.f else None
        if self.f:
            self.f.close()
        path = os.path.join(self.outdir, f"bbo_{hour}.csv")
        new = not os.path.exists(path)
        self.f = open(path, "a", buffering=1 << 16)
        if new:
            self.f.write(self.HEADER)
        self.cur_hour = hour
        if old and old != path:
            self._compress_async(old)
            self._cleanup()

    def _cleanup(self):
        cutoff = time.strftime("%Y%m%d_%H", time.gmtime(time.time() - self.keep_days * 86400))
        for name in os.listdir(self.outdir):
            if name.startswith("bbo_") and name[4:15] < cutoff:
                try:
                    os.remove(os.path.join(self.outdir, name))
                except OSError:
                    pass

    def bbo(self, venue, symbol, bid, bid_sz_usd, ask, ask_sz_usd, ts_exch):
        t = now_ms()
        self.pending[(venue, symbol)] = (
            t, bid, ask, f"{venue},{symbol},{bid},{bid_sz_usd:.0f},{ask},{ask_sz_usd:.0f},{ts_exch}\n")

    def drain(self):
        rows = sorted(self.pending.items(), key=lambda kv: kv[1][0])
        self.pending = {}
        out = []
        for key, (t, bid, ask, tail) in rows:
            l = self.last.get(key)
            if l and l[0] == bid and l[1] == ask and t - l[2] < 1000:
                continue
            self.last[key] = (bid, ask, t, tail)
            out.append(f"{t},{tail}")
        t = now_ms()
        if self.alive and t - self.last_hb_scan >= 1000:          # 心跳
            self.last_hb_scan = t
            for key, (bid, ask, tw, tail) in list(self.last.items()):
                if t - tw >= self.heartbeat_ms and self.alive(*key):
                    self.last[key] = (bid, ask, t, tail)
                    out.append(f"{t},{tail}")
        if out:
            self._rotate()
            self.f.write("".join(out))
            self.rows_written += len(out)

    async def run(self):
        while True:
            await asyncio.sleep(self.flush_s)
            try:
                self.drain()
            except Exception as e:
                log.warning("写盘失败: %r", e)

    def funding(self, venue, symbol, rate, interval_h, next_ms):
        key, val = (venue, symbol), (str(rate), str(next_ms))
        if self._last_funding.get(key) == val:       # 费率和结算时间都没变就不重复写，避免文件无限变大
            return
        self._last_funding[key] = val
        with open(self.funding_path, "a") as f:
            f.write(f"{now_ms()},{venue},{symbol},{rate},{interval_h},{next_ms}\n")

    def flush(self):
        self.drain()
        if self.f:
            self.f.flush()


def load_config(path):
    """
    读运行配置。config.json 不在 git 里（网页改参数会写它，放进 git 每次更新都会冲突）；
    第一次运行时从仓库自带的 config.default.json 复制一份。
    """
    if not os.path.exists(path):
        default = os.path.join(os.path.dirname(os.path.abspath(__file__)), "config.default.json")
        if not os.path.exists(default):
            return {}
        shutil.copyfile(default, path)
        log.info("没有找到 %s，已从 config.default.json 复制一份", path)
    with open(path, encoding="utf-8") as f:
        return json.load(f)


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
        self.connected = {}                 # 连接名 -> bool
        self.last_error = {}
        self.last_msg = {}                  # 连接名 -> 最近收到任何消息（含 pong）的时间


async def ws_loop(name, url, sub_msgs, handler, stats, ping_every=20, silence_s=60, no_data_s=180):
    """
    一条行情连接。除了断线重连，还有两个看门狗：
      - silence_s 秒没有收到任何消息（连 pong 都没有）→ 连接已经死了，重连
      - no_data_s 秒没有任何行情数据 → 订阅可能掉了，重连
    """
    backoff = 1
    while True:
        try:
            async with websockets.connect(url, ping_interval=None, max_size=2 ** 22) as ws:
                for m in sub_msgs:
                    await ws.send(json.dumps(m))
                log.info("%s 已连接并订阅", name)
                stats.connected[name] = True
                backoff = 1
                last_ping = last_any = last_data = time.time()
                stats.last_msg[name] = last_any
                while True:
                    try:
                        msg = await asyncio.wait_for(ws.recv(), timeout=min(ping_every, 5))
                    except asyncio.TimeoutError:
                        msg = None
                    now = time.time()
                    if now - last_ping >= ping_every:
                        await ws.send("ping")
                        last_ping = now
                    if msg is not None:
                        last_any = stats.last_msg[name] = now
                        k = handler(msg)
                        if k:
                            last_data = now
                        stats.n[name] += k
                        stats.total[name] += k
                    if now - last_any > silence_s:
                        raise ConnectionError(f"{silence_s} 秒没有收到任何消息")
                    if now - last_data > no_data_s:
                        raise ConnectionError(f"{no_data_s} 秒没有行情数据")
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
    loop = asyncio.get_running_loop()

    async def get(url):
        return await loop.run_in_executor(None, http_json, url)

    warned = set()

    while True:
        for s in symbols:
            try:
                d = (await get(f"{OKX_REST}/api/v5/public/funding-rate?instId={okx_inst(s)}"))["data"][0]
                ft, nft = int(d.get("fundingTime") or 0), int(d.get("nextFundingTime") or 0)
                interval = round((nft - ft) / 3.6e6, 2) if ft and nft else ""
                for k in sinks:
                    k.funding("okx", s, d["fundingRate"], interval, ft)
            except Exception as e:
                if ("okx", s) not in warned:
                    warned.add(("okx", s))
                    log.warning("OKX 资金费查询失败 %s: %r（之后不再重复提示）", s, e)
            try:
                d = (await get(f"{BG_REST}/api/v2/mix/market/current-fund-rate"
                               f"?symbol={bg_inst(s)}&productType=USDT-FUTURES"))["data"][0]
                for k in sinks:
                    k.funding("bitget", s, d["fundingRate"], d.get("fundingRateInterval", ""),
                              d.get("nextUpdate", ""))
            except Exception as e:
                if ("bitget", s) not in warned:
                    warned.add(("bitget", s))
                    log.warning("Bitget 资金费查询失败 %s: %r（之后不再重复提示）", s, e)
            await asyncio.sleep(0.2)
        await asyncio.sleep(every_s)


async def report_loop(stats, rec, every_s=60):
    while True:
        await asyncio.sleep(every_s)
        rec.flush()
        log.info("过去 %ds 消息数: %s", every_s, dict(stats.n))
        stats.n.clear()


def discover_symbols(min_volume_usd=3e6, max_symbols=60, exclude=(), include=(), max_price_diff=0.02):
    """
    自动选币：两个交易所都有 USDT 永续，且两边 24h 成交额都 ≥ min_volume_usd。
    按较小一边的成交额从高到低排，取前 max_symbols 个；include 里的币只要两边都有就一定加入。
    两边最新价相差超过 max_price_diff（默认 2%）的排除：大概率不是同一个币，或合约单位不同。
    返回 (品种列表, {品种: 较小一边的 24h 成交额 USD})
    """
    ov, op = {}, {}
    for x in http_json(f"{OKX_REST}/api/v5/market/tickers?instType=SWAP")["data"]:
        if x["instId"].endswith("-USDT-SWAP"):
            try:
                s = x["instId"].split("-")[0]
                ov[s] = float(x["volCcy24h"]) * float(x["last"])
                op[s] = float(x["last"])
            except (KeyError, TypeError, ValueError):
                pass
    bv, bp = {}, {}
    for x in http_json(f"{BG_REST}/api/v2/mix/market/tickers?productType=USDT-FUTURES")["data"]:
        if x.get("symbol", "").endswith("USDT"):
            try:
                s = x["symbol"][:-4]
                bv[s] = float(x.get("usdtVolume") or x.get("quoteVolume") or 0)
                bp[s] = float(x.get("lastPr") or x.get("last") or 0)
            except (TypeError, ValueError):
                pass
    vol = {}
    for s in ov.keys() & bv.keys():
        if op.get(s, 0) > 0 and bp.get(s, 0) > 0 and abs(op[s] / bp[s] - 1) > max_price_diff:
            log.warning("%s 两边价格对不上（OKX %s / Bitget %s），可能不是同一个币，排除", s, op[s], bp[s])
            continue
        vol[s] = min(ov[s], bv[s])
    excl = {e.upper() for e in exclude}
    ranked = sorted((s for s, v in vol.items() if v >= min_volume_usd and s not in excl),
                    key=lambda s: -vol[s])[:max_symbols]
    for s in include:
        s = s.upper()
        if s in vol and s not in ranked:
            ranked.append(s)
    return ranked, vol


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
    """
    返回 (协程列表, conn_of)。sinks：有 bbo(...) 和 funding(...) 方法的对象。
    conn_of[(交易所, 品种)] = 这个品种所在的连接名，配合 make_alive 判断它的行情是否可信。
    """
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

    # 每条连接的品种数有上限（Bitget 建议单连接少于 50 个频道），币多时分成多条连接
    tasks, conn_of = [], {}
    for k, group in enumerate(chunks(symbols, 100), 1):
        subs = [{"op": "subscribe", "args": [{"channel": okx_channel, "instId": okx_inst(s)} for s in c]}
                for c in chunks(group, 20)]
        tasks.append(ws_loop(f"okx#{k}", OKX_WS, subs, on_okx, stats))
        conn_of.update({("okx", s): f"okx#{k}" for s in group})
    for k, group in enumerate(chunks(symbols, 40), 1):
        subs = [{"op": "subscribe", "args": [{"instType": "USDT-FUTURES", "channel": "books1",
                                              "instId": bg_inst(s)} for s in c]}
                for c in chunks(group, 20)]
        tasks.append(ws_loop(f"bitget#{k}", BG_WS, subs, on_bg, stats, ping_every=25))
        conn_of.update({("bitget", s): f"bitget#{k}" for s in group})
    tasks.append(funding_loop(symbols, sinks))
    return tasks, conn_of


def make_alive(stats, conn_of, max_silence_s=45):
    """返回 alive(交易所, 品种)：这个品种所在的连接已连上，且最近 max_silence_s 秒内收到过消息。"""
    def alive(venue, sym):
        name = conn_of.get((venue, sym))
        if name is None:
            return True
        return bool(stats.connected.get(name)) and time.time() - stats.last_msg.get(name, 0) < max_silence_s
    return alive


def pick_symbols(cfg):
    """按 config 选品种：universe.mode = auto（自动）或 list（用 symbols 列表）。返回 (品种, 成交额字典)。"""
    u = cfg.get("universe", {})
    if u.get("mode", "list") == "auto":
        try:
            syms, vol = discover_symbols(u.get("min_volume_usd", 3e6), u.get("max_symbols", 60),
                                         u.get("exclude", []), u.get("include", []))
            if syms:
                log.info("自动选出 %d 个品种", len(syms))
                return syms, vol
            log.warning("自动选币结果为空，改用 symbols 列表")
        except Exception as e:
            log.warning("自动选币失败（%r），改用 symbols 列表", e)
    return [s.upper() for s in cfg.get("symbols", [])], {}


async def main(args):
    cfg = load_config(args.config)
    symbols = [s.upper() for s in args.symbols] if args.symbols else pick_symbols(cfg)[0]
    if not symbols:
        raise SystemExit("没有品种：在 config.json 里写 symbols，或者用 --symbols")
    symbols, ct_val, _ = resolve_symbols(symbols)
    log.info("采集 %d 个品种: %s", len(symbols), " ".join(symbols))
    rec = Recorder(args.out, keep_days=cfg.get("keep_days", 30))
    stats = Stats()
    tasks, conn_of = feed_tasks(symbols, ct_val, [rec], stats, cfg.get("okx_channel", "bbo-tbt"))
    rec.alive = make_alive(stats, conn_of)
    await asyncio.gather(*tasks, rec.run(), report_loop(stats, rec))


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
