"""
双指标（Zero-Lag MA × T3 Velocity）1 小时模拟盘 —— 只模拟，不下单。BTC、黄金各一个独立账本。

规则和回测时事先定死的那一套完全一样，不调参数：
  ZLMA = EMA(收盘 + (收盘 − EMA15), 15)，在 EMA15 上方为绿、下方为红；T3(20, 0.7) 比上一根高为绿、低为红。
  两个从"不同色"变成"同色"（或一起换色）的那根收盘 → 下一根开盘进场，绿做多、红做空。
  止损 = 前 10 根的最低 / 最高价，至少 1 倍 ATR14；止盈 = 止损幅度的 2 倍；同一根都碰到按先止损。
  每笔最多亏总资金约 1%，仓位最多 3 倍；同时只拿一笔，拿着的时候不看新信号。
每一侧成本 0.08%（吃单 0.06% + 滑点 0.02%）。没算资金费。
只用已经走完的 K 线，所以进出场会在那一小时结束后才显示；停机期间漏掉的 K 线，重启后按顺序补算。
"""
import math
import random
import time

import collector

H = 3_600_000
START_CASH, RISK, MAX_LEV, SIDE_COST, RR = 10_000.0, 0.01, 3.0, 0.0008, 2.0
WARMUP = 300
MARKETS = {"BTC": dict(name="BTC", insts=["BTCUSDT"], bt="1 小时回测（2021～2026）：胜率 33%，年化约 −10%，最大回撤 −57%"),
           "GOLD": dict(name="黄金", insts=["PAXGUSDT", "XAUUSDT"], bt="1 小时回测（2021～2026）：胜率 31%，年化约 −20%，最大回撤 −76%")}


# ---------------------------------------------------------------- 数据
def fetch(inst):
    """[(开盘时间ms, 开, 高, 低, 收)]，从早到晚，最后一根可能还没走完。"""
    q = f"symbol={inst}&productType=USDT-FUTURES&granularity=1H"
    base = f"{collector.BG_REST}/api/v2/mix/market"
    have = {}

    def add(rows):
        for c in rows or []:
            have[int(c[0])] = (int(c[0]), *(float(x) for x in c[1:5]))
    add(collector.http_json(f"{base}/candles?{q}&limit=1000")["data"])
    while have and len(have) < 800:                      # 接口一次给得少，就往前翻
        n, end = len(have), min(have)
        add(collector.http_json(f"{base}/history-candles?{q}&endTime={end}&limit=200")["data"])
        if len(have) == n:
            break
        time.sleep(0.1)
    if len(have) < WARMUP + 2:
        raise RuntimeError(f"{inst} 的 1 小时 K 线只有 {len(have)} 根，不够算指标")
    return [have[t] for t in sorted(have)]


# ---------------------------------------------------------------- 指标
def _ema(xs, n):
    a, out = 2 / (n + 1), []
    for x in xs:
        out.append(x if not out else out[-1] + a * (x - out[-1]))
    return out


def indicators(cs):
    """每根 K 线：zl（1 绿 / −1 红）、t3（同上）、ATR14。"""
    c = [x[4] for x in cs]
    e = _ema(c, 15)
    z = _ema([a + (a - b) for a, b in zip(c, e)], 15)
    es, b = [c], 0.7
    for _ in range(6):
        es.append(_ema(es[-1], 20))
    k6, k5, k4, k3 = -b**3, 3*b*b + 3*b**3, -6*b*b - 3*b - 3*b**3, 1 + 3*b + b**3 + 3*b*b
    t3 = [k6*p + k5*q + k4*r + k3*s for p, q, r, s in zip(es[6], es[5], es[4], es[3])]
    sg = lambda x: (x > 0) - (x < 0)
    atr = []
    for i, x in enumerate(cs):
        pc = c[i - 1] if i else c[0]
        tr = max(x[2] - x[3], abs(x[2] - pc), abs(x[3] - pc))
        atr.append(tr if not atr else atr[-1] + (tr - atr[-1]) / 14)
    return [sg(p - q) for p, q in zip(z, e)], [0] + [sg(q - p) for p, q in zip(t3, t3[1:])], atr


# ---------------------------------------------------------------- 账本
def new_account():
    return dict(cash=START_CASH, start_t=None, start_price=None, last_t=None, inst=None, pos=None, pending=None,
                trades=[], n=0, wins=0, fees=0.0, peak=START_CASH, maxdd=0.0, curve=[], gaps=0)


def equity(a, price):
    p = a["pos"]
    return a["cash"] + (p["side"] * p["qty"] * (price - p["entry"]) if p else 0.0)


def advance(a, cs, now):
    """把上次之后走完的 K 线逐根算完。第一次运行只记起点，不拿历史信号开仓。返回是否有变化。"""
    cs = [c for c in cs if c[0] + H <= now]
    if len(cs) < 2:
        return False
    if a["last_t"] is None:
        a.update(last_t=cs[-1][0], start_t=cs[-1][0] + H, start_price=cs[-1][4])
        a["curve"].append([a["start_t"], START_CASH, cs[-1][4]])
        return True
    todo = [i for i, c in enumerate(cs) if c[0] > a["last_t"]]
    if not todo:
        return False
    zl, t3, atr = indicators(cs)
    same = lambda i: zl[i] if zl[i] and zl[i] == t3[i] else 0
    for i in todo:
        t, o, h, l, c = cs[i]
        if t != a["last_t"] + H:                         # 中间缺 K 线：旧信号作废
            a["gaps"] += 1; a["pending"] = None
        g, a["pending"] = a["pending"], None
        if g and not a["pos"]:
            s = g["side"]
            dist = max(o - g["ext"] if s > 0 else g["ext"] - o, g["atr"])
            if dist > 0:
                qty = min(a["cash"] * RISK / dist, a["cash"] * MAX_LEV / o)
                fee = qty * o * SIDE_COST
                a["cash"] -= fee; a["fees"] += fee
                a["pos"] = dict(side=s, t=t, entry=o, qty=qty, sl=o - s * dist, tp=o + s * RR * dist, fee=fee)
        p = a["pos"]
        if p:
            s, px, why = p["side"], None, None
            if (l <= p["sl"]) if s > 0 else (h >= p["sl"]):
                px, why = (min(o, p["sl"]) if s > 0 else max(o, p["sl"])), "止损"
            elif (h >= p["tp"]) if s > 0 else (l <= p["tp"]):
                px, why = p["tp"], "止盈"
            if px is not None:
                fee = p["qty"] * px * SIDE_COST
                gross = s * p["qty"] * (px - p["entry"])
                a["cash"] += gross - fee; a["fees"] += fee
                pnl = gross - fee - p["fee"]
                a["n"] += 1; a["wins"] += pnl > 0
                a["trades"].append(dict(t=p["t"], exit_t=t, side=s, entry=p["entry"], sl=p["sl"], tp=p["tp"],
                                        exit=px, why=why, pnl=round(pnl, 2)))
                a["trades"] = a["trades"][-1000:]
                a["pos"] = None
        if not a["pos"] and i >= 10 and same(i) and same(i) != same(i - 1):
            s, w = same(i), cs[i - 9:i + 1]
            a["pending"] = dict(side=s, t=t, atr=atr[i], ext=min(x[3] for x in w) if s > 0 else max(x[2] for x in w))
        eq = equity(a, c)
        a["peak"] = max(a["peak"], eq); a["maxdd"] = min(a["maxdd"], eq / a["peak"] - 1)
        a["curve"].append([t + H, round(eq, 2), c])
        a["last_t"] = t
    a["curve"] = a["curve"][-24 * 400:]
    return True


def summary(a, price, now):
    if a["start_t"] is None or not price:
        return dict(running=False)
    eq = equity(a, price)
    return dict(running=True, days=round(max(0, now - a["start_t"]) / 86_400_000, 2), equity=round(eq, 2),
                ret_pct=round((eq / START_CASH - 1) * 100, 2), hold_pct=round((price / a["start_price"] - 1) * 100, 2),
                maxdd_pct=round(min(a["maxdd"], eq / a["peak"] - 1) * 100, 2), n=a["n"],
                win=round(a["wins"] / a["n"], 3) if a["n"] else None, fees=round(a["fees"], 2), gaps=a["gaps"],
                start_t=a["start_t"], inst=a["inst"], last_t=a["last_t"])


# ---------------------------------------------------------------- 演示
def demo_candles(n=1400, seed=3, p=90000.0, vol=0.005):
    rng, out = random.Random(seed), []
    t0 = int(time.time() * 1000) // H * H - (n - 1) * H
    for k in range(n):
        o = p; path = [o]
        for _ in range(6):
            path.append(path[-1] * math.exp(rng.gauss(0, vol / 6 ** 0.5)))
        p = path[-1]
        out.append((t0 + k * H, o, max(path), min(path), p))
    return out
