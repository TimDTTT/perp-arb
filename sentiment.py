"""
BTC 账户情绪反转 —— 实时模拟盘（只模拟，不下单）。

被检验的规则（来自用户转发的那个回测）：
  每小时看一次 BTC 的多空账户比（做多账户数 ÷ 做空账户数），和它最近 24 个小时的均线比：
    比均线高（做多的人变多）→ 做空；比均线低 → 做多。1 倍仓位，一直在场内。
这里不看历史回测，只从现在开始往后记：每当交易所公布新一小时的多空比，就按当时 Bitget 的成交价
模拟调仓，扣吃单手续费，按 Bitget 实际结算的资金费记账。同时跑两份：用币安的多空比、用 Bitget 的多空比。
另外附一个"回放"：用交易所接口还能拿到的最近约 20 天多空比和 1 小时 K 线，按同样规则算一遍
（这部分是历史数据，只供参考，不算检验）。
"""
import bisect
import math
import random
import statistics
import time

import collector

H = 3_600_000
SOURCES = {"binance": "币安多空比", "bitget": "Bitget 多空比"}


# ---------------------------------------------------------------- 拉数据
def _parse_ratio_items(items):
    out = []
    for it in items or []:
        if not isinstance(it, dict):
            continue
        ts = it.get("ts") or it.get("timestamp") or it.get("time")
        r = None
        for k in ("longShortAccountRatio", "longShortRatio", "longShortAccount"):
            if it.get(k) not in (None, ""):
                r = float(it[k]); break
        if r is None:
            lo = it.get("longAccountRatio") or it.get("longAccount") or it.get("longRatio")
            sh = it.get("shortAccountRatio") or it.get("shortAccount") or it.get("shortRatio")
            if lo not in (None, "") and sh not in (None, "") and float(sh) > 0:
                r = float(lo) / float(sh)
        if ts is not None and r is not None and math.isfinite(r) and r > 0:
            out.append((int(ts), r))
    return sorted(set(out))


def fetch_ratios(source):
    """[(时间ms, 多空账户比)]，从早到晚，最近约 20 天的 1 小时数据。"""
    if source == "binance":
        d = collector.http_json("https://fapi.binance.com/futures/data/globalLongShortAccountRatio"
                                "?symbol=BTCUSDT&period=1h&limit=500")
        return _parse_ratio_items(d)
    base = f"{collector.BG_REST}/api/v2/mix/market"
    last = None
    for path in ("account-long-short?symbol=BTCUSDT&period=1h",
                 "account-long-short?symbol=BTCUSDT&productType=USDT-FUTURES&period=1h"):
        try:
            d = collector.http_json(f"{base}/{path}")
            r = _parse_ratio_items(d.get("data") if isinstance(d, dict) else d)
            if r:
                return r
        except Exception as ex:
            last = ex
    raise RuntimeError(f"Bitget 多空比接口没有数据：{last}")


def fetch_price():
    d = collector.http_json(f"{collector.BG_REST}/api/v2/mix/market/ticker?symbol=BTCUSDT&productType=USDT-FUTURES")["data"]
    d = d[0] if isinstance(d, list) else d
    return float(d["lastPr"])


def fetch_funding():
    d = collector.http_json(f"{collector.BG_REST}/api/v2/mix/market/history-fund-rate"
                            "?symbol=BTCUSDT&productType=USDT-FUTURES&pageSize=50")["data"]
    return sorted((int(x["fundingTime"]), float(x["fundingRate"])) for x in d)


def fetch_candles_1h():
    d = collector.http_json(f"{collector.BG_REST}/api/v2/mix/market/candles?symbol=BTCUSDT"
                            "&productType=USDT-FUTURES&granularity=1H&limit=1000")["data"]
    return sorted((int(c[0]), float(c[1]), float(c[4])) for c in d)


# ---------------------------------------------------------------- 规则
def signal(ratios, n=24):
    """最新多空比和它最近 n 个（含最新）的均线比：高于均线 → −1（做空），低于 → +1（做多），相等或数据不够 → None。"""
    if len(ratios) < n:
        return None
    last = ratios[-1][1]
    ma = sum(r for _, r in ratios[-n:]) / n
    return -1 if last > ma else 1 if last < ma else None


# ---------------------------------------------------------------- 模拟账户
def new_account(start_cash=10_000.0):
    return dict(cash=start_cash, start_cash=start_cash, pos=0, qty=0.0, entry=None, fees=0.0, funding=0.0,
                trades=[], curve=[], pos_hist=[], last_ratio_ts=None, start_t=None, start_price=None,
                last_funding_t=None, last_ratio=None, last_ma=None)


def equity(a, price):
    return a["cash"] + (a["pos"] * a["qty"] * (price - a["entry"]) if a["pos"] else 0.0)


def step(a, now, price, ratios, fee_bps=6.0, n=24):
    """有新一小时的多空比就按规则调仓。返回 True 表示调仓了。fee_bps 是每边吃单费率。"""
    if not ratios or price <= 0:
        return False
    if a["start_t"] is None:
        a["start_t"], a["start_price"] = now, price
        a["last_funding_t"] = now
    ts = ratios[-1][0]
    if a["last_ratio_ts"] is not None and ts <= a["last_ratio_ts"]:
        return False
    a["last_ratio_ts"] = ts
    a["last_ratio"] = ratios[-1][1]
    a["last_ma"] = sum(r for _, r in ratios[-n:]) / n if len(ratios) >= n else None
    sig = signal(ratios, n)
    if sig is None or sig == a["pos"]:
        return False
    eq = equity(a, price)
    if a["pos"]:                                       # 平掉旧仓
        pnl = a["pos"] * a["qty"] * (price - a["entry"])
        fee = a["qty"] * price * fee_bps / 1e4
        a["cash"] += pnl - fee; a["fees"] += fee
        a["trades"][-1].update(exit_t=now, exit=price, pnl=round(pnl - fee - a["trades"][-1]["open_fee"], 2))
        eq = a["cash"]
    qty = eq / price                                   # 1 倍：用全部权益开新仓
    fee = qty * price * fee_bps / 1e4
    a["cash"] -= fee; a["fees"] += fee
    a.update(pos=sig, qty=qty, entry=price)
    a["pos_hist"].append([now, sig, qty])
    a["trades"].append(dict(t=now, side="多" if sig > 0 else "空", price=price, ratio=round(ratios[-1][1], 4),
                            ma=round(a["last_ma"], 4), open_fee=round(fee, 2), ratio_ts=ts))
    a["trades"] = a["trades"][-2000:]
    return True


def apply_funding(a, settlements, price):
    """settlements: [(结算时间, 费率)]。正费率时做多的付钱。只记 last_funding_t 之后的。"""
    done = False
    for t, rate in settlements:
        if a["last_funding_t"] is None or t <= a["last_funding_t"]:
            continue
        ph = a["pos_hist"]
        k = bisect.bisect_right([p[0] for p in ph], t) - 1
        if k >= 0 and ph[k][1]:
            amt = -ph[k][1] * ph[k][2] * price * rate
            a["cash"] += amt; a["funding"] += amt
        a["last_funding_t"] = t
        done = True
    return done


def mark(a, now, price, every_ms=H):
    if not a["curve"] or now - a["curve"][-1][0] >= every_ms:
        a["curve"].append([now, round(equity(a, price), 2), price])
        a["curve"] = a["curve"][-24 * 400:]


def summary(a, price, now):
    if a["start_t"] is None:
        return dict(running=False)
    eq = equity(a, price)
    days = (now - a["start_t"]) / 86_400_000
    ret = eq / a["start_cash"] - 1
    peak, dd = a["start_cash"], 0.0
    for _, e, _ in a["curve"] + [[now, eq, price]]:
        peak = max(peak, e); dd = min(dd, e / peak - 1)
    closed = [t for t in a["trades"] if "pnl" in t]
    apr = ((1 + ret) ** (365 / days) - 1) if days >= 30 and ret > -1 else None
    return dict(running=True, days=round(days, 2), equity=round(eq, 2), ret_pct=round(ret * 100, 2),
                apr_pct=round(apr * 100, 1) if apr is not None else None,
                btc_pct=round((price / a["start_price"] - 1) * 100, 2), maxdd_pct=round(dd * 100, 2),
                trades=len(a["trades"]), win=round(sum(1 for t in closed if t["pnl"] > 0) / len(closed), 3) if closed else None,
                fees=round(a["fees"], 2), funding=round(a["funding"], 2), pos=a["pos"],
                entry=a["entry"], qty=a["qty"], last_ratio=a["last_ratio"], last_ma=a["last_ma"],
                last_ratio_ts=a["last_ratio_ts"], start_t=a["start_t"], start_price=a["start_price"])


# ---------------------------------------------------------------- 回放（最近约 20 天，历史数据）
def replay(ratios, candles, fee_bps=6.0, n=24, delay_ms=5 * 60_000):
    """某小时的多空比按"时间戳 + 1 小时 + 5 分钟"才算公布（保守，避免偷看），在之后第一根 1 小时 K 线开盘成交。"""
    if len(ratios) < n + 2 or not candles:
        return None
    opens = [c[0] for c in candles]
    a = new_account()
    a["start_t"], a["last_funding_t"] = None, None
    first_t = None
    for i in range(n - 1, len(ratios)):
        avail = ratios[i][0] + H + delay_ms
        k = bisect.bisect_left(opens, avail)
        if k >= len(candles):
            break
        t, px = candles[k][0], candles[k][1]
        if first_t is None:
            first_t, a["start_t"], a["start_price"] = t, t, px
        step(a, t, px, ratios[:i + 1], fee_bps, n)
        a["curve"].append([t, round(equity(a, px), 2), px])
    if first_t is None:
        return None
    last_px, last_t = candles[-1][2], candles[-1][0] + H
    s = summary(a, last_px, last_t)
    s["curve"] = [[t, round((e / a["start_cash"] - 1) * 100, 2), round((p / a["start_price"] - 1) * 100, 2)] for t, e, p in a["curve"]]
    s["from"], s["to"] = first_t, last_t
    return s


# ---------------------------------------------------------------- 演示
def demo_ratios(now, hours=480, seed=3):
    rng = random.Random(seed)
    r, out = 1.6, []
    for k in range(hours, 0, -1):
        r = max(0.5, r + rng.gauss(0, 0.04) - (r - 1.6) * 0.05)
        out.append((now // H * H - k * H, round(r, 4)))
    return out


def demo_candles(now, hours=480, seed=4):
    rng = random.Random(seed)
    p, out = 95000.0, []
    for k in range(hours, 0, -1):
        o = p; p *= math.exp(rng.gauss(0, 0.006))
        out.append((now // H * H - k * H, o, p))
    return out
