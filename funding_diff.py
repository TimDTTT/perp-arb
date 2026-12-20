"""
跨所资金费差：两个交易所的资金费率换算成"每天多少 bps"后比较。

做法：在资金费率高的交易所做空、低的交易所做多，价格涨跌两边抵消，赚两边资金费的差。
这个模块只负责"看"：拉历史结算记录、算出每个币持续可收多少、多久能回本，不开仓。

费率为正：多头付钱给空头。这笔仓位每次结算收到 = 空头那边的费率 − 多头那边的费率（乘以每腿金额）。
"""
import random

import collector

DAY = 86_400_000


def _okx_page(sym, limit, after=None):
    url = (f"{collector.OKX_REST}/api/v5/public/funding-rate-history"
           f"?instId={collector.okx_inst(sym)}&limit={limit}" + (f"&after={after}" if after else ""))
    return [(int(x["fundingTime"]), float(x.get("realizedRate") or x["fundingRate"]))
            for x in collector.http_json(url)["data"]]


def _bg_page(sym, limit, page):
    url = (f"{collector.BG_REST}/api/v2/mix/market/history-fund-rate"
           f"?symbol={collector.bg_inst(sym)}&productType=USDT-FUTURES&pageSize={limit}&pageNo={page}")
    return [(int(x["fundingTime"]), float(x["fundingRate"])) for x in collector.http_json(url)["data"]]


def fetch_history(sym, limit=100, days=7):
    """
    最近 days 天的实际结算记录：{"okx": [(结算时间ms, 费率)], "bitget": [...]}，按时间从早到晚。
    每次最多返回 100 条，1 小时结算的币不够 7 天，就再往前翻一页。拉不到的一边为 None。
    """
    out = {}
    for v, first, more in (("okx", lambda: _okx_page(sym, limit), lambda rec: _okx_page(sym, limit, rec[0][0])),
                           ("bitget", lambda: _bg_page(sym, limit, 1), lambda rec: _bg_page(sym, limit, 2))):
        try:
            rec = sorted(first())
        except Exception:
            out[v] = None
            continue
        if len(rec) >= limit and rec[-1][0] - rec[0][0] < days * DAY:
            try:
                rec = sorted(set(rec) | set(more(rec)))
            except Exception:
                pass                                   # 第二页拉不到就用第一页
        out[v] = rec
    return out


def _interval_h(cur_interval, hist):
    """结算周期（小时）：优先用交易所给的，没有就从最近两次结算的间隔推算，再没有按 8 小时。"""
    try:
        v = float(cur_interval)
        if v > 0:
            return v
    except (TypeError, ValueError):
        pass
    if hist and len(hist) >= 2:
        return max(0.25, (hist[-1][0] - hist[-2][0]) / 3.6e6)
    return 8.0


def compute(sym, cur, hist, now, fee_rt_bps, spread_cost_bps, leverage=2, hold_days=7):
    """
    cur:  {"okx": (费率, 下次结算ms, 周期h) 或 None, "bitget": ...}  当前（预测）费率
    hist: fetch_history 的结果
    spread_cost_bps: 开仓 + 平仓两次吃两边买卖价差的成本（bps）
    返回一行给网页的数据。所有"每天"的数都是 bps / 天（相对每腿金额）。
    """
    row = dict(symbol=sym)
    hist = hist or {}
    daily = {}
    for v in ("okx", "bitget"):
        c = cur.get(v)
        h = hist.get(v)
        if c is None:
            row[v] = None
            continue
        ih = _interval_h(c[2], h)
        daily[v] = c[0] / ih * 24 * 1e4
        row[v] = dict(rate_bps=round(c[0] * 1e4, 4), interval_h=round(ih, 2), next_ms=c[1] or None,
                      daily_bps=round(daily[v], 2))
    if len(daily) < 2:
        row.update(direction=None, now_daily_bps=None)
        return row

    # 方向：空每天费率高的那边
    s = 1 if daily["okx"] >= daily["bitget"] else -1          # +1 = 空 OKX 多 Bitget
    row["direction"] = "空OKX 多Bitget" if s > 0 else "空Bitget 多OKX"
    row["now_daily_bps"] = round(abs(daily["okx"] - daily["bitget"]), 2)

    # 历史：按当前方向，过去每段时间实际能收多少
    ho, hb = hist.get("okx"), hist.get("bitget")
    events = []
    if ho and hb:
        events = [(t, s * r) for t, r in ho] + [(t, -s * r) for t, r in hb]
        covered = max(ho[0][0], hb[0][0])        # 两边都有记录的最早时间
    for name, days in (("d1", 1), ("d3", 3), ("d7", 7)):
        if not events:
            row[name] = None
            continue
        start = max(now - days * DAY, covered)
        span = (now - start) / DAY
        if span < days * 0.5:                    # 记录覆盖不到一半，不算
            row[name] = None
            continue
        row[name] = round(sum(r for t, r in events if start < t <= now) * 1e4 / span, 2)
    # 稳定性：过去 7 个 24 小时里，有几天按这个方向是净收钱的
    good = total = 0
    for k in range(7):
        a, b = now - (k + 1) * DAY, now - k * DAY
        if not events or a < covered:
            break
        total += 1
        good += sum(r for t, r in events if a < t <= b) > 0
    row["stable"] = [good, total] if total else None

    cost = fee_rt_bps + spread_cost_bps
    row["cost_bps"] = round(cost, 2)
    ref = row["d3"] if row["d3"] is not None else None
    row["breakeven_days"] = round(cost / ref, 1) if ref and ref > 0 else None
    # 持有 hold_days 天、扣掉一次进出成本后的年化（2 倍杠杆：保证金 = 2 × 每腿金额 / 杠杆）
    if ref is not None:
        net_daily = ref - cost / hold_days
        row["apr_pct"] = round(net_daily / 1e4 * 365 * leverage / 2 * 100, 1)
    else:
        row["apr_pct"] = None
    return row


def is_candidate(r):
    """候选：近 3 天和近 7 天都在收钱、7 天里最多 1 天净付钱（至少有 3 天记录）、预估年化 ≥ 10%。"""
    st = r.get("stable")
    return bool(r.get("d3") is not None and r["d3"] > 0 and r.get("d7") is not None and r["d7"] > 0
                and st and st[1] >= 3 and st[0] >= st[1] - 1
                and r.get("apr_pct") is not None and r["apr_pct"] >= 10)


def demo_history(sym, now, rng=None):
    """演示模式用的假历史：每个币一个随机的长期费率差，加噪声。"""
    rng = rng or random.Random(hash(sym) & 0xffff)
    base_o = rng.gauss(0.0001, 0.00012)
    base_b = base_o + rng.gauss(0, 0.00015)
    ih_o, ih_b = rng.choice([8, 8, 4]), rng.choice([8, 8, 4, 1])
    out = {}
    for v, base, ih in (("okx", base_o, ih_o), ("bitget", base_b, ih_b)):
        step = int(ih * 3.6e6)
        last = now // step * step
        n = min(100, int(7 * 24 / ih) + 1)
        out[v] = [(last - k * step, round(base + rng.gauss(0, 0.00006), 6)) for k in range(n)][::-1]
    cur = {v: (out[v][-1][1], (now // int(ih * 3.6e6) + 1) * int(ih * 3.6e6), ih)
           for v, ih in (("okx", ih_o), ("bitget", ih_b))}
    return out, cur
