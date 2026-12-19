"""
实时引擎：维护每个品种的跨所价差状态，并按与 analyze.py 相同的规则做模拟交易（不下真单）。

规则（和回测一致）：
  basis = (OKX 中间价 − Bitget 中间价) / 参考价（bps），mu = basis 的时间加权指数均值
  预期净利 = 可成交价差偏离均值 − 平仓时要付的买卖价差 − 往返手续费
  方向 A：(OKX bid − Bitget ask) − mu − 平仓成本 − 手续费 ≥ 阈值 → 卖 OKX、买 Bitget
  方向 B：(Bitget bid − OKX ask) + mu − 平仓成本 − 手续费 ≥ 阈值 → 卖 Bitget、买 OKX
  信号要连续保持 confirm_ms 才开仓；单币 24h 亏损超过上限时熔断，暂停开仓
  平仓：basis 回到 mu；止损；超时；或者即将结算的资金费对这笔仓位太贵
  成交：信号出现后等 latency_ms，按当时的对手价成交；下单金额不超过盘口一档的量
资金费：持仓跨过结算时间时按当时的费率记账（估算）。
行情是否可信：看连接是否活着（alive）和行情延迟，而不是看这个币多久没变价。
未平仓的仓位保存在 positions.json，重启后恢复。
"""
import asyncio
import csv
import json
import logging
import math
import os
import random
import time
from collections import deque

import pandas as pd

from analyze import fee_scenarios

log = logging.getLogger("engine")

TRADE_FIELDS = ["symbol", "dir", "t_open", "t_close", "entry_bps", "gross_bps", "fee_bps",
                "spread_usd", "fee_usd", "funding_usd", "net_usd", "notional", "reason"]


def now_ms():
    return int(time.time() * 1000)


class Sym:
    def __init__(self, name):
        self.name = name
        self.okx = None          # (bid, ask, bid_sz_usd, ask_sz_usd, t_local_ms)
        self.bg = None
        self.mu = None
        self.mu_t = None
        self.first_t = None
        self.hist = deque(maxlen=4 * 3600)   # 每秒一个点，保留 4 小时
        self.last_sample = 0
        self.pos = None
        self.pending = False
        self.cur = None          # 最近一次计算结果
        self.sig = None          # (方向, 信号开始时间)：用于确认信号持续
        self.closed = deque()    # (平仓时间, 净收益 USD)，用于 24h 熔断
        self.cool_until = 0      # 止损后的冷却截止时间
        self.timer = None        # 已排队、还没执行的开/平仓


class Engine:
    def __init__(self, cfg, symbols, data_dir, warmup_override_min=None):
        self.data_dir = data_dir
        os.makedirs(data_dir, exist_ok=True)
        self.trades_path = os.path.join(data_dir, "paper_trades.csv")
        self.pos_path = os.path.join(data_dir, "positions.json")
        self.alive = lambda venue, sym: True     # 由 app 换成基于连接状态的判断
        self.lag_base, self.lag_t, self.lag_excess = {}, {}, {}
        self.n_open = 0
        self.syms = {s: Sym(s) for s in symbols}
        self.funding_rates = {}  # (venue, sym) -> (rate, next_ms, interval_h, t_updated)
        self.settles = {}        # sym -> 最近见过的资金费结算时间（两个交易所合并）
        self.fund_hist = {}      # (venue, sym) -> {结算时间: 结算前最后一次看到的费率}
        self.thresholds = {}     # sym -> 入场阈值 或 None（回测判定不做）
        self.threshold_src = "默认"
        self.started_ms = now_ms()
        self.warmup_override_min = warmup_override_min
        self.trades = self._load_trades()
        cutoff = now_ms() - 86_400_000
        for tr in self.trades:
            if tr["symbol"] in self.syms and tr["t_close"] >= cutoff:
                self.syms[tr["symbol"]].closed.append((tr["t_close"], tr["net_usd"]))
        self.reload(cfg)
        self._restore_positions()

    # ------------------------------------------------------------ 参数
    def reload(self, cfg):
        self.cfg = cfg
        bt = cfg["backtest"]
        pp = cfg.get("paper", {})
        self.halflife_ms = bt["mean_halflife_min"] * 60_000
        self.warmup_ms = (self.warmup_override_min if self.warmup_override_min is not None
                          else bt["warmup_min"]) * 60_000
        self.max_hold_ms = bt["max_hold_min"] * 60_000
        self.stop_loss_bps = float(bt.get("stop_loss_bps", 50))
        self.confirm_ms = float(bt.get("confirm_ms", 1000))
        self.max_basis_bps = float(bt.get("max_basis_bps", 200))
        self.latency_s = bt["latency_ms"] / 1000
        self.quote_max_age_ms = float(bt.get("quote_max_age_ms", 60_000))
        self.max_feed_lag_ms = float(bt.get("max_feed_lag_ms", 1500))
        self.max_funding_pay_bps = float(bt.get("max_funding_pay_bps", 10))
        self.stop_cooldown_ms = float(bt.get("stop_cooldown_min", 30)) * 60_000
        self.max_open = int(bt.get("max_open_positions", 15))
        self.notional = bt["notional_usd_per_leg"]
        self.leverage = bt["leverage"]
        self.capital = 2 * self.notional / self.leverage
        self.min_trade_usd = float(bt.get("min_trade_frac", 0.25)) * self.notional
        self.max_daily_loss_usd = float(bt.get("max_daily_loss_bps", 100)) * self.capital / 1e4   # 保证金的比例 → USD
        self.fund_before_ms = float(bt.get("funding_block_before_min", 5)) * 60_000
        self.fund_after_ms = float(bt.get("funding_block_after_min", 2)) * 60_000
        self.scenarios = fee_scenarios(cfg["fees_bps"])
        self.fee_scenario = pp.get("fee_scenario", "双吃单")
        if self.fee_scenario not in self.scenarios:
            self.fee_scenario = next(iter(self.scenarios))
        self.fee_rt = self.scenarios[self.fee_scenario]
        self.default_entry = float(pp.get("default_entry_bps", 8))
        self.use_bt = bool(pp.get("use_backtest_thresholds", True))
        self.load_thresholds()

    def load_thresholds(self):
        self.thresholds = {}
        self.threshold_src = "默认"
        path = os.path.join(self.data_dir, "report.csv")
        if not (self.use_bt and os.path.exists(path)):
            return
        try:
            rep = pd.read_csv(path)
            rep = rep[rep["fee_scenario"] == self.fee_scenario]
            if "rule_version" not in rep.columns or (rep["rule_version"] < 3).any():
                log.warning("回测报告是旧版入场规则生成的，不采用，请重新运行回测")
                return
            for r in rep.itertuples():
                if r.verdict not in ("做", "不做"):        # 数据不足 / 交易太少：不采用，继续用默认阈值
                    continue
                ok = r.verdict == "做" and not (isinstance(r.entry_bps, float) and math.isnan(r.entry_bps))
                self.thresholds[r.symbol] = float(r.entry_bps) if ok else None
            self.threshold_src = "回测"
        except Exception as e:
            log.warning("读取回测阈值失败: %r", e)

    def entry_for(self, sym):
        if sym in self.thresholds:
            return self.thresholds[sym], "回测"
        return self.default_entry, "默认"

    # ------------------------------------------------------------ 行情输入（与 Recorder 同接口）
    def funding(self, venue, sym, rate, interval_h, next_ms):
        try:
            nxt = int(float(next_ms or 0))
            rate = float(rate)
            self.funding_rates[(venue, sym)] = (rate, nxt, interval_h, now_ms())
        except (TypeError, ValueError):
            return
        if nxt > 0:
            # 交易所在结算后会把"下次结算时间"往后挪，所以每个结算时间的费率要单独记下来，
            # 否则结算一过就查不到这次该记多少资金费了
            h = self.fund_hist.setdefault((venue, sym), {})
            if now_ms() <= nxt or nxt not in h:
                h[nxt] = rate
            for x in [x for x in h if x < now_ms() - 86_400_000]:
                del h[x]
            s = self.settles.setdefault(sym, set())
            s.add(nxt)
            cutoff = now_ms() - 86_400_000
            for x in [x for x in s if x < cutoff]:
                s.discard(x)

    def _near_settlement(self, sym, t):
        """t 是否在资金费结算前 before ～ 结算后 after 的窗口里。没有数据时按整点结算处理。"""
        S = self.settles.get(sym)
        if not S:
            h = (t // 3_600_000) * 3_600_000
            S = (h, h + 3_600_000)
        return any(s - self.fund_before_ms <= t <= s + self.fund_after_ms for s in S)

    def bbo(self, venue, sym, bid, bid_sz, ask, ask_sz, ts_exch):
        st = self.syms.get(sym)
        if st is None:
            return
        t = now_ms()
        lagging = False
        if ts_exch:                      # 行情延迟 = 本地收到时间 − 交易所时间，减去历史最小值（抵消时钟差）
            lag = t - ts_exch
            base = self.lag_base.get(venue)
            base = lag if base is None else min(lag, base + (t - self.lag_t[venue]) * 0.001)
            self.lag_base[venue], self.lag_t[venue] = base, t
            self.lag_excess[venue] = lag - base
            lagging = lag - base > self.max_feed_lag_ms
        q = (bid, ask, bid_sz, ask_sz, t, lagging)
        if venue == "okx":
            st.okx = q
        else:
            st.bg = q
        self._tick(st, t)

    # ------------------------------------------------------------ 核心
    def _calc(self, st, t):
        if not st.okx or not st.bg:
            return None
        # 盘口只在变化时推送，所以"很久没更新"不等于失效：只要连接活着，最后一个盘口就是当前盘口。
        if t - st.okx[4] > self.quote_max_age_ms or t - st.bg[4] > self.quote_max_age_ms:
            return None
        if not self.alive("okx", st.name) or not self.alive("bitget", st.name):
            return None
        ob, oa = st.okx[0], st.okx[1]
        bb, ba = st.bg[0], st.bg[1]
        ref = (ob + oa + bb + ba) / 4
        return dict(s_ob=(ob - ba) / ref * 1e4, s_bo=(bb - oa) / ref * 1e4,
                    basis=((ob + oa) - (bb + ba)) / 2 / ref * 1e4,
                    exit_cost=((oa - ob) + (ba - bb)) / 2 / ref * 1e4,
                    depthA=min(st.okx[2], st.bg[3]),       # A：卖 OKX 买一、买 Bitget 卖一
                    depthB=min(st.bg[2], st.okx[3]),       # B：卖 Bitget 买一、买 OKX 卖一
                    lagging=st.okx[5] or st.bg[5])

    def _tick(self, st, t):
        c = self._calc(st, t)
        if c is None:
            st.cur = None
            return
        if st.mu is None or (t - st.mu_t > 60_000 and st.pos is None):   # 首次或中断超过 1 分钟：重新预热
            st.mu, st.mu_t, st.first_t = c["basis"], t, t                 # （持仓中不重置，避免平仓判断失准）
        else:
            a = 1 - 0.5 ** ((t - st.mu_t) / self.halflife_ms)
            st.mu += a * (c["basis"] - st.mu)
            st.mu_t = t
        mu = st.mu
        cost = c["exit_cost"] + self.fee_rt
        c.update(mu=mu, dev=c["basis"] - mu, edgeA=c["s_ob"] - mu - cost, edgeB=c["s_bo"] + mu - cost, t=t)
        st.cur = c
        if t - st.last_sample >= 1000:
            st.hist.append((t, round(c["dev"], 2), round(c["edgeA"], 2), round(c["edgeB"], 2)))
            st.last_sample = t

        if st.pos:
            self._credit_funding(st, t)
        if st.pending:
            return
        if st.pos is None:
            E, _ = self.entry_for(st.name)
            if self._entry_block(st, c, t, E) is not None:
                st.sig = None
                return
            d = "A" if c["edgeA"] >= E else "B" if c["edgeB"] >= E else None
            if d is not None and c["depthA" if d == "A" else "depthB"] < self.min_trade_usd:
                d = None                                     # 盘口一档的量太少，成交不了多少
            if d is None:
                st.sig = None
            elif st.sig is None or st.sig[0] != d:
                st.sig = (d, t)                              # 信号刚出现，先等确认
            elif t - st.sig[1] >= self.confirm_ms:
                st.sig = None
                self._schedule(st, "open", d)
        else:
            d = st.pos["dir"]
            held = t - st.pos["t_open"]
            gross_now = st.pos["s_open"] + (c["s_bo"] if d == "A" else c["s_ob"])
            if self.stop_loss_bps > 0 and gross_now <= -self.stop_loss_bps:
                self._schedule(st, "close", "止损")
            elif self._upcoming_funding_pay_bps(st, t) > self.max_funding_pay_bps:
                self._schedule(st, "close", "避开资金费")
            elif (d == "A" and c["basis"] <= mu) or (d == "B" and c["basis"] >= mu):
                self._schedule(st, "close", "回归均值")
            elif held >= self.max_hold_ms:
                self._schedule(st, "close", "超时")

    def _schedule(self, st, what, arg):
        st.pending = True
        loop = asyncio.get_running_loop()
        st.timer = loop.call_later(self.latency_s, self._open if what == "open" else self._close, st, arg)

    def _open(self, st, d):
        st.pending = False
        t = now_ms()
        c = self._calc(st, t)
        if c is None or st.pos is not None or self.n_open >= self.max_open:
            return
        size = min(self.notional, c["depthA" if d == "A" else "depthB"])   # 不超过盘口一档的量
        if size < self.min_trade_usd:
            return
        E, _ = self.entry_for(st.name)
        st.pos = dict(dir=d, t_open=t, s_open=c["s_ob"] if d == "A" else c["s_bo"],
                      entry=E, funding_usd=0.0, credited=set(), size=round(size, 2))
        self.n_open += 1
        self._save_positions()
        log.info("模拟开仓 %s %s @ %.2f bps，金额 %.0f USD", st.name, d, st.pos["s_open"], size)

    def _close(self, st, reason):
        st.pending = False
        t = now_ms()
        c = self._calc(st, t)
        if c is None or st.pos is None:
            return
        p = st.pos
        s_close = c["s_bo"] if p["dir"] == "A" else c["s_ob"]
        gross = p["s_open"] + s_close
        size = p.get("size", self.notional)
        spread_usd = gross * size / 1e4
        fee_usd = self.fee_rt * size / 1e4
        tr = dict(symbol=st.name, dir=p["dir"], t_open=p["t_open"], t_close=t, entry_bps=p["entry"],
                  gross_bps=round(gross, 3), fee_bps=self.fee_rt, spread_usd=round(spread_usd, 4),
                  fee_usd=round(fee_usd, 4), funding_usd=round(p["funding_usd"], 4),
                  net_usd=round(spread_usd - fee_usd + p["funding_usd"], 4),
                  notional=size, reason=reason)
        st.pos = None
        self.n_open = max(0, self.n_open - 1)
        if reason == "止损":
            st.cool_until = t + self.stop_cooldown_ms
        st.closed.append((t, tr["net_usd"]))
        self.trades.append(tr)
        self._save_positions()
        new = not os.path.exists(self.trades_path)
        with open(self.trades_path, "a", newline="") as f:
            w = csv.DictWriter(f, fieldnames=TRADE_FIELDS)
            if new:
                w.writeheader()
            w.writerow(tr)
        log.info("模拟平仓 %s %s 毛利 %.2f bps 净 %.3f USD", st.name, tr["dir"], gross, tr["net_usd"])

    def _loss_24h(self, st, t):
        while st.closed and st.closed[0][0] < t - 86_400_000:
            st.closed.popleft()
        return sum(x[1] for x in st.closed)

    def _tripped(self, st, t):
        """熔断：这个币过去 24h 已实现亏损超过上限。"""
        return self.max_daily_loss_usd > 0 and self._loss_24h(st, t) <= -self.max_daily_loss_usd

    def _credit_funding(self, st, t):
        p = st.pos
        for venue in ("okx", "bitget"):
            short = (venue == "okx") == (p["dir"] == "A")          # A: 空 OKX 多 Bitget
            for nxt, rate in self.fund_hist.get((venue, st.name), {}).items():
                if p["t_open"] < nxt <= t and (venue, nxt) not in p["credited"]:
                    p["funding_usd"] += (1 if short else -1) * rate * p.get("size", self.notional)
                    p["credited"].add((venue, nxt))

    def _upcoming_funding_pay_bps(self, st, t, within_ms=60_000):
        """接下来 within_ms 内结算的资金费，这笔仓位净付多少 bps（正数 = 要付钱）。"""
        p, pay = st.pos, 0.0
        for venue in ("okx", "bitget"):
            f = self.funding_rates.get((venue, st.name))
            if f and t < f[1] <= t + within_ms and (venue, f[1]) not in p["credited"]:
                short = (venue == "okx") == (p["dir"] == "A")
                pay += (-1 if short else 1) * f[0] * 1e4
        return pay

    def _entry_block(self, st, c, t, E):
        """现在不能开新仓的原因（给网页显示）；可以开仓时返回 None。"""
        if E is None:
            return "不做（回测）"
        if t - (st.first_t or t) < self.warmup_ms:
            return f"预热 {int((t - st.first_t) / 60000)}/{int(self.warmup_ms / 60000)} 分钟"
        if self._tripped(st, t):
            return f"熔断：24h 亏 {self._loss_24h(st, t):.1f} USD，暂停开仓"
        if t < st.cool_until:
            return f"止损后冷却，还剩 {int((st.cool_until - t) / 60000) + 1} 分钟"
        if self._near_settlement(st.name, t):
            return "资金费结算前后，暂停开仓"
        if abs(c["basis"]) > self.max_basis_bps:
            return f"价格异常 {c['basis']:+.0f} bps，暂停开仓"
        if c["lagging"]:
            return "行情延迟，暂停开仓"
        if self.n_open >= self.max_open:
            return f"持仓数已到上限 {self.max_open}"
        return None

    # ------------------------------------------------------------ 持仓保存 / 恢复
    def _save_positions(self):
        out = {}
        for name, st in self.syms.items():
            if st.pos:
                p = dict(st.pos)
                p["credited"] = [list(x) for x in p["credited"]]
                out[name] = {"pos": p, "mu": st.mu}
        tmp = self.pos_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(out, f)
        os.replace(tmp, self.pos_path)

    @staticmethod
    def held_symbols(data_dir):
        """上次退出时还没平仓的品种（重启选币时要保留它们）。"""
        try:
            with open(os.path.join(data_dir, "positions.json"), encoding="utf-8") as f:
                return list(json.load(f).keys())
        except (OSError, ValueError):
            return []

    def _restore_positions(self):
        try:
            with open(self.pos_path, encoding="utf-8") as f:
                saved = json.load(f)
        except (OSError, ValueError):
            return
        t = now_ms()
        for name, d in saved.items():
            st = self.syms.get(name)
            if st is None:
                log.warning("重启后 %s 不在品种列表里，它的未平仓模拟仓位被丢弃", name)
                continue
            p = d["pos"]
            p["credited"] = {tuple(x) for x in p.get("credited", [])}
            st.pos = p
            if d.get("mu") is not None:                 # 接着用重启前的均值，不重新预热
                st.mu, st.mu_t, st.first_t = d["mu"], t, t - self.warmup_ms
            self.n_open += 1
            log.info("恢复未平仓仓位 %s %s", name, p["dir"])

    async def run(self):
        """定时驱动：盘口不变的时候也要检查超时、止损、信号确认，并定期保存持仓。"""
        k = 0
        while True:
            await asyncio.sleep(0.5)
            t = now_ms()
            for st in self.syms.values():
                if st.okx and st.bg:
                    try:
                        self._tick(st, t)
                    except Exception as e:
                        log.warning("处理 %s 出错: %r", st.name, e)
            k += 1
            if k % 60 == 0 and self.n_open:
                self._save_positions()

    def _load_trades(self):
        if not os.path.exists(self.trades_path):
            return []
        out = []
        with open(self.trades_path) as f:
            for r in csv.DictReader(f):
                for k in TRADE_FIELDS:
                    if k not in ("symbol", "dir", "reason"):
                        r[k] = float(r[k]) if r.get(k) not in (None, "") else 0.0
                out.append(r)
        return out

    def reset_trades(self):
        self.trades = []
        if os.path.exists(self.trades_path):
            os.rename(self.trades_path, self.trades_path + f".{int(time.time())}.bak")
            baks = sorted(f for f in os.listdir(self.data_dir)
                          if f.startswith("paper_trades.csv.") and f.endswith(".bak"))
            for f in baks[:-5]:                      # 只留最近 5 份备份
                os.remove(os.path.join(self.data_dir, f))
        for st in self.syms.values():
            if st.timer:                             # 取消已排队的开/平仓，否则清空后它还会成交
                st.timer.cancel()
            st.timer, st.pending, st.sig = None, False, None
            st.pos = None
            st.closed.clear()
            st.cool_until = 0
        self.n_open = 0
        self._save_positions()

    # ------------------------------------------------------------ 给网页的数据
    def _unrealized(self, st):
        if not st.pos or not st.cur:
            return None
        s_close = st.cur["s_bo"] if st.pos["dir"] == "A" else st.cur["s_ob"]
        gross = st.pos["s_open"] + s_close
        return (gross - self.fee_rt) * st.pos.get("size", self.notional) / 1e4 + st.pos["funding_usd"]

    def state(self):
        t = now_ms()
        win_start = t - 86_400_000
        first_trade_t = min((tr["t_open"] for tr in self.trades), default=t)
        window_ms = max(60_000, min(86_400_000, t - min(self.started_ms, first_trade_t)))
        days = window_ms / 86_400_000
        rows = []
        for name, st in self.syms.items():
            trs = [tr for tr in self.trades if tr["symbol"] == name and tr["t_close"] >= win_start]
            spread = sum(tr["spread_usd"] for tr in trs)
            fee = sum(tr["fee_usd"] for tr in trs)
            fund = sum(tr["funding_usd"] for tr in trs)
            net = spread - fee + fund
            E, src = self.entry_for(name)
            c = st.cur
            if c is None:
                status = "等待行情" if not (st.okx and st.bg) else \
                    "行情中断（持仓中，无法平仓）" if st.pos else "行情中断"
            elif st.pos:
                status = "持仓 A（空OKX 多Bitget）" if st.pos["dir"] == "A" else "持仓 B（空Bitget 多OKX）"
            else:
                status = self._entry_block(st, c, t, E) or "空仓"
            fo = self.funding_rates.get(("okx", name))
            fb = self.funding_rates.get(("bitget", name))
            rows.append(dict(
                symbol=name, status=status, holding=bool(st.pos),
                entry_bps=E, entry_src=src,
                okx=st.okx[:2] if st.okx else None, bitget=st.bg[:2] if st.bg else None,
                basis=c and round(c["basis"], 2), mu=c and round(c["mu"], 2), dev=c and round(c["dev"], 2),
                edgeA=c and round(c["edgeA"], 2), edgeB=c and round(c["edgeB"], 2),
                exit_cost=c and round(c["exit_cost"], 2),
                funding_okx=fo and fo[0], funding_bitget=fb and fb[0],
                d_spread=round(spread, 4), d_fee=round(fee, 4), d_funding=round(fund, 4),
                d_net=round(net, 4), d_cycles=len(trs),
                d_net_bps=round(net / self.capital * 1e4, 2) if trs else None,     # 窗口内实际赚到的
                d_apr=round(net / self.capital / days * 365 * 100, 2) if trs and window_ms >= 86_400_000 else None,
                unrealized=self._unrealized(st),
                pos_age_s=(t - st.pos["t_open"]) / 1000 if st.pos else None,
                pos_size=st.pos.get("size", self.notional) if st.pos else None,
            ))
        all_net = sum(tr["net_usd"] for tr in self.trades)
        d_net = sum(r["d_net"] for r in rows)
        active = [r for r in rows if r["d_cycles"] > 0]
        cap_all = self.capital * len(self.syms)
        equity, cum = [], 0.0
        for tr in sorted(self.trades, key=lambda x: x["t_close"]):
            cum += tr["net_usd"]
            equity.append([int(tr["t_close"]), round(cum, 4)])
        return dict(
            now=t, started=self.started_ms, window_h=round(window_ms / 3.6e6, 2),
            fee_scenario=self.fee_scenario, fee_rt=self.fee_rt, notional=self.notional,
            leverage=self.leverage, capital_per_sym=self.capital, capital_all=cap_all,
            threshold_src=self.threshold_src, max_open=self.max_open,
            feed_lag_ms={v: round(x) for v, x in self.lag_excess.items()},
            summary=dict(
                d_net=round(d_net, 4), d_cycles=sum(r["d_cycles"] for r in rows),
                d_apr_all=round(d_net / cap_all / days * 365 * 100, 2) if cap_all and window_ms >= 3_600_000 else None,
                active_syms=len(active), total_net=round(all_net, 4), total_trades=len(self.trades),
                open_positions=sum(1 for r in rows if r["holding"]),
                unrealized=round(sum(r["unrealized"] or 0 for r in rows), 4),
            ),
            rows=rows, equity=equity[-2000:],
        )

    def spread_history(self, sym):
        st = self.syms.get(sym)
        if not st:
            return None
        E, src = self.entry_for(sym)
        trs = [dict(t_open=tr["t_open"], t_close=tr["t_close"], dir=tr["dir"], net_usd=tr["net_usd"],
                    gross_bps=tr["gross_bps"])
               for tr in self.trades if tr["symbol"] == sym and tr["t_close"] >= (st.hist[0][0] if st.hist else 0)]
        if st.pos:
            trs.append(dict(t_open=st.pos["t_open"], t_close=None, dir=st.pos["dir"], net_usd=None,
                            gross_bps=None))
        return dict(symbol=sym, entry_bps=E, entry_src=src, fee_rt=self.fee_rt,
                    points=list(st.hist), trades=trs)

    def recent_trades(self, n=50):
        return sorted(self.trades, key=lambda x: -x["t_close"])[:n]


# ---------------------------------------------------------------- 演示行情（不联网时预览网页用）
class DemoFeed:
    """模拟两个交易所的盘口：共同随机游走 + 均值回归的跨所价差。只用于演示，数字没有意义。"""

    PROFILES = {"BTC": (1.2, 0.1), "ETH": (1.8, 0.15), "SOL": (3, 0.3), "DOGE": (4, 0.4),
                "XRP": (3.5, 0.3), "SUI": (6, 0.6), "WIF": (14, 1.0), "PEPE": (11, 1.2),
                "ORDI": (9, 1.5), "TIA": (8, 1.0)}

    def __init__(self, symbols, sinks, stats, step_s=0.25):
        self.symbols, self.sinks, self.stats, self.step = symbols, sinks, stats, step_s
        self.px = {s: 100.0 * (1 + i) for i, s in enumerate(symbols)}
        self.x = {s: 0.0 for s in symbols}
        rnd = random.Random(7)
        self.prof = {s: self.PROFILES.get(s, (rnd.uniform(2, 12), rnd.uniform(0.2, 1.2))) for s in symbols}

    async def run(self):
        self.stats.connected.update(okx=True, bitget=True)
        k = 0
        while True:
            for s in self.symbols:
                sd, hs = self.prof[s]
                self.px[s] *= math.exp(random.gauss(0, 3e-5))
                phi = 0.995
                self.x[s] = self.x[s] * phi + random.gauss(0, sd * math.sqrt(1 - phi * phi))
                if random.random() < 0.002:                   # 偶尔出现大偏离
                    self.x[s] += random.choice((-1, 1)) * sd * 3
                bg = self.px[s]
                okx = bg * (1 + (2 + self.x[s]) * 1e-4)
                for v, m in (("okx", okx), ("bitget", bg)):
                    h = m * hs / 1e4
                    for sink in self.sinks:
                        sink.bbo(v, s, m - h, 5000.0, m + h, 5000.0, int(time.time() * 1000))
                    self.stats.n[v] += 1
                    self.stats.total[v] += 1
            if k % int(300 / self.step) == 0:
                nxt = (int(time.time() // 3600) + 1) * 3600 * 1000
                for s in self.symbols:
                    for v in ("okx", "bitget"):
                        for sink in self.sinks:
                            sink.funding(v, s, round(random.gauss(0.0001, 0.00008), 6), 8, nxt)
            k += 1
            await asyncio.sleep(self.step)
