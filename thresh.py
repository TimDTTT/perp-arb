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
STAKE, FEE_PCT, START = 50.0, 1.5, 2000.0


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
    return dict(on={str(m): bool(on.get(str(m), True)) for m in TH}, stake=round(num(d.get("stake"), 1, 500, STAKE), 2),
                day_stop=round(num(d.get("day_stop"), 0, 100000, 0), 2))


def lost_24h(b, now):
    """最近 24 小时已结算的净亏损（赚的算 0）。"""
    return max(0.0, -sum(t["pnl"] for t in b["trades"] if t.get("settled", 0) > now - 86_400_000))


def enter(b, now, rs, L, side, p_start, p_now, mkt, stake=STAKE):
    """按卖一价买入。买不了就返回原因，买了返回 None。"""
    price, size = mkt[side]
    stake = min(stake, b["cash"])
    fee = stake * FEE_PCT / 100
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


def summary(b):
    ts = [t for t in b["trades"] if t.get("src") == "官方"]
    n, cum, curve = len(ts), 0.0, []
    for t in ts:
        cum += t["pnl"]; curve.append([t["settled"], round(cum, 2)])
    avg = sum(t["price"] for t in ts) / n if n else None
    return dict(n=n, wins=sum(t["win"] for t in ts), pnl=round(cum, 2), avg_price=round(avg, 3) if n else None,
                breakeven=round(avg / (1 - FEE_PCT / 100), 3) if n else None, curve=curve[-3000:],
                waiting=len(b.get("waiting", [])) + bool(b["open"]),
                trades=[dict(round=t["round"], k=t["k"], move=t["move"], side=t["side"], price=t["price"], result=t["result"],
                             win=t["win"], pnl=t["pnl"]) for t in ts[-40:][::-1]])


def demo(mins, seed=4):
    """演示：假行情，假设票价 = 公式算的概率 + 1 分钱。"""
    b, L, th = p.new_book(START), mins * p.M, TH[mins]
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
                enter(b, now, rs, L, side, p_start, px, {"up": (up, 1e6), "down": (dn, 1e6), "slug": "demo"})
        p.settle(b, rs, p_start, cs[idx[rs + L - p.M]][2], rs + L)
    for t in b["trades"]:
        t["src"] = "官方"
    return b
