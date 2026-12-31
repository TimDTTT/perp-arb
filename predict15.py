"""
BTC 15 分钟 / 1 小时涨跌预测 —— 模拟盘（只模拟，不下单）。两种场次各记各的账。

两种场次的输赢都只认官方公布的结果：结束后先放进"等官方结果"，官方公布了才记账，不用 Bitget 价格代替。
  模型的输入仍然是 Bitget 价格，它和官方价格可能差一点，所以会同时记下 Bitget 判的结果，用来统计两边有几场不一致。
1 小时场次的入场窗口按比例放大（剩 8～48 分钟），并且官方结束时间对不上就不交易。

市场规则（Polymarket / Predict.fun 这类"BTC 15 分钟涨跌"市场都一样）：
  每 15 分钟一场（按 UTC 整 15 分对齐）。结束时价格 ≥ 开始时价格 → "涨"赢，否则"跌"赢。
  买"涨"的价格就是市场认为上涨的概率，比如 0.62 美元一份，赢了拿 1 美元，输了归零。

模型：把 BTC 每分钟的涨跌看成随机游走，用最近 240 根 1 分钟 K 线估计波动率，
  P(涨) = Φ( ln(现价 / 开场价) / (每分钟波动率 × √剩余分钟) )
  也就是"按现在领先多少、还剩多久、平时波动多大，最后收在开场价上方的概率"。

能不能赚钱只取决于一件事：模型算出的概率，和市场卖给你的价格比，谁更准。
  所以这里做两件事：
  1. 校准检验：用 Bitget 最近两周的 1 分钟 K 线，看模型说"70%"的时候，实际是不是 70% 会涨。
  2. 模拟交易：实时读 Polymarket 上这场的买入价（公开数据，不需要账号）。模型概率比买入价高出
     min_edge 以上才买，持有到结算，扣手续费。拿不到市场价格就不交易，只显示模型。
"""
import json
import math
import statistics
import time
from datetime import datetime

import collector

M = 60_000
ROUND = 15 * M
HOUR = 60 * M


def phi(x):
    return 0.5 * (1 + math.erf(x / math.sqrt(2)))


def sigma_1m(closes):
    r = [math.log(b / a) for a, b in zip(closes, closes[1:]) if a > 0 and b > 0]
    return statistics.pstdev(r) if len(r) >= 30 else None


def prob_up(p_start, p_now, sig, mins_left):
    if mins_left <= 0:
        return 1.0 if p_now >= p_start else 0.0
    if not sig or sig <= 0:
        return 0.5
    return phi(math.log(p_now / p_start) / (sig * math.sqrt(mins_left)))


# ---------------------------------------------------------------- 数据
def fetch_1m_recent():
    d = collector.http_json(f"{collector.BG_REST}/api/v2/mix/market/candles?symbol=BTCUSDT"
                            "&productType=USDT-FUTURES&granularity=1m&limit=300")["data"]
    return sorted((int(c[0]), float(c[1]), float(c[4])) for c in d)


def fetch_1m_history(days=14, cache=None):
    """[(开盘时间ms, 开, 收)]，最近 days 天，只要走完的。"""
    now = int(time.time() * 1000)
    have = {c[0]: tuple(c) for c in (cache or [])}
    start_need = now - days * 86_400_000
    if have:
        start_need = max(start_need, max(have) - 5 * M)
    end = now
    base = f"{collector.BG_REST}/api/v2/mix/market/history-candles?symbol=BTCUSDT&productType=USDT-FUTURES&granularity=1m"
    while end > start_need:
        st = max(start_need, end - 200 * M)
        d = collector.http_json(f"{base}&startTime={st}&endTime={end}&limit=200")["data"] or []
        for c in d:
            have[int(c[0])] = (int(c[0]), float(c[1]), float(c[4]))
        end = st
        time.sleep(0.1)
    return [c for t, c in sorted(have.items()) if t >= now - days * 86_400_000 and t + M <= now]


def _js(x):
    return json.loads(x) if isinstance(x, str) else x


def _iso_ms(s):
    return int(datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp() * 1000)


def event(rs, mins):
    """这一场的官方信息（公开数据，不需要账号）。没有这一场返回 None。
    end 是官方结束时间；result 只有官方公布了才有（"涨"/"跌"）；rule/source 是官方规则原文和价格来源。"""
    slug = f"btc-updown-{ {5: '5m', 15: '15m', 60: '1h'}[mins] }-{rs // 1000}"
    ev = collector.http_json(f"https://gamma-api.polymarket.com/events?slug={slug}", 10)
    if not ev:
        return None
    mk = ev[0]["markets"][0]
    names = [n.lower() for n in _js(mk["outcomes"])]
    end = mk.get("endDate") or ev[0].get("endDate")
    result = None
    if mk.get("closed") and mk.get("outcomePrices"):
        px = dict(zip(names, (float(x) for x in _js(mk["outcomePrices"]))))
        if px.get("up", 0) >= 0.99 and px.get("down", 1) <= 0.01:
            result = "涨"
        elif px.get("down", 0) >= 0.99 and px.get("up", 1) <= 0.01:
            result = "跌"
    try:
        ptb = float((_js(ev[0].get("eventMetadata")) or {}).get("priceToBeat"))      # 官方开场价，场次结束后才公布
    except (TypeError, ValueError, AttributeError):
        ptb = None
    return dict(slug=slug, ptb=ptb, title=ev[0].get("title"), end=_iso_ms(end) if end else None, result=result,
                tokens=dict(zip(names, _js(mk["clobTokenIds"]))),
                rule=(mk.get("description") or ev[0].get("description") or "")[:3000],
                source=mk.get("resolutionSource") or ev[0].get("resolutionSource") or "")


def market(rs, ev, mins, need=None):
    """这一场的买入价：{"up": (价格, 可买数量), "down": (...), "slug": ...}；有一边没卖单返回 None。"""
    if mins == 60 and ev["end"] != rs + HOUR:
        raise RuntimeError(f"官方结束时间对不上（{ev['title']}，{ev['end']}），不交易")
    out = {"slug": ev["slug"]}
    for side in ((need,) if need else ("up", "down")):      # need：只要这一边的卖价（另一边没人卖也不影响）
        book = collector.http_json(f"https://clob.polymarket.com/book?token_id={ev['tokens'][side]}", 10)
        asks = [(float(a["price"]), float(a["size"])) for a in book.get("asks", [])]
        if not asks:
            return None
        p = min(a[0] for a in asks)
        out[side] = (p, sum(s for q, s in asks if q == p))
    return out


def quotes(ev, side):
    """这一边现在的最高买价和最低卖价：{"bid": (价格, 数量) 或 None, "ask": (...) 或 None}。"""
    book = collector.http_json(f"https://clob.polymarket.com/book?token_id={ev['tokens'][side]}", 10)
    out = {}
    for k, pick in (("bid", max), ("ask", min)):
        rows = [(float(a["price"]), float(a["size"])) for a in book.get(k + "s", [])]
        px = pick(r[0] for r in rows) if rows else None
        out[k] = (px, sum(s for q, s in rows if q == px)) if rows else None
    return out


# ---------------------------------------------------------------- 校准检验（历史）
def calibrate(candles, lookback=240, mins=15):
    """对每一场、第 1 分钟到倒数第 2 分钟的模型概率，统计"说 x% 的时候实际涨了多少"。"""
    ROUND = mins * M
    idx = {c[0]: i for i, c in enumerate(candles)}
    closes = [c[2] for c in candles]
    buckets = [[0, 0, 0.0] for _ in range(10)]   # [次数, 实际涨的次数, 概率合计]
    brier, base, n, rounds = 0.0, 0.0, 0, 0
    by_min = {}
    t0 = (candles[0][0] // ROUND + 1) * ROUND if candles else 0
    for rs in range(t0, candles[-1][0] - ROUND + 2 * M if candles else 0, ROUND):
        i0, i_end = idx.get(rs), idx.get(rs + ROUND - M)
        if i0 is None or i_end is None or i0 < lookback:
            continue
        p_start = candles[i0][1]
        up = candles[i_end][2] >= p_start
        rounds += 1
        for k in range(1, mins - 1):
            ik = idx.get(rs + (k - 1) * M)
            if ik is None:
                continue
            sig = sigma_1m(closes[ik - lookback:ik + 1])
            p = prob_up(p_start, closes[ik], sig, mins - k)
            b = min(9, int(p * 10))
            buckets[b][0] += 1; buckets[b][1] += up; buckets[b][2] += p
            brier += (p - up) ** 2; base += 0.25; n += 1
            m = by_min.setdefault(k, [0, 0.0])
            m[0] += 1; m[1] += (p - up) ** 2
    cal = [dict(lo=k * 10, hi=k * 10 + 10, n=b[0], pred=round(b[2] / b[0] * 100, 1) if b[0] else None,
                actual=round(b[1] / b[0] * 100, 1) if b[0] else None) for k, b in enumerate(buckets)]
    return dict(rounds=rounds, samples=n, brier=round(brier / n, 4) if n else None, brier_coin=0.25,
                calibration=cal, by_minute=[[k, round(v[1] / v[0], 4)] for k, v in sorted(by_min.items())],
                from_t=candles[0][0] if candles else None, to_t=candles[-1][0] if candles else None)


# ---------------------------------------------------------------- 模拟盘
def new_book(cash=2000.0):
    return dict(cash=cash, start_cash=cash, trades=[], open=None, curve=[], start_t=None, last_round=None)


def maybe_enter(b, now, rs, p_start, p_now, prob, mkt, cfg, ROUND=ROUND):
    """mkt: market() 的结果。满足条件就按卖一价买入。返回是否买了。"""
    if b["open"] or b["last_round"] == rs or not mkt:
        return False
    left = (rs + ROUND - now) / M
    if not (cfg["min_left"] <= left <= cfg["max_left"]):
        return False
    best = None
    for side, p_model in (("up", prob), ("down", 1 - prob)):
        price, size = mkt[side]
        edge = p_model - price
        if 0.02 <= price <= 0.98 and edge >= cfg["min_edge"] and (best is None or edge > best[2]):
            best = (side, price, edge, size, p_model)
    if not best:
        return False
    side, price, edge, size, p_model = best
    stake = min(cfg["stake"], b["cash"])
    fee = stake * cfg["fee_pct"] / 100
    shares = (stake - fee) / price
    if stake <= 0 or shares > size:          # 卖一档的量不够就不买
        return False
    b["cash"] -= stake
    b["open"] = dict(round=rs, t=now, side=side, price=price, shares=round(shares, 4), stake=stake, fee=round(fee, 4),
                     p_model=round(p_model, 4), edge=round(edge, 4), p_start=p_start, p_entry=p_now,
                     left=round(left, 1), slug=mkt.get("slug"))
    b["last_round"] = rs
    if b["start_t"] is None:
        b["start_t"] = now
    return True


def enter_reverse(rb, o, mkt, cfg):
    """反向账本：主账本买入的同一时刻，按当时的卖一价买相反的一边。其他都一样，单独记账。"""
    side = "down" if o["side"] == "up" else "up"
    price, size = mkt[side]
    stake = min(cfg["stake"], rb["cash"])
    fee = stake * cfg["fee_pct"] / 100
    if rb["open"] or stake <= 0 or not 0.02 <= price <= 0.98 or (stake - fee) / price > size:
        return False
    rb["cash"] -= stake
    rb["open"] = dict(o, side=side, price=price, shares=round((stake - fee) / price, 4), stake=stake, fee=round(fee, 4),
                      p_model=round(1 - o["p_model"], 4), edge=round(1 - o["p_model"] - price, 4))
    rb["last_round"] = o["round"]
    if rb["start_t"] is None:
        rb["start_t"] = o["t"]
    return True


def compare(b, rb, mins):
    """正向和反向的直接对比：只算两边都买了、都已按官方结果结算的同一批场次，逐场对齐。"""
    f = {t["round"]: t for t in b["trades"] if t.get("src") == "官方"}
    pairs = sorted(((f[t["round"]], t) for t in rb["trades"] if t.get("src") == "官方" and t["round"] in f), key=lambda x: x[0]["round"])
    def side(k):
        ts = [x[k] for x in pairs]
        return dict(pnl=round(sum(t["pnl"] for t in ts), 2), wins=sum(t["win"] for t in ts),
                    avg_price=round(statistics.fmean(t["price"] for t in ts), 3) if ts else None)
    cf = cr = 0.0
    curve = [[pairs[0][0]["round"], 0.0, 0.0]] if pairs else []
    for a, r in pairs:
        cf += a["pnl"]; cr += r["pnl"]
        curve.append([a["round"] + mins * M, round(cf, 2), round(cr, 2)])
    start = min([t["round"] for t in [*rb["trades"], *rb.get("waiting", []), *([rb["open"]] if rb["open"] else [])]], default=None)
    return dict(n=len(pairs), fwd=side(0), rev=side(1), curve=curve[-3000:], since=start,
                before=sum(start is None or r < start for r in f), waiting=len(rb.get("waiting", [])) + bool(rb["open"]),
                rows=[[a["round"], a["result"], a["side"], a["price"], a["pnl"], r["side"], r["price"], r["pnl"]] for a, r in pairs[-60:][::-1]])


def close_round(b, now, length, by_t):
    """时间到了：把持仓移到"等官方结果"，顺便记下 Bitget 的结束价和它判的结果（只用来对比）。返回是否有变化。"""
    changed = False
    if b["open"] and now >= b["open"]["round"] + length:
        b.setdefault("waiting", []).append(b["open"]); b["open"] = None
        changed = True
    for o in b.get("waiting", []):
        last = by_t.get(o["round"] + length - M)
        if o.get("p_end") is None and last and now >= o["round"] + length + 30_000:
            o["p_end"], o["bg"] = last[2], "涨" if last[2] >= o.get("bg_start", o["p_start"]) else "跌"
            changed = True
    return changed


def unverified(b, snaps):
    """还没有用官方结果核对的场次，包括改版之前按 Bitget 判的旧记录。"""
    return {t["round"] for t in b.get("waiting", [])} | {t["round"] for t in b["trades"] if t.get("src") != "官方"} \
        | {x["round"] for x in snaps if x.get("src") != "官方"}


def apply_official(b, snaps, rs, result, now):
    """官方公布了 rs 这一场：等结果的记账，按 Bitget 判过的旧记录改正。"""
    def mark(o):
        win = (o["side"] == "up") == (result == "涨")
        o.update(result=result, win=win, pnl=round((o["shares"] if win else 0.0) - o["stake"], 4), src="官方")
    for t in b["trades"]:
        if t["round"] == rs and t.get("src") != "官方":
            old = t["pnl"]
            t.setdefault("bg", t["result"]); mark(t)
            b["cash"] += t["pnl"] - old
    for o in [o for o in b.get("waiting", []) if o["round"] == rs]:
        mark(o); o["settled"] = now
        b["cash"] += o["pnl"] + o["stake"]
        b["waiting"].remove(o); b["trades"].append(o)
    b["trades"] = b["trades"][-50_000:]
    cash, b["curve"] = b["start_cash"], []
    for t in b["trades"]:
        cash += t["pnl"]; b["curve"].append([t["settled"], round(cash, 2)])
    for x in snaps:
        if x["round"] == rs and x.get("src") != "官方":
            if x.get("result"):
                x.setdefault("bg", x["result"])
            x.update(result=result, src="官方")


def check_stats(b, snaps):
    """官方和 Bitget 有几场判得不一样；以及"便宜 20 个点以上"的交易按官方算是赚是亏。"""
    pair = {x["round"]: (x["bg"], x["result"]) for x in [*snaps, *b["trades"]] if x.get("src") == "官方" and x.get("bg")}
    big = [t for t in b["trades"] if t.get("src") == "官方" and t["edge"] >= 0.2]
    return dict(n=len(pair), diff=sum(p != q for p, q in pair.values()), todo=len(unverified(b, snaps)),
                old=sum(t.get("src") != "官方" for t in b["trades"]), waiting=len(b.get("waiting", [])),
                big=len(big), big_pnl=round(sum(t["pnl"] for t in big), 2),
                big_diff=sum(bool(t.get("bg")) and t["bg"] != t["result"] for t in big))


def settle(b, rs, p_start, p_end, now):
    o = b["open"]
    if not o or o["round"] != rs:
        return False
    up = p_end >= p_start
    win = (o["side"] == "up") == up
    payout = o["shares"] if win else 0.0
    b["cash"] += payout
    o.update(p_end=p_end, result="涨" if up else "跌", win=win, pnl=round(payout - o["stake"], 4), settled=now)
    b["trades"].append(o); b["trades"] = b["trades"][-5000:]
    b["open"] = None
    b["curve"].append([now, round(b["cash"], 2)])
    return True


def book_stats(b):
    tr = b["trades"]
    if not tr:
        return dict(n=0, cash=round(b["cash"], 2))
    w = [t for t in tr if t["win"]]
    l = [t for t in tr if not t["win"]]
    exp_wins = sum(t["p_model"] for t in tr)
    return dict(n=len(tr), win=round(len(w) / len(tr), 3), cash=round(b["cash"], 2),
                pnl=round(b["cash"] + (b["open"]["stake"] if b["open"] else 0) + sum(o["stake"] for o in b.get("waiting", [])) - b["start_cash"], 2),
                avg_win=round(statistics.fmean(t["pnl"] for t in w), 2) if w else None,
                avg_loss=round(statistics.fmean(t["pnl"] for t in l), 2) if l else None,
                avg_price=round(statistics.fmean(t["price"] for t in tr), 3),
                model_expected_win=round(exp_wins / len(tr), 3),
                fees=round(sum(t["fee"] for t in tr), 2),
                days=round((tr[-1]["settled"] - b["start_t"]) / 86_400_000, 2) if b["start_t"] else 0)


# ---------------------------------------------------------------- 演示
def demo_candles(n=14 * 1440, seed=5):
    import random
    rng = random.Random(seed)
    t_end = int(time.time() * 1000) // M * M - M
    p, out = 90000.0, []
    for k in range(n, 0, -1):
        o = p; p *= math.exp(rng.gauss(0, 0.0007))
        out.append((t_end - k * M, o, p))
    return out


# ---------------------------------------------------------------- 实盘记录：模型 vs 市场（真正的检验）
def snapshot_stats(snaps):
    """snaps: [{round,k,prob,up,down,result}]（已结算的）。比较模型概率和市场价格谁更准。"""
    done = [x for x in snaps if x.get("src") == "官方" and x.get("up") is not None]
    if not done:
        return dict(n=0)
    bm = statistics.fmean((x["prob"] - (x["result"] == "涨")) ** 2 for x in done)
    # 市场概率：用"涨"的买入价和"跌"的买入价折算成中间价
    mk = [min(1, max(0, (x["up"] + 1 - x["down"]) / 2)) for x in done]
    bk = statistics.fmean((m - (x["result"] == "涨")) ** 2 for m, x in zip(mk, done))
    return dict(n=len(done), rounds=len({x["round"] for x in done}), brier_model=round(bm, 4), brier_market=round(bk, 4),
                avg_spread=round(statistics.fmean(x["up"] + x["down"] - 1 for x in done), 4))


def demo_run(candles, cfg, seed=9, mins=15, rev=None):
    """演示：拿假行情，假装市场价格 = 模型概率加一点噪声，跑一遍模拟盘。"""
    import random
    rng, ROUND = random.Random(seed), mins * M
    b = new_book(cfg["start_cash"])
    closes = [c[2] for c in candles]
    idx = {c[0]: i for i, c in enumerate(candles)}
    snaps = []
    t0 = (candles[300][0] // ROUND + 1) * ROUND
    for rs in range(t0, candles[-1][0] - ROUND, ROUND):
        i0 = idx.get(rs)
        if i0 is None:
            continue
        p_start = candles[i0][1]
        for k in range(1, mins):
            ik = idx.get(rs + (k - 1) * M)
            if ik is None:
                continue
            now = rs + k * M
            prob = prob_up(p_start, closes[ik], sigma_1m(closes[ik - 240:ik + 1]), mins - k)
            m = min(0.97, max(0.03, prob + rng.gauss(0, 0.06)))
            mkt = {"up": (round(m + 0.01, 2), 500), "down": (round(1 - m + 0.01, 2), 500), "slug": "demo"}
            if k in (mins // 3, mins * 2 // 3):
                snaps.append(dict(round=rs, k=k, prob=round(prob, 4), up=mkt["up"][0], down=mkt["down"][0], result=None))
            if maybe_enter(b, now, rs, p_start, closes[ik], prob, mkt, cfg, ROUND) and rev is not None:
                enter_reverse(rev, b["open"], mkt, cfg)
        p_end = closes[idx[rs + ROUND - M]]
        for x in snaps:
            if x["round"] == rs:
                x["result"] = "涨" if p_end >= p_start else "跌"
        settle(b, rs, p_start, p_end, rs + ROUND)
        if rev is not None:
            settle(rev, rs, p_start, p_end, rs + ROUND)
    for x in [*snaps, *b["trades"], *(rev["trades"] if rev else [])]:
        x["src"] = "官方"
    return b, snaps
