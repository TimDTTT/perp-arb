"""
放量突破（Dan Zanger 的方法）在 Bitget 合约上的回测。

规则（和那张图一致，尽量不加自己的发挥）：
  1. 阻力线 = 前 base_len 根 K 线的最高价；这段时间的振幅（最高到最低）不超过 base_max_range，算"整理过"。
  2. 某根 K 线收盘第一次站上阻力线，且这根的成交额 ≥ 前 vol_len 根平均成交额 × vol_mult，就是信号。
  3. 下一根开盘买入；开盘价已经比阻力线高出 max_chase（5%）就不追；开盘跌回阻力线下面也不买。
  4. 收盘跌回阻力线下面 → 下一根开盘全部卖掉；盘中跌破阻力线 hard_stop（8%）直接止损。
  5. 盘中涨到 +tp1（15%）先卖 tp1_frac（25%）；之后收盘跌破 trail_ma 均线（上升支撑）就卖掉剩下的。
  6. 最多拿 max_hold 根 K 线。
成本：Bitget 吃单往返手续费 + 每边滑点。每笔按同样金额、1 倍计算收益率（不加杠杆）。
注意：真实做法是盘中一突破就买，这里只能等收盘确认成交量，所以买点会比 Zanger 晚一些。
"""
import math
import random
import statistics
import time

import collector

GRAN_MS = {"1D": 86_400_000, "4H": 14_400_000}

BASE = dict(base_len=20, vol_len=20, vol_mult=3.0, base_max_range=0.35, max_chase=0.05, hard_stop=0.08,
            tp1=0.15, tp1_frac=0.25, trail_ma=10, max_hold=60, fee_bps=12.0, slip_bps=5.0, regime=False)

VARIANTS = [
    ("zanger", "原版：3 倍量", {}),
    ("vol15", "量放宽到 1.5 倍", dict(vol_mult=1.5)),
    ("novol", "不看成交量", dict(vol_mult=0.0)),
    ("regime", "原版 + 只在 BTC 上涨时做", dict(regime=True)),
]


# ---------------------------------------------------------------- 拉 K 线
def fetch_candles(sym, gran, days, cache=None):
    """返回 [(开盘时间ms, 开, 高, 低, 收, 成交额USDT)]，从早到晚，只保留已经走完的 K 线。
    cache：之前拉过的同一列表，只补新的部分。"""
    step = GRAN_MS[gran]
    now = int(time.time() * 1000)
    have = {c[0]: c for c in (cache or [])}
    start_need = now - days * 86_400_000
    end = now
    if have:                                     # 已有缓存：只往后补
        start_need = max(start_need, max(have) - 3 * step)
    window = min(200 * step, 89 * 86_400_000)    # 一次最多 200 根，且时间跨度不超过 90 天
    inst = collector.bg_inst(sym)
    base = f"{collector.BG_REST}/api/v2/mix/market/history-candles?symbol={inst}&productType=USDT-FUTURES&granularity={gran}"
    while end > start_need:
        st = max(start_need, end - window)
        d = collector.http_json(f"{base}&startTime={st}&endTime={end}&limit=200")["data"] or []
        for c in d:
            t = int(c[0])
            qv = float(c[6]) if len(c) > 6 else float(c[5]) * float(c[4])
            have[t] = (t, float(c[1]), float(c[2]), float(c[3]), float(c[4]), qv)
        if not d and not have:
            break
        if not d and st < min(have, default=end):  # 更早的已经没有数据（币上线晚）
            break
        end = st
        time.sleep(0.12)
    return [c for t, c in sorted(have.items()) if t >= now - days * 86_400_000 and t + step <= now]


# ---------------------------------------------------------------- 回测
def _ma(xs, i, n):
    return sum(xs[i - n + 1:i + 1]) / n if i + 1 >= n else None


def run_symbol(sym, cs, p, regime_ok=None, skip_day=None):
    """regime_ok(ts) -> bool，用于"只在大盘上涨时做"；skip_day(ts) -> True 的那天放量不算（如季度交割日）。返回交易列表。"""
    o = [c[1] for c in cs]; h = [c[2] for c in cs]; l = [c[3] for c in cs]; cl = [c[4] for c in cs]; v = [c[5] for c in cs]
    n, L = len(cs), max(p["base_len"], p["vol_len"], p["trail_ma"])
    slip, trades, i = p["slip_bps"] / 1e4, [], L
    while i < n - 1:
        pivot = max(h[i - p["base_len"]:i])
        lowb = min(l[i - p["base_len"]:i])
        avgv = sum(v[i - p["vol_len"]:i]) / p["vol_len"]
        sig = (cl[i] > pivot and cl[i - 1] <= pivot and avgv > 0 and v[i] >= p["vol_mult"] * avgv
               and (pivot - lowb) / pivot <= p["base_max_range"] and cl[i] <= pivot * (1 + p["max_chase"])
               and (not p["regime"] or (regime_ok and regime_ok(cs[i][0])))
               and not (skip_day and skip_day(cs[i][0])))
        if not sig or not (pivot < o[i + 1] <= pivot * (1 + p["max_chase"])):
            i += 1
            continue
        e_idx = i + 1
        entry = o[e_idx] * (1 + slip)
        legs, left, tp_done, reason, j, mfe = [], 1.0, False, None, e_idx, 0.0
        hard = pivot * (1 - p["hard_stop"])
        while j < n:
            mfe = max(mfe, h[j] / entry - 1)
            if l[j] <= hard:                                   # 盘中硬止损（保守：先于止盈判断）
                legs.append((left, min(o[j], hard) * (1 - slip))); left = 0; reason = "急跌止损"; break
            if not tp_done and h[j] >= entry * (1 + p["tp1"]):
                legs.append((p["tp1_frac"], max(o[j], entry * (1 + p["tp1"])) * (1 - slip)))
                left -= p["tp1_frac"]; tp_done = True
            if cl[j] < pivot:
                reason = "跌回阻力线"
            elif tp_done and cl[j] < _ma(cl, j, p["trail_ma"]):
                reason = "跌破均线"
            elif j - e_idx + 1 >= p["max_hold"]:
                reason = "到期"
            if reason:
                px = (o[j + 1] if reason != "到期" and j + 1 < n else cl[j]) * (1 - slip)
                legs.append((left, px)); left = 0
                if reason != "到期" and j + 1 < n:
                    j += 1
                break
            j += 1
        if left > 0:                                           # 数据走完还拿着：按最后收盘算，标"持有中"
            legs.append((left, cl[-1] * (1 - slip))); reason = "持有中"; j = n - 1
        gross = sum(f * (px / entry - 1) for f, px in legs)
        ret = gross - p["fee_bps"] / 1e4
        trades.append(dict(symbol=sym, sig_t=cs[i][0], entry_t=cs[e_idx][0], exit_t=cs[min(j, n - 1)][0],
                           entry=round(entry, 8), pivot=round(pivot, 8), vol_x=round(v[i] / avgv, 2),
                           ret_pct=round(ret * 100, 2), bars=min(j, n - 1) - e_idx + 1,
                           mfe_pct=round(mfe * 100, 1), reason=reason, tp=tp_done))
        i = max(j, i + 1)
    return trades


def stats(trades):
    if not trades:
        return dict(n=0)
    r = [t["ret_pct"] for t in trades]
    w, ls = [x for x in r if x > 0], [x for x in r if x <= 0]
    eq, peak, dd, curve = 0.0, 0.0, 0.0, []
    for t in sorted(trades, key=lambda t: t["exit_t"]):
        eq += t["ret_pct"]; peak = max(peak, eq); dd = min(dd, eq - peak)
        curve.append([t["exit_t"], round(eq, 2)])
    srt = sorted(trades, key=lambda t: t["entry_t"])
    half = len(srt) // 2
    m = lambda xs: round(statistics.fmean(x["ret_pct"] for x in xs), 2) if xs else None
    streak = best = 0
    for x in (t["ret_pct"] for t in sorted(trades, key=lambda t: t["exit_t"])):
        streak = streak + 1 if x <= 0 else 0; best = max(best, streak)
    return dict(n=len(r), win=round(len(w) / len(r), 3), mean=round(statistics.fmean(r), 2),
                median=round(statistics.median(r), 2), avg_win=round(statistics.fmean(w), 2) if w else None,
                avg_loss=round(statistics.fmean(ls), 2) if ls else None,
                pf=round(sum(w) / -sum(ls), 2) if ls and sum(ls) < 0 else None,
                total=round(sum(r), 1), maxdd=round(dd, 1), max_losing_streak=best,
                first_half=m(srt[:half]), second_half=m(srt[half:]),
                best=max(r), worst=min(r), symbols=len({t["symbol"] for t in trades}),
                avg_bars=round(statistics.fmean(t["bars"] for t in trades), 1), curve=curve)


def btc_regime(btc, ma_len):
    """BTC 收盘在 ma_len 均线上方 = 上涨。返回 f(ts)：用 ts 之前（含）最近一根已走完的 BTC K 线判断。"""
    if not btc:
        return None
    cl = [c[4] for c in btc]
    ok = {}
    for i, c in enumerate(btc):
        m = _ma(cl, i, ma_len)
        ok[c[0]] = m is not None and c[4] > m
    ts = sorted(ok)
    import bisect

    def f(t):
        k = bisect.bisect_right(ts, t) - 1
        return k >= 0 and ok[ts[k]]
    return f


def scan_now(sym, cs, p):
    """最新一根走完的 K 线：离阻力线多远、量是平时几倍、是不是刚放量突破。"""
    L = max(p["base_len"], p["vol_len"])
    if len(cs) <= L:
        return None
    i = len(cs) - 1
    pivot = max(c[2] for c in cs[i - p["base_len"]:i]); lowb = min(c[3] for c in cs[i - p["base_len"]:i])
    avgv = sum(c[5] for c in cs[i - p["vol_len"]:i]) / p["vol_len"]
    c = cs[i][4]
    vx = cs[i][5] / avgv if avgv else None
    status = ("放量突破" if c > pivot and cs[i - 1][4] <= pivot and vx and vx >= p["vol_mult"] else
              "突破但量不够" if c > pivot and cs[i - 1][4] <= pivot else
              "已在阻力线上方" if c > pivot else "在阻力线下方")
    return dict(symbol=sym, t=cs[i][0], close=c, pivot=pivot, dist_pct=round((c / pivot - 1) * 100, 2),
                vol_x=round(vx, 2) if vx else None, base_range_pct=round((pivot - lowb) / pivot * 100, 1),
                tight=(pivot - lowb) / pivot <= p["base_max_range"], need_vol=round(avgv * p["vol_mult"]),
                status=status)


def run_all(data, gran, params=None, regime_sym="BTC", regime_ma=None, skip_day=None, variants=None):
    """data: {sym: candles}。返回 {variants:[...], trades:{key:[...]}, scan:[...]}"""
    p0 = dict(BASE, **(params or {}))
    reg = btc_regime(data.get(regime_sym), regime_ma or (50 if gran == "1D" else 300))
    out, trades = [], {}
    for key, name, over in (variants or VARIANTS):
        p = dict(p0, **over)
        tr = []
        for sym, cs in data.items():
            tr += run_symbol(sym, cs, p, reg, skip_day)
        trades[key] = sorted(tr, key=lambda t: -t["entry_t"])
        s = stats(tr)
        out.append(dict(key=key, name=name, gran=gran, params={k: p[k] for k in ("vol_mult", "regime")}, **s))
    scan = [x for x in (scan_now(s, cs, p0) for s, cs in data.items()) if x]
    scan.sort(key=lambda x: (x["status"] != "放量突破", abs(x["dist_pct"])))
    span = [min((cs[0][0] for cs in data.values() if cs), default=None),
            max((cs[-1][0] for cs in data.values() if cs), default=None)]
    return dict(variants=out, trades=trades, scan=scan, span=span, n_symbols=len(data), params=p0)


def verdict(res):
    """用原版、不看量两组的对比回答：放量这个条件有没有用、扣费后能不能赚钱。"""
    v = {x["key"]: x for x in res["variants"]}
    z, nv = v.get("zanger", {}), v.get("novol", {})
    if not z.get("n"):
        return "原版规则在这段时间里一次信号都没有，样本为零，没法下结论"
    lines = []
    if z["n"] < 30:
        lines.append(f"原版只出现 {z['n']} 次信号，样本太少，结果只能参考")
    lines.append(f"原版每笔平均 {z['mean']:+.2f}%（扣手续费和滑点后），胜率 {z['win'] * 100:.0f}%，"
                 f"赚的平均 {z['avg_win'] or 0:+.1f}%、亏的平均 {z['avg_loss'] or 0:+.1f}%")
    if nv.get("n"):
        diff = z["mean"] - nv["mean"]
        lines.append(f"不看成交量时每笔平均 {nv['mean']:+.2f}% → 3 倍量这个条件"
                     + ("确实有帮助" if diff > 0.5 else "帮助不大" if diff > -0.5 else "反而更差"))
    if z.get("first_half") is not None and z.get("second_half") is not None:
        same = (z["first_half"] > 0) == (z["second_half"] > 0)
        lines.append(f"前一半时间每笔 {z['first_half']:+.2f}%、后一半 {z['second_half']:+.2f}% → "
                     + ("前后一致" if same else "前后相反，不稳定"))
    ok = z["n"] >= 30 and z["mean"] > 0.3 and z.get("first_half", 0) > 0 and z.get("second_half", 0) > 0
    return ("值得继续观察：" if ok else "不建议用：") + "；".join(lines)


# ---------------------------------------------------------------- 演示数据
def demo(gran, days, n_sym=30, seed=11):
    rng = random.Random(seed + (1 if gran == "4H" else 0))
    step = GRAN_MS[gran]
    bars = days * 86_400_000 // step
    t_end = int(time.time() * 1000) // step * step - step
    names = ["BTC", "ETH", "SOL", "XRP", "DOGE", "SUI", "LINK", "AVAX", "ADA", "TRX", "LTC", "BCH", "DOT", "NEAR",
             "APT", "ARB", "OP", "INJ", "TIA", "SEI", "WIF", "PEPE", "ONDO", "ENA", "TAO", "HYPE", "AAVE", "UNI", "FIL", "ATOM"]
    out = {}
    for s in names[:n_sym]:
        p, vol0, cs = rng.uniform(0.5, 300), rng.uniform(5e6, 5e8), []
        sig = 0.035 if gran == "1D" else 0.015
        drift = 0.0
        for k in range(bars):
            t = t_end - (bars - 1 - k) * step
            if rng.random() < 0.01:
                drift = rng.gauss(0.004, 0.006)                # 偶尔出现一段放量上涨
                vm = rng.uniform(2.5, 5)
            else:
                drift *= 0.93; vm = 1
            o = p
            p = max(1e-6, p * math.exp(rng.gauss(drift, sig)))
            hi, lo = max(o, p) * (1 + abs(rng.gauss(0, sig / 2))), min(o, p) * (1 - abs(rng.gauss(0, sig / 2)))
            cs.append((t, o, hi, lo, p, vol0 * vm * math.exp(rng.gauss(0, 0.35))))
        out[s] = cs
    return out


# ---------------------------------------------------------------- 账户模拟（真实资金曲线）和基准对比
def _cagr(v0, v1, days):
    return ((v1 / v0) ** (365.25 / days) - 1) * 100 if days > 30 and v0 > 0 and v1 > 0 else None


def _curve_stats(curve, start_cash):
    peak, dd = start_cash, 0.0
    for _, v in curve:
        peak = max(peak, v); dd = min(dd, v / peak - 1)
    v1 = curve[-1][1]
    days = (curve[-1][0] - curve[0][0]) / 86_400_000
    return dict(final=round(v1), total_pct=round((v1 / start_cash - 1) * 100, 1),
                cagr_pct=round(c, 1) if (c := _cagr(start_cash, v1, days)) is not None else None,
                maxdd_pct=round(dd * 100, 1), years=round(days / 365.25, 1))


def account_sim(trades, data, calendar, slots=5, start_cash=100_000.0):
    """10 万美元，最多同时拿 slots 只，每只用开仓时总资产的 1/slots；同一天信号太多时先买放量倍数大的；
    没有信号时现金闲着（不算利息）。每天收盘按收盘价估值。卖出按每笔回测收益（已含分批卖、手续费、滑点）结算。"""
    closes = {s: {c[0]: c[4] for c in cs} for s, cs in data.items()}
    by_entry, taken, skipped = {}, 0, 0
    for t in trades:
        by_entry.setdefault(t["entry_t"], []).append(t)
    cash, held, curve, expo = start_cash, [], [], []
    last_px = {}

    def value():
        return cash + sum(h["alloc"] * last_px.get(h["t"]["symbol"], h["t"]["entry"]) / h["t"]["entry"] for h in held)

    def close_out(day, same_day):
        nonlocal cash
        keep = []
        for h in held:
            if h["t"]["exit_t"] == day and (h["day"] == day) == same_day:
                cash += h["alloc"] * (1 + h["t"]["ret_pct"] / 100)
            else:
                keep.append(h)
        held[:] = keep

    for day in calendar:
        close_out(day, False)                         # 之前买的，今天开盘卖
        todays = sorted(by_entry.get(day, []), key=lambda t: -t["vol_x"])
        for t in todays:
            if len(held) >= slots:
                skipped += 1
                continue
            alloc = min(value() / slots, cash)
            if alloc <= 0:
                skipped += 1
                continue
            cash -= alloc
            held.append(dict(t=t, alloc=alloc, day=day))
            last_px[t["symbol"]] = t["entry"]
            taken += 1
        close_out(day, True)                          # 当天买当天就止损的
        for h in held:
            px = closes.get(h["t"]["symbol"], {}).get(day)
            if px:
                last_px[h["t"]["symbol"]] = px
        v = value()
        curve.append([day, round(v, 2)])
        expo.append(1 - cash / v if v > 0 else 0)
    if not curve:
        return None
    s = _curve_stats(curve, start_cash)
    s.update(taken=taken, skipped=skipped, exposure_pct=round(statistics.fmean(expo) * 100, 1), curve=curve)
    return s


def benchmarks(data, syms, calendar, start_cash=100_000.0, extra=("SPY", "QQQ")):
    """同期基准：①这批股票等权持有（每天按当天有数据的股票平均涨跌）②SPY ③QQQ，都是一直拿着。"""
    closes = {s: {c[0]: c[4] for c in cs} for s, cs in data.items()}
    out = {}
    v, prev, curve = start_cash, None, []
    for day in calendar:
        if prev is not None:
            rs = [closes[s][day] / closes[s][prev] - 1 for s in syms if day in closes[s] and prev in closes[s]]
            if rs:
                v *= 1 + statistics.fmean(rs)
        curve.append([day, round(v, 2)]); prev = day
    if curve:
        out["equal"] = dict(_curve_stats(curve, start_cash), name="平均持有这些股票", curve=curve)
    for b in extra:
        cb = closes.get(b)
        if not cb:
            continue
        days = [d for d in calendar if d in cb]
        if len(days) < 2:
            continue
        p0 = cb[days[0]]
        curve = [[d, round(start_cash * cb[d] / p0, 2)] for d in days]
        out[b] = dict(_curve_stats(curve, start_cash), name=f"一直拿着 {b}", curve=curve)
    return out


def verdict_account(acc, bench):
    """账户层面：和"平均持有这些股票"、SPY 比。"""
    if not acc or acc.get("cagr_pct") is None:
        return None, "账户模拟没有结果"
    eq, spy = bench.get("equal", {}), bench.get("SPY", {})
    a, d = acc["cagr_pct"], acc["maxdd_pct"]
    parts = [f"账户模拟（最多同时 {acc['slots']} 只）年化 {a:+.1f}%、最大回撤 {d:.1f}%"]
    beat = True
    for b in (eq, spy):
        if b.get("cagr_pct") is None:
            continue
        parts.append(f"{b['name']}：年化 {b['cagr_pct']:+.1f}%、最大回撤 {b['maxdd_pct']:.1f}%")
        better_ret = a >= b["cagr_pct"]
        safer = d > b["maxdd_pct"] * 0.5 and a >= b["cagr_pct"] * 0.8     # 回撤不到一半、收益差不多
        if not (better_ret or safer):
            beat = False
    return beat, "；".join(parts) + (" → 跑赢了直接持有" if beat else " → 不如直接持有")
