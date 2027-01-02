"""
涨跌跟随 —— 模拟盘（只模拟，不下单）。5 分钟、15 分钟、1 小时各一个账本。

规则（开跑前定死，不调）：
  一场之内，BTC 比开场价涨或跌超过门槛，就买同方向的票，持有到这一场结束，按官方公布的结果记账。
  门槛 = 这种周期平时的平均涨跌幅（币安 BTC 2026 年 9～11 月实测）：5 分钟 0.083%，15 分钟 0.140%，1 小时 0.282%。
  每场最多一笔，每笔 50 U，手续费按 1.5% 估算。票价超过 0.98、卖一档的量不够、离结束不到半分钟，都不买。
票价读 Polymarket 公开盘口的真实卖价（Gate 的事件合约没有公开数据接口；两边玩法和判输赢的方式相同）。
"""
import predict15 as p

TH = {5: 0.00083, 15: 0.00140, 60: 0.00282}
STAKE, FEE_PCT, START = 50.0, 1.5, 2000.0     # FEE_PCT：早期按 1.5% 估算，只在算旧记录的保本线时用
FEE_RATE = {5: 0.05, 15: 0.05, 60: 0.01}        # Polymarket 官方费率：手续费 = 份数 × 费率 × 价格 × (1 − 价格)
LIVE_STAKE, LIVE_STOP = 5.0, 10.0


def signal(b, now, rs, L, p_start, p_now, th):
    """这一刻该不该买：返回 "up" / "down" / None。"""
    if b["open"] or b["last_round"] == rs or rs + L - now < 30_000:
        return None
    move = p_now / p_start - 1
    return ("up" if move > 0 else "down") if abs(move) >= th else None


def clean_cfg(d):
    """页面上能改的设置：哪些周期开着、每笔金额、24 小时亏损上限（0 = 不限）。"""
    d = d if isinstance(d, dict) else {}
    on = d.get("on") if isinstance(d.get("on"), dict) else {}
    num = lambda v, lo, hi, dv: min(hi, max(lo, float(v))) if isinstance(v, (int, float)) and not isinstance(v, bool) and v == v else dv
    lv = d.get("live") if isinstance(d.get("live"), dict) else {}
    lon = lv.get("periods") if isinstance(lv.get("periods"), dict) else {}
    lst = lv.get("stakes") if isinstance(lv.get("stakes"), dict) else {}      # 每个周期各自的实盘金额；旧设置只有一个 stake，三个周期都用它
    return dict(on={str(m): bool(on.get(str(m), True)) for m in TH}, stake=round(num(d.get("stake"), 1, 500, STAKE), 2),
                day_stop=round(num(d.get("day_stop"), 0, 100000, 0), 2),
                # 实盘：默认关；每笔 1～50 U；24 小时亏损上限必须有（1～1000 U）
                live=dict(on=lv.get("on") is True, periods={str(m): bool(lon.get(str(m), False)) for m in TH},
                          stakes={str(m): round(num(lst.get(str(m), lv.get("stake")), 1, 50, LIVE_STAKE), 2) for m in TH}, day_stop=round(num(lv.get("day_stop"), 1, 1000, LIVE_STOP), 2)))


def lost_24h(b, now):
    """最近 24 小时已结算的净亏损（赚的算 0）。"""
    return max(0.0, -sum(t["pnl"] for t in b["trades"] if t.get("settled", 0) > now - 86_400_000))


def live_ready(lb, now, rs, lv, mins):
    """这一场实盘该不该买：None 表示可以，否则是不买的原因（"" = 没开，不用记）。"""
    if not lv["on"] or not lv["periods"][str(mins)]:
        return ""
    if lb["open"] or lb["last_round"] == rs:
        return ""
    if lost_24h(lb, now) >= lv["day_stop"]:
        return "24 小时亏损到上限"
    return None


def live_open(lb, now, rs, L, side, p_start, p_now, slug, fill):
    """实盘成交后记账：stake 是实际花掉的钱（含手续费），shares 是实际到手的份数。"""
    lb["open"] = dict(round=rs, t=now, side=side, price=fill["price"], shares=fill["shares"], stake=fill["spent"], fee=0.0,
                      p_model=fill["price"], edge=0.0, p_start=p_start, p_entry=p_now, bg_start=p_start, px="bitget", slug=slug,
                      order_id=fill.get("order_id"), asset=fill.get("asset"), move=round((p_now / p_start - 1) * 100, 4), k=round((now - rs) / p.M, 1),
                      left=round((rs + L - now) / p.M, 1))
    lb["last_round"] = rs
    if lb["start_t"] is None:
        lb["start_t"] = now


def to_claim(lb, now):
    """赢了、还没领回余额、该再试一次的实盘记录（每笔最多试 12 次，间隔 2 分钟）。"""
    return [t for t in lb["trades"][-200:] if t.get("win") and t.get("asset") and not t.get("claimed")
            and t.get("claim_n", 0) < 12 and now - t.get("claim_t", 0) >= 120_000]


def enter(b, now, rs, L, side, p_start, p_now, mkt, stake=STAKE, fee_rate=None):
    """按卖一价买入。买不了就返回原因，买了返回 None。"""
    price, size = mkt[side]
    stake = min(stake, b["cash"])
    # 手续费占投入的比例 = 费率 × (1 − 价格)；没给费率时按早期的 1.5% 估算
    fee = stake * (fee_rate * (1 - price) if fee_rate is not None else FEE_PCT / 100)
    if stake <= 0:
        return "模拟资金用完了"
    if not 0.02 <= price <= 0.98:
        return "票价超过 0.98"
    if (stake - fee) / price > size:
        return "卖一档的量不够"
    b["cash"] -= stake
    b["open"] = dict(round=rs, t=now, side=side, price=price, shares=round((stake - fee) / price, 4), stake=stake, fee=round(fee, 4),
                     p_model=price, edge=0.0, p_start=p_start, p_entry=p_now, bg_start=p_start, px="bitget", slug=mkt.get("slug"),
                     move=round((p_now / p_start - 1) * 100, 4), k=round((now - rs) / p.M, 1), left=round((rs + L - now) / p.M, 1))
    b["last_round"] = rs
    if b["start_t"] is None:
        b["start_t"] = now
    return None


# ---------------------------------------------------------------- B 版（只模拟）：门槛低 10%，和现在的做法并排比较
ALT = 0.9


def alt_summary(ab, b):
    """B 版的结果，以及从 B 版开始记账那一场起，现在的做法的结果。"""
    s = summary(ab)
    ts = [t for t in ab["trades"] if t.get("src") == "官方"]
    first = min((t["round"] for t in ts), default=None)
    same = [t for t in b["trades"] if first is not None and t["round"] >= first and t.get("src") == "官方"]
    return dict(n=s["n"], wins=s["wins"], pnl=s["pnl"], breakeven=s["breakeven"], waiting=s["waiting"], curve=s["curve"], bands=s["bands"],
                base_n=len(same), base_wins=sum(t["win"] for t in same), base_pnl=round(sum(t["pnl"] for t in same), 2))


# ---------------------------------------------------------------- 反手版（只模拟，用来和"不反手"对比）
FLIP_MINS = ()                                                   # 反手版已停用（5 分钟实测 171 笔，比不反手少赚）；代码留着备查


def flip_follow(fb, o):
    """主账本买了一笔：反手账本照样买一笔（同样的价格和份数）。"""
    if fb["open"] or fb["last_round"] == o["round"]:
        return
    fb["open"] = dict(o, flips=0, first_side=o["side"])
    fb["cash"] -= o["stake"]
    fb["last_round"] = o["round"]
    if fb["start_t"] is None:
        fb["start_t"] = o["t"]


def need_flip(o, now, L, p_start, p_now):
    """持仓方向已经错了（买涨却跌回开场价以下 / 买跌却涨回开场价以上），而且离结束还有 30 秒以上。"""
    if not o or now >= o["round"] + L - 30_000:
        return False
    return p_now < p_start if o["side"] == "up" else p_now > p_start


def flip(o, now, bid, ask, fee_rate):
    """按买一价卖掉手里的票，用卖回来的钱按卖一价买反方向。做不了返回原因，做了返回 None。"""
    if not bid or not ask:
        return "没有对手单"
    (bp, bs), (ap, as_) = bid, ask
    if o["shares"] > bs:
        return "买一档的量不够卖"
    if ap > 0.98:
        return "反方向票价超过 0.98"
    got = o["shares"] * bp * (1 - fee_rate * (1 - bp))             # 卖出也收手续费
    shares = got * (1 - fee_rate * (1 - ap)) / ap
    if shares > as_:
        return "卖一档的量不够买"
    o.setdefault("log", []).append([now, o["side"], bp, ap])
    o.update(side="down" if o["side"] == "up" else "up", shares=round(shares, 4), price=ap, flips=o["flips"] + 1)
    return None


def same_rounds(lb, b):
    """实盘买到的这些场次，模拟盘的结果：用来看实盘比模拟差在哪（胜率还是买入价）。"""
    rounds = {t["round"] for t in lb["trades"] if t.get("src") == "官方"}
    same = [t for t in b["trades"] if t["round"] in rounds and t.get("src") == "官方"]
    n = len(same)
    return dict(n=n, wins=sum(t["win"] for t in same), breakeven=round(sum(t["stake"] / t["shares"] for t in same) / n, 3) if n else None)


def flip_summary(fb, b):
    """反手账本的结果，以及同样这些场次"不反手"的结果。"""
    ts = [t for t in fb["trades"] if t.get("src") == "官方"]
    rounds = {t["round"] for t in ts}
    same = [t for t in b["trades"] if t["round"] in rounds and t.get("src") == "官方"]
    cum, curve = 0.0, []
    for t in ts:
        cum += t["pnl"]; curve.append([t["settled"], round(cum, 2)])
    return dict(n=len(ts), wins=sum(t["win"] for t in ts), pnl=round(cum, 2), flipped=sum(1 for t in ts if t["flips"]),
                flips=sum(t["flips"] for t in ts), base_n=len(same), base_wins=sum(t["win"] for t in same),
                base_pnl=round(sum(t["pnl"] for t in same), 2), waiting=len(fb.get("waiting", [])) + bool(fb["open"]), curve=curve[-3000:],
                trades=[dict(round=t["round"], first=t["first_side"], side=t["side"], flips=t["flips"], result=t["result"], win=t["win"],
                             pnl=t["pnl"]) for t in ts[-40:][::-1]])


BANDS = ((0, 70), (70, 80), (80, 90), (90, 101))                # 买入价分段，单位是分；含下限、不含上限


def by_price(ts):
    """按买入价分段统计已结算的交易（只读账本，不影响下单）。没有交易的段也返回，n = 0。"""
    out = []
    for lo, hi in BANDS:
        g = [t for t in ts if lo <= round(t["price"] * 100, 6) < hi]
        n, staked = len(g), sum(t["stake"] for t in g)
        pnl = sum(t["pnl"] for t in g)
        out.append(dict(lo=lo, hi=hi, n=n, wins=sum(t["win"] for t in g), pnl=round(pnl, 2),
                        breakeven=round(sum(t["stake"] / t["shares"] for t in g) / n, 3) if n else None,
                        per10=round(pnl / staked * 10, 2) if staked else None))    # 每投 10 U 平均赚多少：每笔金额改过也能比
    return out


def summary(b):
    ts = [t for t in b["trades"] if t.get("src") == "官方"]
    n, cum, curve = len(ts), 0.0, []
    for t in ts:
        cum += t["pnl"]; curve.append([t["settled"], round(cum, 2)])
    avg = sum(t["price"] for t in ts) / n if n else None
    cost = sum(t["stake"] / t["shares"] for t in ts) / n if n else None      # 每份实际花了多少钱（含手续费）= 保本需要的胜率
    return dict(n=n, wins=sum(t["win"] for t in ts), pnl=round(cum, 2), avg_price=round(avg, 3) if n else None,
                breakeven=round(cost, 3) if n else None, curve=curve[-3000:], bands=by_price(ts),
                waiting=len(b.get("waiting", [])) + bool(b["open"]),
                unclaimed=round(sum(t["shares"] for t in ts if t.get("win") and t.get("asset") and not t.get("claimed")), 2),
                trades=[dict(round=t["round"], side=t["side"], price=t["price"], result=t["result"],
                             win=t["win"], pnl=t["pnl"], stake=t["stake"]) for t in ts[-40:][::-1]])


def demo(mins, seed=4, flip_book=None, th_mult=1.0):
    """演示：假行情，假设票价 = 公式算的概率 + 1 分钱。flip_book：同时记一份"反手版"。"""
    b, L, th = p.new_book(START), mins * p.M, TH[mins] * th_mult
    fb = flip_book
    cs = p.demo_candles(1440 * (3 if mins == 5 else 8 if mins == 15 else 14), seed + mins)
    idx = {c[0]: i for i, c in enumerate(cs)}
    for rs in range((cs[0][0] // L + 1) * L, cs[-1][0] - L, L):
        if rs not in idx or rs + L - p.M not in idx:
            continue
        p_start = cs[idx[rs]][1]
        for k in range(1, mins):
            now, px = rs + k * p.M, cs[idx[rs] + k - 1][2]
            side = signal(b, now, rs, L, p_start, px, th)
            if side:
                pr = p.prob_up(p_start, px, 0.0007, mins - k)
                up = round(min(0.99, max(0.01, pr + 0.01)), 2); dn = round(min(0.99, max(0.01, 1 - pr + 0.01)), 2)
                if enter(b, now, rs, L, side, p_start, px, {"up": (up, 1e6), "down": (dn, 1e6), "slug": "demo"}) is None and fb is not None and rs > cs[-1][0] - 1440 * p.M:
                    flip_follow(fb, b["open"])
            elif fb is not None and fb["open"] and fb["open"]["round"] == rs and need_flip(fb["open"], now, L, p_start, px):
                pr = p.prob_up(p_start, px, 0.0007, mins - k)
                ps = pr if fb["open"]["side"] == "up" else 1 - pr
                flip(fb["open"], now, (round(max(0.01, ps - 0.01), 2), 1e6), (round(min(0.99, 1 - ps + 0.01), 2), 1e6), FEE_RATE[mins])
        if fb is not None and fb["open"]:
            p.settle(fb, rs, p_start, cs[idx[rs + L - p.M]][2], rs + L)
        p.settle(b, rs, p_start, cs[idx[rs + L - p.M]][2], rs + L)
    for t in b["trades"] + (fb["trades"] if fb is not None else []):
        t["src"] = "官方"
    return b
