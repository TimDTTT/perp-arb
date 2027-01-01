"""
OKX × Bitget 价差套利控制台（网页版）

一个进程里同时做：采集行情 → 实时模拟交易 → 网页展示 → 一键回测 → 在线改参数。
不需要 API Key，不会下真单。

运行：
  python app.py                 # 真实行情，只在本机 127.0.0.1:8080 可访问
  python app.py --demo          # 演示行情（不联网），用来先看看网页
  PERP_ARB_PASSWORD=xxx python app.py --host 0.0.0.0   # 对外开放必须设密码

浏览器打开 http://服务器IP:8080
"""
import argparse
import asyncio
import base64
import hmac
import json
import logging
import os
import shutil
import sys
import time

from aiohttp import web

import alerts
import bitget_funding
import breakout
import chainlink
import predict15
import sentiment
import stocks
import thresh
import polylive
import collector
import dual1h
import funding_diff
from engine import DemoFeed, Engine

ROOT = os.path.dirname(os.path.abspath(__file__))
log = logging.getLogger("app")


class App:
    def __init__(self, args):
        self.args = args
        self.config_path = os.path.abspath(args.config)
        self.cfg = collector.load_config(self.config_path)
        apply_defaults(self.cfg)
        self.data_dir = os.path.abspath(args.data or ("data_demo" if args.demo else "data"))
        os.makedirs(self.data_dir, exist_ok=True)
        self.stats = collector.Stats()
        self.skipped = []
        self.symbols = []
        self.engine = None
        self.recorder = None
        self.bt = dict(state="idle", started=None, finished=None, log="")
        self.started = time.time()
        self.msg_rate = {}
        self.volumes = {}
        self.fhist, self.fhist_t, self.fdemo_cur = {}, None, {}   # 资金费历史（资金费差页面用）
        self.bg = dict(raw=[], raw_t=None, study=None, study_t=None, error=None, hist={})  # Bitget 资金费页面
        self.bo = dict(state="idle", progress="", started=None, finished=None, error=None, result=None)  # 放量突破回测
        self.sent = dict(acc={k: sentiment.new_account() for k in sentiment.SOURCES}, ratios={}, price=None,
                         errors={}, replay={}, replay_t=None)                     # BTC 情绪反转模拟盘
        self.chainlink = chainlink.Feed()                                                # 官方判输赢用的价格
        self.thresh = {m: dict(book=predict15.new_book(thresh.START), snaps=[], errors={}, skips={}, now=None)
                       for m in thresh.TH}                                               # 涨跌跟随模拟盘：5 分钟 / 15 分钟 / 1 小时
        self.thresh_cfg = thresh.clean_cfg({})
        self.has_password = bool(os.environ.get("PERP_ARB_PASSWORD", ""))
        self.dual = {k: dict(acc=dual1h.new_account(), price=None, light=None, error=None)
                     for k in dual1h.MARKETS}                                            # 双指标 1 小时模拟盘
        self.p60 = dict(book=predict15.new_book(self._p60_cfg()["start_cash"]), snaps=[], now=None,
                        calib=None, calib_t=None, official=None, errors={})      # BTC 1 小时涨跌模拟盘，和 15 分钟分开记账
        self.p15 = dict(book=predict15.new_book(self.cfg.get("predict15", {}).get("start_cash", 2000.0)), snaps=[],
                        now=None, calib=None, calib_t=None, errors={}, rounds=[])        # BTC 15 分钟预测模拟盘
        self.alerter = alerts.Alerter(self, alerts.channel_from_env(), self.cfg,
                                      os.path.join(self.data_dir, "alerts_state.json"))

    # ------------------------------------------------------------ 启动行情
    async def start_feeds(self, app):
        if self.args.demo:
            self.symbols = [s.upper() for s in self.cfg["symbols"]]
            ct_val = {}
        else:
            loop = asyncio.get_running_loop()
            syms, self.volumes = await loop.run_in_executor(None, collector.pick_symbols, self.cfg)
            held = [h for h in Engine.held_symbols(self.data_dir) if h not in syms]
            if held:                                  # 还有未平仓仓位的币必须留在列表里
                log.info("保留有未平仓仓位的品种: %s", " ".join(held))
                syms = syms + held
            self.symbols, ct_val, self.skipped = await loop.run_in_executor(
                None, collector.resolve_symbols, syms)
        self.engine = Engine(self.cfg, self.symbols, self.data_dir,
                             warmup_override_min=2 if self.args.demo else None)
        self.recorder = collector.Recorder(self.data_dir, keep_days=self.cfg.get("keep_days", 30))
        sinks = [self.engine, self.recorder]
        if self.args.demo:
            tasks = [DemoFeed(self.symbols, sinks, self.stats).run()]
        else:
            tasks, conn_of = collector.feed_tasks(self.symbols, ct_val, sinks, self.stats,
                                                  self.cfg.get("okx_channel", "bbo-tbt"))
            alive = collector.make_alive(self.stats, conn_of)
            self.engine.alive = alive                 # 行情是否可信，按连接状态判断
            self.recorder.alive = alive               # 连接活着时给不变价的币写心跳
        self.tasks = [asyncio.create_task(t) for t in tasks] + [
            asyncio.create_task(self.engine.run()),
            asyncio.create_task(self.recorder.run()), asyncio.create_task(self._housekeeping()),
            # 资金费差、Bitget 资金费、BTC 15分/1小时 这几个页面已下线，对应的后台任务不再启动（data 里的旧记录保留）
            asyncio.create_task(self._breakout_loop()), asyncio.create_task(self._sentiment_loop()),
            asyncio.create_task(self._dual_loop()), asyncio.create_task(self._thresh_loop())]
        if not self.args.demo:                        # 演示模式的数字是假的，不发提醒（测试消息除外）
            self.tasks.append(asyncio.create_task(self.alerter.run()))
        log.info("已启动 %d 个品种（%s）", len(self.symbols), "演示" if self.args.demo else "实盘行情")

    async def stop_feeds(self, app):
        for t in getattr(self, "tasks", []):
            t.cancel()
        if self.recorder:
            self.recorder.flush()
        if self.engine:
            self.engine._save_positions()

    async def _housekeeping(self):
        while True:
            await asyncio.sleep(10)
            self.msg_rate = {k: round(v / 10, 1) for k, v in self.stats.n.items()}
            self.stats.n.clear()
            self.recorder.flush()

    async def _funding_history_loop(self, every_s=1800):
        """每 30 分钟从两个交易所拉一次各币最近的资金费结算记录。"""
        loop = asyncio.get_running_loop()
        while True:
            now = int(time.time() * 1000)
            for s in list(self.symbols):
                if self.args.demo:
                    self.fhist[s], self.fdemo_cur[s] = funding_diff.demo_history(s, now)
                    continue
                h = await loop.run_in_executor(None, funding_diff.fetch_history, s)
                old = self.fhist.get(s, {})
                self.fhist[s] = {v: h[v] if h[v] is not None else old.get(v) for v in ("okx", "bitget")}
                await asyncio.sleep(0.3)
            self.fhist_t = int(time.time() * 1000)
            log.info("资金费历史已更新：%d 个品种", len(self.fhist))
            await asyncio.sleep(every_s)

    async def _bitget_ranking_loop(self, every_s=300):
        """每 5 分钟拉一次 Bitget 全部合约的当前资金费率。"""
        loop = asyncio.get_running_loop()
        while True:
            try:
                if self.args.demo:
                    self.bg["raw"], self.bg["hist"] = bitget_funding.demo(int(time.time() * 1000))
                else:
                    self.bg["raw"] = await loop.run_in_executor(None, bitget_funding.fetch_ranking_raw)
                self.bg["raw_t"], self.bg["error"] = int(time.time() * 1000), None
            except Exception as ex:                     # 拉不到就保留上一次的结果
                self.bg["error"] = f"{type(ex).__name__}: {ex}"
                log.warning("Bitget 资金费排名拉取失败：%s", ex)
            await asyncio.sleep(every_s)

    async def _bitget_study_loop(self, every_s=6 * 3600):
        """每 6 小时：对资金费最极端的币（和成交最大的币）拉历史结算 + 1 小时 K 线，重新统计规律。"""
        loop = asyncio.get_running_loop()
        path = os.path.join(self.data_dir, "bitget_study.json")
        try:
            with open(path) as f:
                saved = json.load(f)
            self.bg["study"], self.bg["study_t"] = saved["study"], saved["t"]
        except (OSError, ValueError, KeyError):
            pass
        await asyncio.sleep(5)
        while True:
            try:
                for _ in range(60):                     # 等排名先拉到
                    if self.bg["raw"]:
                        break
                    await asyncio.sleep(5)
                bc = self.cfg.get("bitget_funding", {})
                liquid = [r for r in self.bg["raw"] if r["volume_usd"] >= bc.get("min_volume_usd", 1e6)]
                pick = [r["symbol"] for r in sorted(liquid, key=lambda r: -abs(r["rate"] / (r["interval_h"] or 8)))[:40]]
                pick += [r["symbol"] for r in sorted(liquid, key=lambda r: -r["volume_usd"])[:20]]
                if not self.args.demo:
                    for sym in dict.fromkeys(pick):
                        try:
                            self.bg["hist"][sym] = await loop.run_in_executor(None, bitget_funding.fetch_history, sym)
                        except Exception as ex:
                            log.debug("Bitget %s 历史拉取失败：%s", sym, ex)
                        await asyncio.sleep(0.25)
                st = bitget_funding.study(self.bg["hist"], bc.get("threshold_pct", 0.1) / 100,
                                          bc.get("taker_rt_bps", 12.0))
                self.bg["study"], self.bg["study_t"] = st, int(time.time() * 1000)
                if not self.args.demo:
                    tmp = path + ".tmp"
                    with open(tmp, "w") as f:
                        json.dump(dict(study=st, t=self.bg["study_t"]), f)
                    os.replace(tmp, path)
                log.info("Bitget 资金费规律已更新：%d 个币，正 %d 次 / 负 %d 次", st["symbols"],
                         st["positive"]["n"], st["negative"]["n"])
            except Exception as ex:
                log.exception("Bitget 资金费规律统计失败：%s", ex)
            await asyncio.sleep(every_s)

    # ------------------------------------------------------------ 放量突破回测
    def _breakout_job(self):
        """在线程里跑：Bitget 上有代币的美股，用真实美股日线（有缓存只补新的）回测放量突破。加密货币暂时不跑。"""
        bc = self.cfg.get("breakout", {})
        variants = [("zanger", "原版：3 倍量", {}), ("vol15", "量放宽到 1.5 倍", dict(vol_mult=1.5)),
                    ("novol", "不看成交量", dict(vol_mult=0.0)),
                    ("regime", f"原版 + 只在大盘（{stocks.MARKET}）上涨时做", dict(regime=True))]
        params = dict(fee_bps=bc.get("fee_bps_rt", 20.0), slip_bps=bc.get("slip_bps", 5.0))
        if self.args.demo:
            data, tokens = stocks.demo()
            checked = True
        else:
            universe = list(dict.fromkeys(bc.get("stocks") or stocks.UNIVERSE))
            self.bo["progress"] = "核对 Bitget 上有哪些美股代币…"
            tokens = stocks.bitget_tokens(universe)
            checked = tokens is not None
            if not checked:                      # 拿不到 Bitget 列表：先用整个候选名单，页面上会标出来
                tokens = {t: [] for t in universe}
            todo = sorted(tokens) + [b for b in (stocks.MARKET, "QQQ") if b not in tokens]
            cdir = os.path.join(self.data_dir, "stocks_daily")
            os.makedirs(cdir, exist_ok=True)
            data, years = {}, bc.get("years", 10)
            for k, t in enumerate(todo):
                self.bo["progress"] = f"拉取美股日线：{t}（{k + 1}/{len(todo)}）"
                path = os.path.join(cdir, f"{t}.json")
                fresh = os.path.exists(path) and time.time() - os.path.getmtime(path) < 12 * 3600
                cs = None
                if fresh:
                    try:
                        with open(path) as f:
                            cs = [tuple(c) for c in json.load(f)]
                    except (OSError, ValueError):
                        cs = None
                if cs is None:
                    try:
                        cs = stocks.fetch_daily(t, years)
                        with open(path + ".tmp", "w") as f:
                            json.dump(cs, f)
                        os.replace(path + ".tmp", path)
                    except Exception as ex:
                        log.warning("放量突破：%s 日线拉取失败：%s", t, ex)
                        try:
                            with open(path) as f:
                                cs = [tuple(c) for c in json.load(f)]
                        except (OSError, ValueError):
                            cs = []
                    time.sleep(0.4)
                if cs:
                    data[t] = cs
        self.bo["progress"] = "回测中…"
        market = data.get(stocks.MARKET)
        trade = {t: cs for t, cs in data.items() if t in tokens}
        r = self._run_with_market(trade, market, params, variants)
        # 账户模拟 + 同期基准（从 SPY 第 21 个交易日开始，前 20 天要用来算阻力线和平均量）
        self.bo["progress"] = "账户模拟…"
        cal_src = market or max(trade.values(), key=len)
        calendar = [c[0] for c in cal_src][20:]
        slots = bc.get("slots", 5)
        r["accounts"] = {}
        for v in r["variants"]:
            a = breakout.account_sim(r["trades"][v["key"]], trade, calendar, slots)
            if a:
                a["slots"] = slots
                r["accounts"][v["key"]] = a
        r["bench"] = breakout.benchmarks(data, list(trade), calendar)
        r["slots"] = slots
        ok, txt = breakout.verdict_account(r["accounts"].get("zanger"), r["bench"])
        r["verdict_account"] = txt
        r["beats_hold"] = ok
        r["verdict"] = breakout.verdict(r)
        if r.get("beats_hold") is False and r["verdict"].startswith("值得"):   # 每笔赚钱但不如直接持有
            r["verdict"] = "不建议用：" + r["verdict"].split("：", 1)[1]
        r["tokens"] = {t: tokens.get(t, []) for t in trade}
        r["tokens_checked"] = checked
        r["missing"] = sorted(t for t in tokens if t not in data)
        return {"1D": r}

    def _run_with_market(self, trade, market, params, variants):
        """大盘指数不在交易名单里时：只用来判断大盘，不参与交易。"""
        reg = breakout.btc_regime(market, 50)
        p0 = dict(breakout.BASE, **params)
        out, trades = [], {}
        for key, name, over in variants:
            p = dict(p0, **over)
            tr = [x for sym, cs in trade.items() for x in breakout.run_symbol(sym, cs, p, reg, stocks.quad_witching)]
            trades[key] = sorted(tr, key=lambda t: -t["entry_t"])
            out.append(dict(key=key, name=name, gran="1D", params={k: p[k] for k in ("vol_mult", "regime")}, **breakout.stats(tr)))
        scan = [x for x in (breakout.scan_now(s, cs, p0) for s, cs in trade.items()) if x]
        scan.sort(key=lambda x: (x["status"] != "放量突破", abs(x["dist_pct"])))
        span = [min((cs[0][0] for cs in trade.values() if cs), default=None), max((cs[-1][0] for cs in trade.values() if cs), default=None)]
        return dict(variants=out, trades=trades, scan=scan, span=span, n_symbols=len(trade), params=p0)

    async def _run_breakout(self):
        loop = asyncio.get_running_loop()
        self.bo.update(state="running", started=time.time(), error=None, progress="开始…")
        try:
            res = await loop.run_in_executor(None, self._breakout_job)
            self.bo.update(result=res, finished=time.time(), state="done", progress="")
            if not self.args.demo:
                with open(os.path.join(self.data_dir, "breakout.json.tmp"), "w") as f:
                    json.dump(dict(result=res, finished=self.bo["finished"], kind="stocks"), f)
                os.replace(os.path.join(self.data_dir, "breakout.json.tmp"), os.path.join(self.data_dir, "breakout.json"))
            log.info("放量突破回测完成")
        except Exception as ex:
            log.exception("放量突破回测失败")
            self.bo.update(state="error", error=f"{type(ex).__name__}: {ex}", finished=time.time(), progress="")

    async def _breakout_loop(self, every_s=24 * 3600):
        try:
            with open(os.path.join(self.data_dir, "breakout.json")) as f:
                saved = json.load(f)
            if saved.get("kind") == "stocks":            # 旧版本存的是加密货币的结果，不再使用
                self.bo.update(result=saved["result"], finished=saved["finished"], state="done")
        except (OSError, ValueError, KeyError):
            pass
        await asyncio.sleep(3 if self.args.demo else 60)
        while True:
            if not self.bo["finished"] or time.time() - self.bo["finished"] > every_s - 60:
                await self._run_breakout()
            await asyncio.sleep(600)

    async def api_breakout(self, req):
        b = dict(self.bo)
        return web.json_response(dict(b, now=int(time.time() * 1000), mode="demo" if self.args.demo else "live"))

    async def api_breakout_run(self, req):
        if self.bo["state"] == "running":
            return web.json_response({"error": "正在运行"}, status=409)
        asyncio.create_task(self._run_breakout())
        return web.json_response({"ok": True})

    # ------------------------------------------------------------ BTC 情绪反转模拟盘
    def _sentiment_path(self):
        return os.path.join(self.data_dir, "btc_sentiment.json")

    def _sentiment_save(self):
        if self.args.demo:
            return
        tmp = self._sentiment_path() + ".tmp"
        with open(tmp, "w") as f:
            json.dump(dict(acc=self.sent["acc"]), f)
        os.replace(tmp, self._sentiment_path())

    async def _sentiment_loop(self):
        """每分钟：Bitget BTC 价格；每 2 分钟：两个交易所的多空账户比（有新一小时的就调仓）；
        每 15 分钟：资金费结算记录；每 6 小时：回放最近约 20 天。"""
        loop = asyncio.get_running_loop()
        S = self.sent
        fee = self.cfg.get("sentiment", {}).get("taker_bps", 6.0)
        if self.args.demo:
            now = int(time.time() * 1000)
            r, c = sentiment.demo_ratios(now), sentiment.demo_candles(now)
            for k, src in enumerate(sentiment.SOURCES):
                rr = [(t, v * (1 + 0.03 * k)) for t, v in r]
                a = S["acc"][src]
                for i in range(len(c) - 150, len(c)):         # 假装最近 150 小时是实时跑出来的
                    t, px = c[i][0], c[i][1]
                    sentiment.step(a, t, px, rr[:i - 1], fee)
                    sentiment.mark(a, t, px)
                S["ratios"][src] = rr
                S["replay"][src] = sentiment.replay(rr, c, fee)
            S["price"], S["replay_t"] = c[-1][2], now
            return
        try:
            with open(self._sentiment_path()) as f:
                for k, v in json.load(f)["acc"].items():
                    if k in S["acc"]:
                        S["acc"][k] = dict(sentiment.new_account(), **v)
        except (OSError, ValueError, KeyError):
            pass
        n = 0
        while True:
            now = int(time.time() * 1000)
            try:
                S["price"] = await loop.run_in_executor(None, sentiment.fetch_price)
                S["errors"].pop("price", None)
            except Exception as ex:
                S["errors"]["price"] = f"{type(ex).__name__}: {ex}"
            px = S["price"]
            changed = False
            if n % 2 == 0:
                for src in sentiment.SOURCES:
                    try:
                        S["ratios"][src] = await loop.run_in_executor(None, sentiment.fetch_ratios, src)
                        S["errors"].pop(src, None)
                    except Exception as ex:
                        S["errors"][src] = f"{type(ex).__name__}: {ex}"
                    if px and S["ratios"].get(src):
                        changed |= sentiment.step(S["acc"][src], now, px, S["ratios"][src], fee)
            if n % 15 == 0 and px:
                try:
                    fs = await loop.run_in_executor(None, sentiment.fetch_funding)
                    for a in S["acc"].values():
                        if a["start_t"] is not None:
                            changed |= sentiment.apply_funding(a, fs, px)
                    S["errors"].pop("funding", None)
                except Exception as ex:
                    S["errors"]["funding"] = f"{type(ex).__name__}: {ex}"
            if px:
                for a in S["acc"].values():
                    if a["start_t"] is not None:
                        before = len(a["curve"]); sentiment.mark(a, now, px); changed |= len(a["curve"]) != before
            if changed:
                self._sentiment_save()
            if n % 360 == 0:
                try:
                    c = await loop.run_in_executor(None, sentiment.fetch_candles_1h)
                    S["replay"] = {src: sentiment.replay(S["ratios"].get(src, []), c, fee) for src in sentiment.SOURCES}
                    S["replay_t"] = now
                except Exception as ex:
                    S["errors"]["replay"] = f"{type(ex).__name__}: {ex}"
            n += 1
            await asyncio.sleep(60)

    # ------------------------------------------------------------ BTC 15 分钟预测模拟盘
    def _p15_cfg(self):
        return dict(dict(stake=50.0, start_cash=2000.0, min_edge=0.05, min_left=2.0, max_left=12.0, fee_pct=1.5),
                    **self.cfg.get("predict15", {}))

    def _p60_cfg(self):
        return dict(dict(stake=50.0, start_cash=2000.0, min_edge=0.05, min_left=8.0, max_left=48.0, fee_pct=1.5),
                    **self.cfg.get("predict60", {}))

    def _predict_save(self, P, mins):
        path = os.path.join(self.data_dir, f"predict{mins}.json")
        with open(path + ".tmp", "w") as f:
            json.dump(dict(book=P["book"], snaps=P["snaps"][-20000:], official_only=True, rev=P.get("rev"),
                           used=P.get("used", [])[-500:], ptb=P.get("ptb", [])[-2000:]), f)
        os.replace(path + ".tmp", path)

    def _predict_load(self, P, mins):
        """读账本。改版前的账本（按 Bitget 判输赢）先原样备份一份，再慢慢用官方结果核对。"""
        path = os.path.join(self.data_dir, f"predict{mins}.json")
        if not os.path.exists(path):
            return
        try:
            with open(path) as f:
                saved = json.load(f)
            book = dict(predict15.new_book(), **saved["book"])
            if not saved.get("official_only"):
                bak = path.replace(".json", ".before-official.json")
                if not os.path.exists(bak):
                    shutil.copyfile(path, bak)
            P["book"], P["snaps"] = book, saved.get("snaps", [])
            P["used"], P["ptb"] = saved.get("used", []), saved.get("ptb", [])
            if saved.get("rev"):
                P["rev"] = dict(predict15.new_book(), **saved["rev"])
        except (ValueError, KeyError, TypeError):
            log.exception("%s 分钟账本读不出来，原文件改名保留，从头记账", mins)
            os.replace(path, f"{path}.bad-{int(time.time())}")

    async def _chainlink_loop(self):
        if not self.args.demo:
            await self.chainlink.run()

    async def _p15_loop(self):
        await self._predict_loop(self.p15, self._p15_cfg(), 15)

    async def _p60_loop(self):
        await self._predict_loop(self.p60, self._p60_cfg(), 60)

    async def _predict_loop(self, P, cfg, mins):
        """每 20 秒：Bitget 1 分钟线 → 模型概率；Polymarket 买入价 → 够条件就模拟买入；输赢只认官方公布的结果。
        15 分钟和 1 小时各跑一份，账本、文件都分开。"""
        loop, p, t = asyncio.get_running_loop(), predict15, int(time.time() * 1000)
        if self.args.demo:
            P["rev"] = p.new_book(cfg["start_cash"])
            P["book"], P["snaps"] = p.demo_run(p.demo_candles(9 * 1440 if mins == 60 else 3 * 1440, 12 if mins == 60 else 5), cfg, mins=mins, rev=P["rev"])
            P["calib"], P["calib_t"] = p.calibrate(p.demo_candles(), mins=mins), t
            P["now"] = dict(round=t // (mins * p.M) * mins * p.M, p_start=87000.0, p_now=87060.0, sigma=0.0007, left=7.0, prob=0.645,
                            t=t, market=dict(up=[0.61, 300], down=[0.41, 300], slug="demo"))
            P["official"] = dict(title="演示场次", source="演示", rule="演示模式，没有真实规则")
            return
        self._predict_load(P, mins)
        await asyncio.sleep(7 if mins == 60 else 0)              # 两种场次的请求错开
        while True:
            try:
                await self._predict_step(loop, P, cfg, mins)
                P["errors"].pop("loop", None)
            except Exception as ex:
                P["errors"]["loop"] = f"{type(ex).__name__}: {ex}"
                log.exception("%s 分钟涨跌模拟盘出错", mins)
            await asyncio.sleep(20)

    async def _predict_official(self, run, P, mins, now):
        """问官方：已经结束、还没核对的场次谁赢了。刚结束的每轮都问，久的 10 分钟问一次，一轮最多 8 场。"""
        p, tried, changed, L = predict15, P.setdefault("tried", {}), False, mins * predict15.M
        rb = P.setdefault("rev", p.new_book())
        extra = [x for x in (P.get("flip"), P.get("alt")) if x]    # 涨跌页面的对比账本（别的页面没有）
        due = [r for r in set().union(p.unverified(P["book"], P["snaps"]), p.unverified(rb, []), *(p.unverified(x, []) for x in extra)) if now >= r + L
               and (r not in tried or now - tried[r] >= (0 if now < r + L + 15 * p.M else 10 * p.M))]
        for r in sorted(due, key=lambda r: (tried.get(r, 0), -r))[:8]:
            tried[r] = now
            try:
                ev = await run(p.event, r, mins)
                P["errors"].pop("official", None)
            except Exception as ex:
                P["errors"]["official"] = f"{type(ex).__name__}: {ex}"
                break
            if ev and ev["result"]:
                p.apply_official(P["book"], P["snaps"], r, ev["result"], now)
                p.apply_official(rb, [], r, ev["result"], now)
                for x in extra:
                    p.apply_official(x, [], r, ev["result"], now)
                u = next((u for u in P.get("used", []) if u[0] == r), None)
                if u and ev.get("ptb"):                          # 官方事后公布的开场价，用来核对我们用的开场价
                    P.setdefault("ptb", []).append([r, u[1], ev["ptb"], u[2]])
                tried.pop(r); changed = True
        return changed

    async def _predict_step(self, loop, P, cfg, mins):
        p, b, L = predict15, P["book"], mins * predict15.M
        run = lambda f, *a: loop.run_in_executor(None, f, *a)
        try:
            cs = await run(p.fetch_1m_recent)
            P["errors"].pop("price", None)
        except Exception as ex:
            P["errors"]["price"] = f"{type(ex).__name__}: {ex}"
            return
        now, by_t = int(time.time() * 1000), {c[0]: c for c in cs}
        rb = P.setdefault("rev", p.new_book(cfg["start_cash"]))  # 反向账本：同样的时刻买相反的一边
        changed = p.close_round(b, now, L, by_t) | p.close_round(rb, now, L, by_t)
        for x in P["snaps"][-10:]:                               # 没交易的场次也记下 Bitget 判的结果，用来对比
            f, e = by_t.get(x["round"]), by_t.get(x["round"] + L - p.M)
            if not x.get("bg") and f and e and now >= x["round"] + L + 30_000:
                x["bg"] = "涨" if e[2] >= f[1] else "跌"
                changed = True
        # 这一场
        rs = now // L * L
        first, done = by_t.get(rs), [c for c in cs if c[0] + p.M <= now]
        if now - cs[-1][0] > 2 * p.M:                            # 最新一根 K 线太旧：价格没更新，这一轮不算也不买
            P["errors"]["price"] = f"Bitget 价格延迟了 {(now - cs[-1][0]) // 1000} 秒，暂停买入"
            first = None
        if first and len(done) > 240:
            mkt = None
            try:
                ev = await run(p.event, rs, mins)
                if ev:
                    P["official"] = {k: ev[k] for k in ("title", "source", "rule")}
                    mkt = await run(p.market, rs, ev, mins)
                if mkt:
                    P["errors"].pop("market", None)
                else:
                    P["errors"]["market"] = "这一场没有卖单" if ev else "Polymarket 上没找到这一场"
            except Exception as ex:
                P["errors"]["market"] = f"{type(ex).__name__}: {ex}"
            p_start, p_now, px = first[1], cs[-1][2], "bitget"
            cl = self.chainlink.prices(rs, now)                  # 读得到就用官方同源的 Chainlink 价格
            if cl:
                p_start, p_now, px = *cl, "chainlink"
            used = P.setdefault("used", [])
            if used and used[-1][0] == rs:
                used[-1] = [rs, p_start, px]
            else:
                used.append([rs, p_start, px])
            sig = p.sigma_1m([c[2] for c in done[-241:]])
            left = (rs + L - now) / p.M
            prob = p.prob_up(p_start, p_now, sig, left)
            k = int((now - rs) // p.M)
            if k in (mins // 3, mins * 2 // 3) and mkt and not any(x["round"] == rs and x["k"] == k for x in P["snaps"][-4:]):
                P["snaps"].append(dict(round=rs, k=k, prob=round(prob, 4), up=mkt["up"][0], down=mkt["down"][0], result=None, px=px))
                changed = True
            if p.maybe_enter(b, now, rs, p_start, p_now, prob, mkt, cfg, L):
                b["open"].update(px=px, bg_start=first[1])
                p.enter_reverse(rb, b["open"], mkt, cfg)
                changed = True
            P["now"] = dict(round=rs, p_start=p_start, p_now=p_now, sigma=sig, left=round(left, 2), prob=round(prob, 4), market=mkt, t=now, px=px)
        if changed:
            self._predict_save(P, mins)
        if await self._predict_official(run, P, mins, now):
            self._predict_save(P, mins)

    async def _p15_calib_loop(self, every_s=6 * 3600):
        if self.args.demo:
            return
        loop = asyncio.get_running_loop()
        path = os.path.join(self.data_dir, "btc_1m.json")
        await asyncio.sleep(30)
        while True:
            try:
                try:
                    with open(path) as f:
                        cache = json.load(f)
                except (OSError, ValueError):
                    cache = None
                cs = await loop.run_in_executor(None, predict15.fetch_1m_history, 14, cache)
                with open(path + ".tmp", "w") as f:
                    json.dump(cs, f)
                os.replace(path + ".tmp", path)
                self.p15["calib"] = await loop.run_in_executor(None, predict15.calibrate, cs)
                self.p15["calib_t"] = int(time.time() * 1000)
                self.p15["errors"].pop("calib", None)
                self.p60["calib"] = await loop.run_in_executor(None, lambda: predict15.calibrate(cs, mins=60))
                self.p60["calib_t"] = int(time.time() * 1000)
            except Exception as ex:
                self.p15["errors"]["calib"] = f"{type(ex).__name__}: {ex}"
                log.warning("15 分钟预测：校准失败：%s", ex)
            await asyncio.sleep(every_s)

    # ------------------------------------------------------------ 双指标 1 小时模拟盘
    def _dual_update(self, key, cs, now):
        d = self.dual[key]
        done = [c for c in cs if c[0] + dual1h.H <= now]
        zl, t3, _ = dual1h.indicators(done)
        d["price"], d["light"] = cs[-1][4], [zl[-1], t3[-1]]
        return dual1h.advance(d["acc"], cs, now)

    async def _dual_loop(self):
        """每分钟拉一次 1 小时 K 线；有新走完的就按规则往下算。账本存 data/dual1h.json。"""
        loop = asyncio.get_running_loop()
        if self.args.demo:
            now = int(time.time() * 1000)
            for k, (seed, px, vol) in {"BTC": (3, 90000.0, 0.005), "GOLD": (8, 4200.0, 0.002)}.items():
                cs = dual1h.demo_candles(seed=seed, p=px, vol=vol)
                a = self.dual[k]["acc"]
                a["inst"] = dual1h.MARKETS[k]["insts"][0]
                dual1h.advance(a, cs[:500], now)
                self._dual_update(k, cs, now)
            return
        path = os.path.join(self.data_dir, "dual1h.json")
        if os.path.exists(path):
            try:
                with open(path) as f:
                    for k, v in json.load(f).items():
                        if k in self.dual:
                            self.dual[k]["acc"] = dict(dual1h.new_account(), **v)
            except (OSError, ValueError, AttributeError, TypeError):
                log.exception("双指标账本读不出来，原文件改名保留，从头记账")
                os.replace(path, f"{path}.bad-{int(time.time())}")
        while True:
            for k, m in dual1h.MARKETS.items():
                d, a = self.dual[k], self.dual[k]["acc"]
                last = None
                for inst in ([a["inst"]] if a["inst"] else m["insts"]):      # 选定合约后不再换，免得账对不上
                    try:
                        cs = await loop.run_in_executor(None, dual1h.fetch, inst)
                        a["inst"], last = inst, None
                        if self._dual_update(k, cs, int(time.time() * 1000) - 10_000):
                            with open(path + ".tmp", "w") as f:
                                json.dump({q: v["acc"] for q, v in self.dual.items()}, f)
                            os.replace(path + ".tmp", path)
                        break
                    except Exception as ex:
                        last = f"{inst}：{type(ex).__name__}: {ex}"
                if last and last != d["error"]:
                    log.warning("双指标模拟盘：%s", last)
                d["error"] = last
            await asyncio.sleep(60)

    # ------------------------------------------------------------ 涨跌跟随模拟盘
    async def _thresh_loop(self):
        """每 15 秒：这一场比开场价涨跌超过门槛就买同方向（票价读 Polymarket 卖一价），输赢只认官方结果。"""
        loop, T = asyncio.get_running_loop(), self.thresh
        if self.args.demo:
            for m in T:
                if m in thresh.FLIP_MINS:
                    T[m]["flip"] = predict15.new_book(thresh.START)
                T[m]["book"] = thresh.demo(m, flip_book=T[m].get("flip"))
                T[m]["alt"] = thresh.demo(m, th_mult=thresh.ALT)
                T[m]["alt"]["trades"] = T[m]["alt"]["trades"][-(len(T[m]["alt"]["trades"]) // 3):]
            return
        path = os.path.join(self.data_dir, "thresh.json")
        if os.path.exists(path):
            try:
                with open(path) as f:
                    saved = json.load(f)
                for m in T:
                    T[m]["book"] = dict(predict15.new_book(thresh.START), **saved[str(m)]["book"])
                    T[m]["skips"] = saved[str(m)].get("skips", {})
                    if saved[str(m)].get("live"):
                        T[m]["rev"] = dict(predict15.new_book(0.0), **saved[str(m)]["live"])
                    T[m]["lskips"] = saved[str(m)].get("lskips", {})
                    if saved[str(m)].get("alt"):
                        T[m]["alt"] = dict(predict15.new_book(thresh.START), **saved[str(m)]["alt"])
                    if saved[str(m)].get("flip"):
                        T[m]["flip"] = dict(predict15.new_book(thresh.START), **saved[str(m)]["flip"])
                self.thresh_cfg = thresh.clean_cfg(saved.get("cfg"))
            except (ValueError, KeyError, TypeError):
                log.exception("涨跌跟随账本读不出来，原文件改名保留，从头记账")
                os.replace(path, f"{path}.bad-{int(time.time())}")
        await asyncio.sleep(12)
        run = lambda f, *a: loop.run_in_executor(None, f, *a)
        while True:
            try:
                if await self._thresh_step(run):
                    self._thresh_save()
            except Exception:
                log.exception("涨跌跟随模拟盘出错")
            await asyncio.sleep(15)

    def _thresh_save(self):
        if self.args.demo:
            return
        path = os.path.join(self.data_dir, "thresh.json")
        out = {m: dict(book=P["book"], skips=dict(list(P["skips"].items())[-2000:]), live=P.get("rev"), flip=P.get("flip"), alt=P.get("alt"),
                       lskips=dict(list(P.get("lskips", {}).items())[-500:])) for m, P in self.thresh.items()}
        with open(path + ".tmp", "w") as f:
            json.dump(dict(out, cfg=self.thresh_cfg), f)
        os.replace(path + ".tmp", path)

    async def _thresh_step(self, run):
        p, cfg = predict15, self.thresh_cfg
        lv, acct = cfg["live"], None
        if lv["on"]:
            acct = polylive.load(self.data_dir)
            if not acct:
                lv["on"] = False                                   # 账户被删了：实盘自动关掉
        try:
            cs = await run(p.fetch_1m_recent)
        except Exception as ex:
            for P in self.thresh.values():
                P["errors"]["price"] = f"{type(ex).__name__}: {ex}"
            return False
        now, by_t, changed = int(time.time() * 1000), {c[0]: c for c in cs}, False
        fresh = now - cs[-1][0] <= 2 * p.M
        for mins, P in self.thresh.items():
            b, L, th = P["book"], mins * p.M, thresh.TH[mins]
            P["errors"].pop("price", None) if fresh else P["errors"].__setitem__("price", "Bitget 价格延迟，暂停买入")
            lb = P.setdefault("rev", p.new_book(0.0))              # 实盘账本（借用"rev"这个位置，官方结算会一并处理）
            changed |= p.close_round(b, now, L, by_t) | p.close_round(lb, now, L, by_t)
            fb = P.setdefault("flip", p.new_book(thresh.START)) if mins in thresh.FLIP_MINS else None   # 反手版：只模拟
            if fb:
                changed |= p.close_round(fb, now, L, by_t)
            ab = P.setdefault("alt", p.new_book(thresh.START))     # B 版：门槛低 10%，只模拟
            changed |= p.close_round(ab, now, L, by_t)
            rs = now // L * L
            first = by_t.get(rs)
            if first and fresh:
                p_start, p_now = first[1], cs[-1][2]
                P["now"] = dict(round=rs, move=round((p_now / p_start - 1) * 100, 4), th=round(th * 100, 3), t=now)
                side = thresh.signal(b, now, rs, L, p_start, p_now, th) if cfg["on"][str(mins)] else None   # 关掉的周期不买，已买的照常结算
                aside = thresh.signal(ab, now, rs, L, p_start, p_now, th * thresh.ALT) if cfg["on"][str(mins)] else None
                if aside:
                    try:
                        ev = await run(p.event, rs, mins)
                        amkt = await run(p.market, rs, ev, mins, aside) if ev else None
                        if amkt and thresh.enter(ab, now, rs, L, aside, p_start, p_now, amkt, cfg["stake"], thresh.FEE_RATE[mins]) is None:
                            changed = True
                    except Exception:
                        pass                                       # 读不到就下一轮再试
                fo = fb["open"] if fb else None
                if fo and fo["round"] == rs and thresh.need_flip(fo, now, L, p_start, p_now):
                    try:                                           # 方向错了：卖掉，买反方向
                        ev = await run(p.event, rs, mins)
                        other = "down" if fo["side"] == "up" else "up"
                        q1, q2 = (await run(p.quotes, ev, fo["side"]), await run(p.quotes, ev, other)) if ev else ({}, {})
                        fwhy = thresh.flip(fo, now, q1.get("bid"), q2.get("ask"), thresh.FEE_RATE[mins])
                    except Exception as ex:
                        fwhy = f"读不到盘口：{type(ex).__name__}"
                    if fwhy:
                        fo["flip_fail"] = fo.get("flip_fail", 0) + 1; fo["flip_why"] = fwhy
                    changed = True
                if side and cfg["day_stop"] and thresh.lost_24h(b, now) >= cfg["day_stop"]:
                    changed |= P["skips"].get(str(rs)) != "24 小时亏损到上限"
                    P["skips"][str(rs)] = "24 小时亏损到上限"
                elif side:
                    why = "读不到票价"
                    try:
                        ev = await run(p.event, rs, mins)
                        mkt = await run(p.market, rs, ev, mins, side) if ev else None
                        if ev and not mkt:
                            why = "这一边没有人卖"
                        if mkt:
                            why = thresh.enter(b, now, rs, L, side, p_start, p_now, mkt, cfg["stake"], thresh.FEE_RATE[mins])
                            if not why and fb:
                                thresh.flip_follow(fb, b["open"])
                            lwhy = thresh.live_ready(lb, now, rs, lv, mins) if not why else ""
                            if lwhy is None:                       # 模拟买了，实盘也开着：真的下单
                                lb["last_round"] = rs              # 先记下"这一场试过了"，不管成不成都不再重复下单
                                fill = await run(polylive.buy, acct, mkt["slug"], side, lv["stakes"][str(mins)], min(0.98, mkt[side][0] + 0.01))
                                if fill["ok"]:
                                    thresh.live_open(lb, now, rs, L, side, p_start, p_now, mkt["slug"], fill)
                                else:
                                    lwhy = fill["error"]
                                    log.warning("实盘下单没成：%s 分钟 %s：%s", mins, rs, lwhy)
                                changed = True
                            if lwhy:
                                P.setdefault("lskips", {})[str(rs)] = lwhy
                        P["errors"].pop("market", None)
                    except Exception as ex:
                        P["errors"]["market"] = f"{type(ex).__name__}: {ex}"
                    if why:
                        changed |= P["skips"].get(str(rs)) != why
                        P["skips"][str(rs)] = why                # 触发了但没买成，记下原因
                    else:
                        P["skips"].pop(str(rs), None)
                        changed = True
            changed |= await self._predict_official(run, P, mins, now)
            # 实盘赢了的：自动领回余额（要填了 Relayer API Key；一轮只领一笔，不耽误下单）
            due = thresh.to_claim(lb, now)
            if due:
                acct = acct or polylive.load(self.data_dir)
                if acct and acct.get("relayer_key"):
                    t = due[0]
                    t["claim_t"], t["claim_n"] = now, t.get("claim_n", 0) + 1
                    r = await run(polylive.redeem, acct, t["asset"])
                    if r["ok"]:
                        t["claimed"] = True
                        t.pop("claim_err", None)
                    else:
                        t["claim_err"] = r["error"]
                        log.warning("实盘领取没成（第 %s 次）：%s", t["claim_n"], r["error"])
                    changed = True
        return changed

    async def api_thresh(self, req):
        out = {}
        for m, P in self.thresh.items():
            why = {}
            for v in P["skips"].values():
                why[v] = why.get(v, 0) + 1
            lsk = list(P.get("lskips", {}).items())
            out[m] = dict(thresh.summary(P["book"]), alt=thresh.alt_summary(P["alt"], P["book"]) if P.get("alt") else None, flip=thresh.flip_summary(P["flip"], P["book"]) if m in thresh.FLIP_MINS and P.get("flip") else None, errors=P["errors"], skips=why,
                          live=dict(thresh.summary(P.get("rev") or predict15.new_book(0.0)), sim=thresh.same_rounds(P.get("rev") or predict15.new_book(0.0), P["book"]), last_skip=lsk[-1][1] if lsk else None,
                                    last_skip_round=int(lsk[-1][0]) if lsk else None, skipped=len(lsk),
                                    claim_err=next((t["claim_err"] for t in (P.get("rev") or {}).get("trades", [])[::-1] if t.get("claim_err") and not t.get("claimed")), None),
                                    lost_24h=round(thresh.lost_24h(P.get("rev") or predict15.new_book(0.0), int(time.time() * 1000)), 2)))
        ok, warn = polylive.can_set(req, self.has_password)
        live = dict(ready=True, local=ok, warn=warn, account=polylive.public(polylive.load(self.data_dir)),
                    note="实盘开着的时候：模拟盘每买一笔，就用这个账户真的买一笔（金额按下面的实盘设置）。关着的时候只模拟。")
        return web.json_response(dict(books=out, cfg=self.thresh_cfg, live=live, mode="demo" if self.args.demo else "live", now=int(time.time() * 1000)))

    async def api_thresh_config(self, req):
        """保存页面上的设置（包括实盘开关和金额）。这里不接收也不保存私钥。"""
        try:
            d = await req.json()
        except ValueError:
            return web.json_response(dict(error="格式不对"), status=400)
        new = thresh.clean_cfg(dict(on=d.get("on"), stake=d.get("stake"), day_stop=d.get("day_stop"), live=d.get("live")) if isinstance(d, dict) else {})
        if new["live"]["on"] and not polylive.load(self.data_dir):
            return web.json_response(dict(error="还没有保存 Polymarket 账户，不能开实盘"), status=400)
        if new["live"]["on"] != self.thresh_cfg["live"]["on"]:
            log.warning("实盘%s（每笔 %s U，24 小时亏损上限 %s U）", "开启" if new["live"]["on"] else "关闭", new["live"]["stakes"], new["live"]["day_stop"])
        self.thresh_cfg = new
        self._thresh_save()
        return web.json_response(dict(ok=True, cfg=self.thresh_cfg))

    async def api_live_account(self, req):
        """保存 / 删除 Polymarket 账户。私钥不会被任何接口发回。"""
        ok, warn = polylive.can_set(req, self.has_password)
        if not ok:
            return web.json_response(dict(error=warn), status=403)
        try:
            d = await req.json()
        except ValueError:
            return web.json_response(dict(error="格式不对"), status=400)
        if isinstance(d, dict) and d.get("remove"):
            polylive.remove(self.data_dir)
            self.thresh_cfg["live"]["on"] = False                  # 账户删了，实盘跟着关
            self._thresh_save()
            return web.json_response(dict(ok=True, account=polylive.public(None), cfg=self.thresh_cfg))
        acct, err = polylive.clean(d)
        if err:
            return web.json_response(dict(error=err), status=400)
        polylive.save(self.data_dir, acct)
        return web.json_response(dict(ok=True, account=polylive.public(acct)))

    async def api_live_test(self, req):
        """测试连接：登录一次、读余额。不下单。"""
        ok, warn = polylive.can_set(req, self.has_password)
        if not ok:
            return web.json_response(dict(error=warn), status=403)
        acct = polylive.load(self.data_dir)
        if not acct:
            return web.json_response(dict(error="还没有保存账户"), status=400)
        return web.json_response(await asyncio.get_running_loop().run_in_executor(None, polylive.test, acct))

    async def api_dual1h(self, req):
        now, out = int(time.time() * 1000), {}
        for k, d in self.dual.items():
            a = d["acc"]
            cv = a["curve"][::max(1, len(a["curve"]) // 1500)]
            if a["curve"] and cv[-1] is not a["curve"][-1]:
                cv = cv + [a["curve"][-1]]
            out[k] = dict(name=dual1h.MARKETS[k]["name"], bt=dual1h.MARKETS[k]["bt"], price=d["price"], light=d["light"],
                          error=d["error"], summary=dual1h.summary(a, d["price"], now), pos=a["pos"], pending=a["pending"],
                          upnl=round(dual1h.equity(a, d["price"]) - a["cash"], 2) if a["pos"] and d["price"] else None,
                          curve=[[t, round((e / dual1h.START_CASH - 1) * 100, 2), round((p / a["start_price"] - 1) * 100, 2)]
                                 for t, e, p in cv],
                          trades=a["trades"][-60:][::-1])
        return web.json_response(dict(markets=out, now=now, mode="demo" if self.args.demo else "live"))

    async def api_predict60(self, req):
        return self._predict_json(self.p60, self._p60_cfg(), 60)

    async def api_predict15(self, req):
        return self._predict_json(self.p15, self._p15_cfg(), 15)

    def _predict_json(self, P, cfg, mins):
        rb = P.get("rev") or predict15.new_book(cfg["start_cash"])
        cs = [x for x in P["snaps"] if x.get("px") == "chainlink"]
        ct = [t for t in P["book"]["trades"] if t.get("px") == "chainlink" and t.get("src") == "官方"]
        diff = {k: [abs(a - o) for _, a, o, px in P.get("ptb", []) if px == k] for k in ("chainlink", "bitget")}
        cl = dict(live=predict15.snapshot_stats(cs), trades=len(ct), wins=sum(t["win"] for t in ct), pnl=round(sum(t["pnl"] for t in ct), 2),
                  status=self.chainlink.status(int(time.time() * 1000)),
                  ptb={k: [len(v), round(sum(v) / len(v), 2)] for k, v in diff.items() if v})
        b = P["book"]
        return web.json_response(dict(now=P["now"], stats=predict15.book_stats(b), open=b["open"],
                                      trades=b["trades"][-40:][::-1], curve=b["curve"][-3000:],
                                      start_cash=b["start_cash"], live=predict15.snapshot_stats(P["snaps"]),
                                      calib=P["calib"], calib_t=P["calib_t"], errors=P["errors"], cfg=cfg, mins=mins, official=P.get("official"), chainlink=cl,
                                      compare=predict15.compare(b, rb, mins),
                                      checks=predict15.check_stats(b, P["snaps"]), waiting=b.get("waiting", []),
                                      server_now=int(time.time() * 1000), mode="demo" if self.args.demo else "live"))

    async def api_sentiment(self, req):
        S, now = self.sent, int(time.time() * 1000)
        out = {}
        for src, name in sentiment.SOURCES.items():
            a = S["acc"][src]
            px = S["price"]
            r = S["ratios"].get(src, [])
            ma = [sum(v for _, v in r[i - 23:i + 1]) / 24 for i in range(23, len(r))]
            out[src] = dict(name=name, summary=sentiment.summary(a, px, now) if px else dict(running=False),
                            curve=[[t, round((e / a["start_cash"] - 1) * 100, 2), round((p / a["start_price"] - 1) * 100, 2)]
                                   for t, e, p in a["curve"]] if a["start_price"] else [],
                            trades=a["trades"][-60:][::-1],
                            ratios=[[t, v, round(m, 4)] for (t, v), m in zip(r[23:], ma)][-24 * 7:],
                            replay=S["replay"].get(src), error=S["errors"].get(src))
        return web.json_response(dict(sources=out, price=S["price"], errors=S["errors"], replay_t=S["replay_t"],
                                      now=now, mode="demo" if self.args.demo else "live"))

    async def api_bitget(self, req):
        bc = self.cfg.get("bitget_funding", {})
        now = int(time.time() * 1000)
        rk = bitget_funding.ranking(self.bg["raw"], now, bc.get("min_volume_usd", 1e6), bc.get("top", 15))
        return web.json_response(dict(ranking=rk, ranking_t=self.bg["raw_t"], study=self.bg["study"],
                                      study_t=self.bg["study_t"], error=self.bg["error"], now=now,
                                      mode="demo" if self.args.demo else "live"))

    # ------------------------------------------------------------ API
    def funding_rows(self):
        e, now = self.engine, int(time.time() * 1000)
        if not e:
            return []
        rows = []
        for s in self.symbols:
            if self.args.demo:
                cur = self.fdemo_cur.get(s, {})
            else:
                cur = {v: (f[0], f[1], f[2]) if (f := e.funding_rates.get((v, s))) else None
                       for v in ("okx", "bitget")}
            st = e.syms.get(s)
            spread = 2 * st.cur["exit_cost"] if st and st.cur else None
            r = funding_diff.compute(s, cur, self.fhist.get(s), now, e.fee_rt,
                                     spread if spread is not None else 4.0, e.leverage)
            r["spread_known"] = spread is not None
            r["candidate"] = funding_diff.is_candidate(r)
            rows.append(r)
        rows.sort(key=lambda r: (not r["candidate"], -(r.get("apr_pct") if r.get("apr_pct") is not None else -1e9)))
        return rows

    async def api_funding(self, req):
        if not self.engine:
            return web.json_response({"loading": True})
        e = self.engine
        rows = self.funding_rows()
        return web.json_response(dict(rows=rows, updated=self.fhist_t, now=int(time.time() * 1000), fee_rt=e.fee_rt,
                                      leverage=e.leverage, notional=e.notional,
                                      mode="demo" if self.args.demo else "live"))

    async def index(self, req):
        return web.FileResponse(os.path.join(ROOT, "static", "index.html"))

    async def api_state(self, req):
        if not self.engine:
            return web.json_response({"loading": True})
        s = self.engine.state()
        s["mode"] = "demo" if self.args.demo else "live"
        return web.json_response(s)

    async def api_spread(self, req):
        h = self.engine and self.engine.spread_history(req.query.get("sym", ""))
        if h is None:
            raise web.HTTPNotFound()
        return web.json_response(h)

    async def api_trades(self, req):
        return web.json_response(self.engine.recent_trades(int(req.query.get("n", 100))) if self.engine else [])

    async def api_system(self, req):
        size = 0
        files = 0
        for f in os.listdir(self.data_dir):
            p = os.path.join(self.data_dir, f)
            if f == "_split":
                continue
            if os.path.isfile(p):
                size += os.path.getsize(p)
                files += 1
        du = shutil.disk_usage(self.data_dir)
        return web.json_response(dict(
            mode="demo" if self.args.demo else "live", uptime_s=int(time.time() - self.started),
            symbols=self.symbols, skipped=self.skipped,
            universe_mode=self.cfg.get("universe", {}).get("mode", "list"),
            volumes={s: round(self.volumes[s]) for s in self.symbols if s in self.volumes},
            keep_days=self.cfg.get("keep_days", 30),
            feed_lag_ms={v: round(x) for v, x in self.engine.lag_excess.items()} if self.engine else {},
            connected=self.stats.connected, msg_rate=self.msg_rate, total=self.stats.total,
            last_error=self.stats.last_error, data_dir=self.data_dir, data_mb=round(size / 1e6, 1),
            data_files=files, disk_free_gb=round(du.free / 1e9, 1),
            alerts=dict(configured=self.alerter.configured, channel=self.alerter.channel_name, daily_hour=self.alerter.daily_hour,
                        recent=[dict(t=t, title=ti, ok=ok, msg=m) for t, ti, ok, m in self.alerter.recent]),
        ))

    async def api_alert_test(self, req):
        ok, msg = await self.alerter.send("🔔 测试消息", ["> 收到这条说明消息提醒已经配置好了"])
        return web.json_response({"ok": ok, "msg": msg, "error": msg}, status=200 if ok else 400)

    async def api_config_get(self, req):
        return web.json_response(self.cfg)

    async def api_config_post(self, req):
        try:
            new = apply_defaults(await req.json())
            validate_config(new)
        except Exception as e:
            return web.json_response({"ok": False, "error": str(e)}, status=400)
        restart = [s.upper() for s in new["symbols"]] != [s.upper() for s in self.cfg["symbols"]] or \
            new.get("okx_channel") != self.cfg.get("okx_channel") or \
            new.get("universe") != self.cfg.get("universe") or new.get("keep_days") != self.cfg.get("keep_days")
        tmp = self.config_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(new, f, ensure_ascii=False, indent=2)
        if os.path.exists(self.config_path):
            shutil.copyfile(self.config_path, self.config_path + ".bak")    # 留一份上一次的配置
        os.replace(tmp, self.config_path)
        self.cfg = new
        self.engine.reload(new)
        self.alerter.reload(new)
        return web.json_response({"ok": True, "restart_needed": restart})

    async def api_backtest_get(self, req):
        has = os.path.exists(os.path.join(self.data_dir, "report.html"))
        return web.json_response(dict(self.bt, has_report=has))

    async def api_backtest_post(self, req):
        if self.bt["state"] == "running":
            return web.json_response({"ok": False, "error": "回测正在运行"}, status=409)
        self.recorder.flush()
        self.bt = dict(state="running", started=time.time(), finished=None, log="")
        asyncio.create_task(self._run_backtest())
        return web.json_response({"ok": True})

    async def _run_backtest(self):
        proc = await asyncio.create_subprocess_exec(
            sys.executable, os.path.join(ROOT, "analyze.py"), "--config", self.config_path,
            "--data", self.data_dir, "--out", os.path.join(self.data_dir, "report.csv"),
            "--html", os.path.join(self.data_dir, "report.html"),
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT, cwd=ROOT)
        out, _ = await proc.communicate()
        self.bt.update(state="done" if proc.returncode == 0 else "error", finished=time.time(),
                       log=out.decode(errors="replace")[-6000:])
        if proc.returncode == 0:
            self.engine.load_thresholds()

    async def report(self, req):
        p = os.path.join(self.data_dir, "report.html")
        if not os.path.exists(p):
            return web.Response(text="<body style='background:#191919;color:#9c9c9c;font-family:sans-serif;"
                                     "padding:40px'>还没有回测报告。点上面的「运行回测」。</body>",
                                content_type="text/html")
        return web.FileResponse(p)

    async def reset_paper(self, req):
        self.engine.reset_trades()
        return web.json_response({"ok": True})


DEFAULTS = {
    "paper": {"fee_scenario": "双吃单", "default_entry_bps": 8, "use_backtest_thresholds": True},
    "backtest": {"stop_loss_bps": 50, "max_basis_bps": 200, "min_hours": 24, "confirm_ms": 1000,
                 "max_daily_loss_bps": 100, "funding_block_before_min": 5, "funding_block_after_min": 2,
                 "quote_max_age_ms": 60000, "max_feed_lag_ms": 1500, "min_trade_frac": 0.25,
                 "max_funding_pay_bps": 10, "stop_cooldown_min": 30, "max_open_positions": 15,
                 "min_trades_half": 5},
    "alerts": {"daily_hour": 9, "tz_offset_h": 8, "conn_down_min": 5, "early_diff_bps": 30, "cooldown_h": 12},
    "bitget_funding": {"min_volume_usd": 1000000, "top": 15, "threshold_pct": 0.1, "taker_rt_bps": 12},
    "sentiment": {"taker_bps": 6},
    "predict60": {"stake": 50, "start_cash": 2000, "min_edge": 0.05, "min_left": 8, "max_left": 48, "fee_pct": 1.5},
    "predict15": {"stake": 50, "start_cash": 2000, "min_edge": 0.05, "min_left": 2, "max_left": 12, "fee_pct": 1.5},
    "breakout": {"years": 10, "fee_bps_rt": 20, "slip_bps": 5, "stocks": [], "slots": 5},
    "universe": {"mode": "list", "min_volume_usd": 3000000, "max_symbols": 60, "exclude": [], "include": []},
}


def apply_defaults(c):
    """旧版本的 config.json 缺少新参数时补上默认值，这样 git pull 后不用手动改配置。"""
    for sec, vals in DEFAULTS.items():
        c.setdefault(sec, {})
        for k, v in vals.items():
            c[sec].setdefault(k, v)
    c.setdefault("keep_days", 30)
    return c


def validate_config(c):
    if not isinstance(c.get("symbols"), list) or not c["symbols"]:
        raise ValueError("symbols 必须是非空列表")
    if not all(isinstance(s, str) and s.isalnum() for s in c["symbols"]):
        raise ValueError("品种名只能是字母数字，例如 SOL")
    for v in ("okx", "bitget"):
        for k in ("maker", "taker"):
            x = c["fees_bps"][v][k]
            if not isinstance(x, (int, float)) or not -5 <= x <= 50:
                raise ValueError(f"{v} {k} 手续费不合理: {x}")
    bt = c["backtest"]
    need = {"grid_ms": (50, 5000), "latency_ms": (0, 10000),
            "quote_max_age_ms": (1000, 600000), "max_feed_lag_ms": (100, 60000), "min_trade_frac": (0.01, 1),
            "max_funding_pay_bps": (0, 10000), "stop_cooldown_min": (0, 1440), "max_open_positions": (1, 500),
            "min_trades_half": (0, 1000),
            "mean_halflife_min": (1, 1440), "warmup_min": (0, 1440), "max_hold_min": (1, 10080),
            "notional_usd_per_leg": (10, 10_000_000), "leverage": (1, 20),
            "stop_loss_bps": (0, 10000), "max_basis_bps": (10, 100000), "confirm_ms": (0, 60000),
            "max_daily_loss_bps": (0, 10000), "funding_block_before_min": (0, 120),
            "funding_block_after_min": (0, 120)}
    for k, (lo, hi) in need.items():
        if not isinstance(bt.get(k), (int, float)) or not lo <= bt[k] <= hi:
            raise ValueError(f"backtest.{k} 应在 {lo}–{hi} 之间")
    g = bt.get("entry_bps_grid")
    if not isinstance(g, list) or not g or not all(isinstance(x, (int, float)) and x > 0 for x in g):
        raise ValueError("entry_bps_grid 必须是正数列表")
    u = c.get("universe", {})
    if u.get("mode", "list") not in ("auto", "list"):
        raise ValueError("universe.mode 只能是 auto 或 list")
    if not isinstance(u.get("max_symbols", 60), int) or not 1 <= u.get("max_symbols", 60) <= 150:
        raise ValueError("最多品种数应在 1–150 之间")
    if not isinstance(u.get("min_volume_usd", 3e6), (int, float)) or u.get("min_volume_usd", 3e6) < 0:
        raise ValueError("最低成交额不能为负")
    for k in ("exclude", "include"):
        if not isinstance(u.get(k, []), list) or not all(isinstance(x, str) and x.isalnum() for x in u.get(k, [])):
            raise ValueError(f"universe.{k} 必须是品种名列表")
    if not isinstance(c.get("keep_days", 30), (int, float)) or not 1 <= c.get("keep_days", 30) <= 365:
        raise ValueError("数据保留天数应在 1–365 之间")
    p = c.get("paper", {})
    if not isinstance(p.get("default_entry_bps", 25), (int, float)) or p.get("default_entry_bps", 25) <= 0:
        raise ValueError("default_entry_bps 必须是正数")


def auth_middleware(password):
    @web.middleware
    async def mw(req, handler):
        if password:
            h = req.headers.get("Authorization", "")
            ok = False
            if h.startswith("Basic "):
                try:
                    _, pw = base64.b64decode(h[6:]).decode().split(":", 1)
                    ok = hmac.compare_digest(pw, password)
                except Exception:
                    ok = False
            if not ok:
                return web.Response(status=401, headers={"WWW-Authenticate": 'Basic realm="perp-arb"'})
        if req.method == "POST" and req.headers.get("X-Perp-Arb") != "1":
            # 别的网站的页面发不出带自定义请求头的请求，这样它们就没法借你已登录的浏览器来改参数
            return web.Response(status=403, text="missing X-Perp-Arb header")
        return await handler(req)
    return mw


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default=os.path.join(ROOT, "config.json"))
    ap.add_argument("--data", help="数据目录，默认 data（演示模式 data_demo）")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8080)
    ap.add_argument("--demo", action="store_true", help="用模拟行情，不连交易所")
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")

    password = os.environ.get("PERP_ARB_PASSWORD", "")
    if args.host not in ("127.0.0.1", "localhost") and not password:
        raise SystemExit("对外开放（--host 不是 127.0.0.1）时必须设置环境变量 PERP_ARB_PASSWORD")

    a = App(args)
    app = web.Application(middlewares=[auth_middleware(password)])
    app.on_startup.append(a.start_feeds)
    app.on_cleanup.append(a.stop_feeds)
    app.add_routes([
        web.get("/", a.index),
        web.get("/api/state", a.api_state),
        web.get("/api/spread", a.api_spread),
        web.get("/api/trades", a.api_trades),
        web.get("/api/system", a.api_system),
        web.get("/api/funding", a.api_funding),
        web.get("/api/bitget", a.api_bitget),
        web.get("/api/breakout", a.api_breakout),
        web.get("/api/sentiment", a.api_sentiment),
        web.get("/api/predict15", a.api_predict15),
        web.get("/api/predict60", a.api_predict60),
        web.get("/api/dual1h", a.api_dual1h),
        web.get("/api/thresh", a.api_thresh),
        web.post("/api/breakout/run", a.api_breakout_run),
        web.post("/api/alert/test", a.api_alert_test),
        web.get("/api/config", a.api_config_get),
        web.post("/api/config", a.api_config_post),
        web.post("/api/thresh/config", a.api_thresh_config),
        web.post("/api/live/account", a.api_live_account),
        web.post("/api/live/test", a.api_live_test),
        web.get("/api/backtest", a.api_backtest_get),
        web.post("/api/backtest", a.api_backtest_post),
        web.post("/api/paper/reset", a.reset_paper),
        web.get("/report", a.report),
    ])
    web.run_app(app, host=args.host, port=args.port, print=lambda *_: log.info(
        "控制台已启动：http://%s:%d", args.host, args.port))


if __name__ == "__main__":
    main()
