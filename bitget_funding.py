"""
Bitget 资金费极端排名 + 规律统计。

排名：Bitget 全部 USDT 永续的当前资金费率，换算成每天多少，按正负各取最极端的。
规律统计：用 Bitget 的真实历史（资金费结算记录 + 1 小时 K 线），找出过去每一次
"资金费率极端"的结算时刻，看结算前后价格怎么走：
  - 结算前 2 小时、结算后 1 / 4 / 24 小时的平均涨跌和上涨比例
  - "抢资金费"：结算前 1 小时站到收钱的一边、结算后 1 小时平仓，扣手续费后赚不赚
  - 从结算前 6 小时到结算后 24 小时的平均价格走势
样本不够或者结果不明显时，明确说"没有稳定规律"，不硬给方向。只读，不下单。
"""
import math
import random
import statistics
import time

import collector

H = 3_600_000
PATH_HOURS = list(range(-6, 25))           # 平均走势：结算前 6 小时到结算后 24 小时


def _f(x, default=None):
    try:
        v = float(x)
        return v if math.isfinite(v) else default
    except (TypeError, ValueError):
        return default


# ---------------------------------------------------------------- 拉数据（Bitget 公开接口）
def fetch_ranking_raw():
    """返回 [{symbol, rate, interval_h, last, change24h, volume_usd, oi_usd}]。"""
    base = f"{collector.BG_REST}/api/v2/mix/market"
    tick = collector.http_json(f"{base}/tickers?productType=USDT-FUTURES")["data"]
    intervals = {}
    try:
        for c in collector.http_json(f"{base}/contracts?productType=USDT-FUTURES")["data"]:
            if c.get("symbolStatus", "normal") == "normal":
                intervals[c["symbol"]] = _f(c.get("fundInterval"))
    except Exception:
        pass
    out = []
    for t in tick:
        sym, rate, last = t.get("symbol", ""), _f(t.get("fundingRate")), _f(t.get("lastPr"))
        if not sym.endswith("USDT") or rate is None or not last:
            continue
        if intervals and sym not in intervals:          # 不在正常交易状态
            continue
        out.append(dict(symbol=sym[:-4], rate=rate, interval_h=intervals.get(sym) or 8.0, last=last,
                        change24h=_f(t.get("change24h"), 0.0),
                        volume_usd=_f(t.get("usdtVolume")) or _f(t.get("quoteVolume"), 0.0),
                        oi_usd=(_f(t.get("holdingAmount"), 0.0) or 0.0) * last))
    return out


def fetch_history(sym):
    """(资金费结算 [(时间ms, 费率)], 1 小时 K 线 [(开盘时间ms, 开, 收)])，都按时间从早到晚。"""
    base = f"{collector.BG_REST}/api/v2/mix/market"
    inst = collector.bg_inst(sym)
    fr = collector.http_json(f"{base}/history-fund-rate?symbol={inst}&productType=USDT-FUTURES&pageSize=100")["data"]
    funding = sorted((int(x["fundingTime"]), float(x["fundingRate"])) for x in fr)
    candles = []
    for limit in (1000, 200):
        try:
            d = collector.http_json(f"{base}/candles?symbol={inst}&productType=USDT-FUTURES"
                                    f"&granularity=1H&limit={limit}")["data"]
            candles = sorted((int(c[0]), float(c[1]), float(c[4])) for c in d)
            if candles:
                break
        except Exception:
            continue
    return funding, candles


# ---------------------------------------------------------------- 排名
def ranking(raw, now_ms, min_volume_usd=1e6, top=15):
    rows = []
    for r in raw:
        if r["volume_usd"] < min_volume_usd:
            continue
        ih = r["interval_h"] if r["interval_h"] and r["interval_h"] > 0 else 8.0
        step = int(ih * H)
        rows.append(dict(r, interval_h=ih, rate_pct=round(r["rate"] * 100, 4),
                         daily_pct=round(r["rate"] / ih * 24 * 100, 3),
                         apr_pct=round(r["rate"] / ih * 24 * 365 * 100, 1),
                         next_ms=(now_ms // step + 1) * step,
                         receive=("做多收钱" if r["rate"] < 0 else "做空收钱" if r["rate"] > 0 else "—")))
    pos = sorted([r for r in rows if r["rate"] > 0], key=lambda r: -r["daily_pct"])[:top]
    neg = sorted([r for r in rows if r["rate"] < 0], key=lambda r: r["daily_pct"])[:top]
    rows.sort(key=lambda r: -r["daily_pct"])
    return dict(positive=pos, negative=neg, all=rows, n_all=len(raw), n_liquid=len(rows))


# ---------------------------------------------------------------- 规律统计
def events_for(sym, funding, candles, threshold):
    """这个币每次 |费率| ≥ threshold 的结算，结算前后各个时间点相对结算时刻的价格变化（bps）。"""
    if not candles:
        return []
    price_at = {}                                   # 整点 → 价格（该小时 K 线的开盘价）
    for t, o, c in candles:
        price_at[t] = o
        price_at.setdefault(t + H, c)
    out = []
    for t, rate in funding:
        if abs(rate) < threshold:
            continue
        t0 = t // H * H
        p0 = price_at.get(t0)
        if not p0:
            continue
        path = {}
        for h in PATH_HOURS:
            p = price_at.get(t0 + h * H)
            if p:
                path[h] = (p / p0 - 1) * 1e4
        if 1 not in path or -1 not in path:
            continue
        out.append(dict(symbol=sym, t=t, rate=rate, path=path))
    return out


def _bucket(evs, fee_bps):
    def col(h):
        return [e["path"][h] for e in evs if h in e["path"]]

    def stat(h, base=0):
        v = [e["path"][h] - (e["path"][base] if base else 0) for e in evs if h in e["path"] and (not base or base in e["path"])]
        if not v:
            return None
        return dict(n=len(v), mean=round(statistics.fmean(v), 1), median=round(statistics.median(v), 1),
                    up=round(sum(1 for x in v if x > 0) / len(v), 3))
    # 抢资金费：结算前 1 小时开在收钱的一边，结算后 1 小时平。负费率做多、正费率做空。
    grab = []
    for e in evs:
        side = -1 if e["rate"] > 0 else 1
        move = e["path"][1] - e["path"][-1]
        grab.append(side * move + abs(e["rate"]) * 1e4 - fee_bps)
    path = []
    for h in PATH_HOURS:
        v = col(h)
        path.append([h, round(statistics.fmean(v), 1) if len(v) >= 3 else None, len(v)])
    return dict(
        n=len(evs), symbols=len({e["symbol"] for e in evs}),
        avg_rate_pct=round(statistics.fmean(abs(e["rate"]) for e in evs) * 100, 3) if evs else None,
        pre2h=stat(0, -2) if evs else None, post1h=stat(1), post4h=stat(4), post24h=stat(24),
        grab=dict(n=len(grab), mean=round(statistics.fmean(grab), 1), median=round(statistics.median(grab), 1),
                  win=round(sum(1 for g in grab if g > 0) / len(grab), 3)) if grab else None,
        path=path)


def verdict(b, sign, fee_bps, min_n=30):
    """把统计结果翻成一句话。sign = +1 正费率极端 / −1 负费率极端。"""
    if not b or b["n"] < min_n:
        return dict(dir=None, text=f"样本只有 {b['n'] if b else 0} 次，少于 {min_n} 次，先不下结论")
    out = []
    p4 = b["post4h"]
    if p4 and p4["n"] >= min_n and abs(p4["mean"]) > fee_bps and (p4["up"] >= 0.58 or p4["up"] <= 0.42):
        d = "多" if p4["mean"] > 0 else "空"
        out.append(f"结算后 4 小时{'上涨' if d == '多' else '下跌'}居多（{p4['up'] * 100:.0f}% 的次数上涨，平均 {p4['mean']:+.0f} bps）→ 结算后倾向开{d}")
        direction = d
    else:
        direction = None
        out.append("结算后 4 小时涨跌各半，或者平均幅度不够付手续费，没有稳定方向")
    g = b["grab"]
    if g and g["mean"] > 0 and g["win"] >= 0.55:
        out.append(f"抢资金费（结算前 1 小时开{'空' if sign > 0 else '多'}、结算后 1 小时平）扣费后平均 {g['mean']:+.0f} bps，{g['win'] * 100:.0f}% 赚钱")
    elif g and g["mean"] > 0:
        out.append(f"抢资金费扣费后平均 {g['mean']:+.0f} bps，但只有 {g['win'] * 100:.0f}% 的次数赚钱，靠少数几次大赚撑着，不稳定")
    elif g:
        out.append(f"抢资金费扣费后平均 {g['mean']:+.0f} bps，只有 {g['win'] * 100:.0f}% 赚钱 → 价格反向走的幅度吃掉了资金费，不值得")
    return dict(dir=direction, text="；".join(out))


def study(histories, threshold=0.001, fee_bps=12.0):
    """histories: {sym: (funding, candles)}。threshold 是每次结算的费率绝对值（0.001 = 0.1%）。"""
    evs = []
    for sym, (funding, candles) in histories.items():
        evs += events_for(sym, funding, candles, threshold)
    pos = [e for e in evs if e["rate"] > 0]
    neg = [e for e in evs if e["rate"] < 0]
    bp, bn = _bucket(pos, fee_bps), _bucket(neg, fee_bps)
    return dict(threshold_pct=threshold * 100, fee_bps=fee_bps, symbols=len(histories),
                positive=dict(bp, verdict=verdict(bp, 1, fee_bps)),
                negative=dict(bn, verdict=verdict(bn, -1, fee_bps)),
                recent=sorted(({"symbol": e["symbol"], "t": e["t"], "rate_pct": round(e["rate"] * 100, 3),
                                "pre1h": round(-e["path"][-1], 1), "post1h": round(e["path"][1], 1),
                                "post4h": e["path"].get(4) and round(e["path"][4], 1),
                                "post24h": e["path"].get(24) and round(e["path"][24], 1)} for e in evs),
                              key=lambda x: -x["t"])[:40])


# ---------------------------------------------------------------- 演示数据
def demo(now_ms, seed=7):
    rng = random.Random(seed)
    names = ["MYX", "AIA", "COAI", "BLESS", "ZORA", "TRUMP", "PUMP", "M", "XPL", "ASTER", "SAPIEN", "HEMI",
             "LINEA", "AVNT", "STBL", "WLFI", "OPEN", "SOMI", "BTC", "ETH", "SOL", "DOGE", "XRP", "SUI"]
    raw = []
    for n in names:
        tail = rng.random()
        rate = rng.choice([-1, 1]) * (0.02 * tail ** 4 + 0.00005) if n not in ("BTC", "ETH", "SOL") else 0.0001
        raw.append(dict(symbol=n, rate=round(rate, 6), interval_h=rng.choice([8, 4, 4, 1]) if abs(rate) > 0.002 else 8.0,
                        last=round(rng.uniform(0.01, 50), 4), change24h=rng.gauss(0, 0.12),
                        volume_usd=rng.uniform(2e6, 3e8), oi_usd=rng.uniform(1e6, 8e7)))
    hist = {}
    for n in names[:14]:
        ih = 4
        t_end = now_ms // H * H
        candles, p = [], 1.0
        for k in range(400, 0, -1):
            o = p
            p *= math.exp(rng.gauss(0, 0.012))
            candles.append((t_end - k * H, o, p))
        funding = []
        for k in range(1, 90):
            t = t_end - k * ih * H
            funding.append((t, rng.choice([-1, 1]) * abs(rng.gauss(0.002, 0.003))))
        # 让演示里有"负费率之后反弹"的样子
        price = {c[0]: c for c in candles}
        for t, r in funding:
            if r < -0.001:
                for j in range(1, 6):
                    if t + j * H in price:
                        a, o, c = price[t + j * H]
                        price[t + j * H] = (a, o * 1.004, c * 1.004)
        hist[n] = (sorted(funding), sorted(price.values()))
    return raw, hist
