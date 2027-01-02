"""
自测：不联网，验证消息解析和回测里的盈亏计算。
  python selftest.py
"""
import json
import os
import tempfile

import numpy as np
import pandas as pd

import analyze
from collector import parse_bitget, parse_okx

P = dict(grid_ms=200, latency_ms=0, stale_ms=2000, mean_halflife_min=30, warmup_min=60,
         max_hold_min=240, notional_usd_per_leg=1000, leverage=2)


def write_bbo(path, t_ms, okx_mid, bg_mid, half_spread_bps=0.0):
    rows = []
    for v, mid in (("okx", okx_mid), ("bitget", bg_mid)):
        h = mid * half_spread_bps / 1e4
        rows.append(pd.DataFrame(dict(ts_local_ms=t_ms, venue=v, symbol="TEST", bid=mid - h,
                                      bid_sz_usd=50000, ask=mid + h, ask_sz_usd=50000, ts_exch_ms=t_ms)))
    pd.concat(rows).sort_values("ts_local_ms").to_csv(path, index=False)


def test_parsers():
    okx = json.dumps({"arg": {"channel": "bbo-tbt", "instId": "SOL-USDT-SWAP"},
                      "data": [{"asks": [["150.12", "30", "0", "3"]], "bids": [["150.10", "20", "0", "2"]],
                                "ts": "1700000000000"}]})
    r = parse_okx(okx, {"SOL": 1.0})
    assert r[0][0] == "SOL" and r[0][1] == 150.10 and r[0][3] == 150.12
    assert abs(r[0][2] - 150.10 * 20) < 1e-6          # 张数 × ctVal × 价格
    bg = json.dumps({"action": "snapshot", "arg": {"instType": "USDT-FUTURES", "channel": "books1",
                                                   "instId": "SOLUSDT"},
                     "data": [{"asks": [["150.13", "5.5"]], "bids": [["150.09", "2"]], "ts": "1700000000001"}]})
    r = parse_bitget(bg)
    assert r[0][0] == "SOL" and r[0][1] == 150.09 and abs(r[0][4] - 150.13 * 5.5) < 1e-6
    assert parse_okx("pong", {}) == [] and parse_bitget("pong") == []
    assert parse_okx(json.dumps({"event": "subscribe", "arg": {}}), {}) == []
    print("消息解析 OK")


def test_square_wave():
    """basis 每 10 分钟在 0 和 +30 bps 之间切换，盘口无价差：每个循环应该正好赚 30 bps。"""
    n = 6 * 3600 * 5                                   # 6 小时，200ms 一个点
    t = 1_700_000_000_000 + np.arange(n) * 200
    bg = np.full(n, 100.0)
    up = ((np.arange(n) * 200 // 600_000) % 2) == 1
    okx = bg * (1 + np.where(up, 30e-4, 0.0))
    with tempfile.TemporaryDirectory() as d:
        write_bbo(os.path.join(d, "bbo_x.csv"), t, okx, bg)
        g = analyze.build_grid(analyze.load_bbo(d), 200, 2000)
        tr = analyze.run_symbol(g, entry_bps=10, p=P)
    assert len(tr) > 20, len(tr)
    full = tr.iloc[:-1]                                # 最后一笔在数据结尾被强制平仓
    assert np.allclose(full["gross_bps"], 30, atol=0.2), full["gross_bps"].describe()
    assert set(tr["dir"]) == {"A", "B"}
    s = analyze.summarize(tr, days=(n * 0.2 - 3600) / 86400, fee_rt_bps=22, p=P)
    print(f"方波测试 OK：{len(tr)} 笔，每笔毛利 {full['gross_bps'].mean():.2f} bps，"
          f"扣 22bps 后年化 {s['apr_pct']:.0f}%")


def test_costs_only():
    """basis 恒定，盘口各有 2bps 半价差：不应该开任何仓（没有可赚的偏离）。"""
    n = 3 * 3600 * 5
    t = 1_700_000_000_000 + np.arange(n) * 200
    mid = np.full(n, 100.0)
    with tempfile.TemporaryDirectory() as d:
        write_bbo(os.path.join(d, "bbo_x.csv"), t, mid * (1 + 5e-4), mid, half_spread_bps=2)
        g = analyze.build_grid(analyze.load_bbo(d), 200, 2000)
        tr = analyze.run_symbol(g, entry_bps=4, p=P)
    assert len(tr) == 0, tr
    print("恒定价差测试 OK：不开仓")


def test_latency_hurts():
    """有延迟时，按晚到的价格成交，毛利只能变少不能变多。"""
    rng = np.random.default_rng(0)
    n = 12 * 3600 * 5
    t = 1_700_000_000_000 + np.arange(n) * 200
    bg = 100 * np.exp(np.cumsum(rng.normal(0, 2e-5, n)))
    x = np.zeros(n)
    for i in range(1, n):                              # OU 过程，std 约 8bps
        x[i] = x[i - 1] * 0.999 + rng.normal(0, 0.36)
    okx = bg * (1 + (3 + x) * 1e-4)
    with tempfile.TemporaryDirectory() as d:
        write_bbo(os.path.join(d, "bbo_x.csv"), t, okx, bg, half_spread_bps=0.5)
        g = analyze.build_grid(analyze.load_bbo(d), 200, 2000)
        fast = analyze.run_symbol(g, 8, dict(P, latency_ms=0))
        slow = analyze.run_symbol(g, 8, dict(P, latency_ms=2000))
    assert fast["gross_bps"].mean() > slow["gross_bps"].mean()
    print(f"延迟测试 OK：0ms 每笔 {fast['gross_bps'].mean():.2f} bps，"
          f"2s 延迟每笔 {slow['gross_bps'].mean():.2f} bps")


def test_recorder():
    """同一品种 100ms 内多次更新只写最后一个；价格没变 1 秒内不重复写；切文件后后台压缩。"""
    import gzip
    import time
    import collector
    with tempfile.TemporaryDirectory() as d:
        r = collector.Recorder(d)
        for px in (10.0, 10.1, 10.2):
            r.bbo("okx", "SOL", px, 100, px + 0.01, 100, 0)
        r.bbo("bitget", "SOL", 9.9, 100, 9.91, 100, 0)
        r.drain()
        r.bbo("okx", "SOL", 10.2, 999, 10.2 + 0.01, 999, 0)  # 价格没变 → 不写
        r.drain()
        r.flush()
        df = pd.read_csv(r.f.name)
        assert len(df) == 2 and df[df.venue == "okx"]["bid"].iloc[0] == 10.2, df
        old = r.f.name
        r._hour = lambda: "20991231_23"                     # 模拟跨小时
        r.bbo("okx", "SOL", 10.3, 100, 10.31, 100, 0)
        r.drain()
        for _ in range(50):
            if os.path.exists(old + ".gz") and not os.path.exists(old):
                break
            time.sleep(0.05)
        assert os.path.exists(old + ".gz") and not os.path.exists(old)
        with gzip.open(old + ".gz", "rt") as f:
            assert len(f.read().strip().splitlines()) == 3
        assert len(analyze.bbo_files(d)) == 2
    print("写盘测试 OK：合并写入、去重、后台压缩")


def test_discover():
    """自动选币：取两边都有、成交额达标的币，按较小一边排序；exclude / include 生效。"""
    import collector
    okx = {"data": [{"instId": f"{s}-USDT-SWAP", "volCcy24h": str(v), "last": "1"} for s, v in
                    (("BTC", 9e9), ("ETH", 5e9), ("WIF", 8e7), ("TINY", 1e5), ("ONLYOKX", 5e8))]
                   + [{"instId": "BTC-USD-SWAP", "volCcy24h": "1e12", "last": "1"}]}
    bg = {"data": [{"symbol": f"{s}USDT", "usdtVolume": str(v)} for s, v in
                   (("BTC", 4e9), ("ETH", 6e9), ("WIF", 2e7), ("TINY", 1e9), ("ONLYBG", 5e8))]}
    orig = collector.http_json
    collector.http_json = lambda url, timeout=10: okx if "okx" in url else bg
    try:
        syms, vol = collector.discover_symbols(min_volume_usd=1e7, max_symbols=10)
        assert syms == ["ETH", "BTC", "WIF"], syms           # ETH 较小一边 5e9 > BTC 4e9
        assert vol["TINY"] == 1e5
        syms, _ = collector.discover_symbols(1e7, 10, exclude=["eth"], include=["TINY", "NOPE"])
        assert syms == ["BTC", "WIF", "TINY"], syms
        syms, _ = collector.discover_symbols(1e7, 1)
        assert syms == ["ETH"]
        for x in bg["data"]:                              # WIF 在 Bitget 的价格是 OKX 的 1000 倍
            x["lastPr"] = "1000" if x["symbol"] == "WIFUSDT" else "1"
        syms, _ = collector.discover_symbols(1e7, 10)
        assert syms == ["ETH", "BTC"], syms
    finally:
        collector.http_json = orig
    print("自动选币测试 OK")


def _ramp_case(stop_bps, max_basis=200, base_bps=0.0):
    """预热后 OKX 先比 Bitget 贵 40 bps（触发开仓），然后价差一路扩大到 160 bps，不回归。"""
    n = 4 * 3600 * 5
    t = 1_700_000_000_000 + np.arange(n) * 200
    bg = np.full(n, 100.0)
    k = np.arange(n)
    warm_end = 3600 * 5
    dev = np.where(k < warm_end, 0.0, 40 + 120 * np.clip((k - warm_end) / (3600 * 5), 0, 1))
    okx = bg * (1 + (base_bps + dev) * 1e-4)
    with tempfile.TemporaryDirectory() as d:
        write_bbo(os.path.join(d, "bbo_x.csv"), t, okx, bg)
        g = analyze.build_grid(analyze.load_bbo(d), 200, 2000)
        return analyze.run_symbol(g, 25, dict(P, stop_loss_bps=stop_bps, max_basis_bps=max_basis))


def test_stop_loss_backtest():
    no_stop = _ramp_case(0)
    with_stop = _ramp_case(50)
    worst_no, worst_stop = no_stop["gross_bps"].min(), with_stop["gross_bps"].min()
    assert worst_no < -100, worst_no                 # 不止损：一直扛到超时
    assert -52 <= worst_stop <= -49, worst_stop     # 止损：亏损被限制在 50 bps 左右
    assert _ramp_case(50, base_bps=500).empty        # 两边价差 500 bps（价格异常）：不开仓
    print(f"止损测试 OK：不止损最差 {worst_no:.0f} bps，止损后最差 {worst_stop:.0f} bps；价格异常不开仓")


def test_stop_loss_live():
    """实时引擎：开仓后价差继续扩大到 −80 bps，应触发止损平仓。"""
    import asyncio
    import json as _json
    from engine import Engine
    cfg = _json.load(open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "config.default.json")))
    cfg["backtest"].update(latency_ms=0, stop_loss_bps=50, max_basis_bps=200, confirm_ms=0,
                           funding_block_before_min=0, funding_block_after_min=0)
    cfg["paper"] = {"fee_scenario": "双吃单", "default_entry_bps": 8, "use_backtest_thresholds": False}

    async def run(d):
        e = Engine(cfg, ["XYZ"], d, warmup_override_min=0)
        def quote(okx_bps):
            p = 100 * (1 + okx_bps * 1e-4)
            e.bbo("bitget", "XYZ", 100.0, 1e4, 100.0, 1e4, 0)
            e.bbo("okx", "XYZ", p, 1e4, p, 1e4, 0)
        quote(0)
        quote(40)                                    # 预期净利 40 − 22 = 18 ≥ 8：出现信号
        quote(40)                                    # 信号确认 → 开仓
        await asyncio.sleep(0.05)
        assert e.syms["XYZ"].pos is not None, "应该已开仓"
        quote(120)                                   # 价差继续扩大
        await asyncio.sleep(0.05)
        return e.trades

    with tempfile.TemporaryDirectory() as d:
        trades = asyncio.run(run(d))
    assert len(trades) == 1 and trades[0]["reason"] == "止损", trades
    assert -85 < trades[0]["gross_bps"] < -75, trades[0]
    print(f"实时止损测试 OK：平仓原因 {trades[0]['reason']}，毛利 {trades[0]['gross_bps']:.1f} bps")


def _osc_case(half_spread_bps, fee, spike=False, confirm_ms=1000, latency_ms=300):
    """价差每 5 分钟在 ±45 bps 之间来回（或者只是 200ms 的瞬间跳动），盘口半价差可调。"""
    n = 6 * 3600 * 5
    t = 1_700_000_000_000 + np.arange(n) * 200
    bg = np.full(n, 100.0)
    k = np.arange(n)
    if spike:
        dev = np.where(k % 1500 == 0, 60.0, 0.0)              # 每 5 分钟跳 60 bps，只持续一个点
    else:
        dev = np.where((k * 200 // 300_000) % 2 == 1, 45.0, -45.0)
    okx = bg * (1 + dev * 1e-4)
    with tempfile.TemporaryDirectory() as d:
        write_bbo(os.path.join(d, "bbo_x.csv"), t, okx, bg, half_spread_bps=half_spread_bps)
        g = analyze.build_grid(analyze.load_bbo(d), 200, 2000)
        return analyze.run_symbol(g, 8, dict(P, fee_rt_bps=fee, confirm_ms=confirm_ms, latency_ms=latency_ms))


def test_cost_aware_entry():
    """同样 ±45 bps 的摆动：盘口窄时能赚；盘口宽（平仓还要付 30 bps）时不应开仓。"""
    narrow = _osc_case(half_spread_bps=1, fee=22)
    wide = _osc_case(half_spread_bps=15, fee=22)
    assert len(narrow) > 10 and (narrow["gross_bps"] - 22).mean() > 8, narrow["gross_bps"].describe()
    assert wide.empty, wide
    print(f"成本测试 OK：盘口窄时 {len(narrow)} 笔、每笔净 {(narrow['gross_bps'] - 22).mean():.1f} bps；"
          f"盘口宽时不开仓")


def test_flicker_filter():
    """报价瞬间跳 60 bps 又回去：不确认会追进去亏钱，确认 1 秒后不开仓。"""
    raw = _osc_case(half_spread_bps=1, fee=22, spike=True, confirm_ms=0)
    conf = _osc_case(half_spread_bps=1, fee=22, spike=True, confirm_ms=1000)
    assert len(raw) > 5 and (raw["gross_bps"] - 22).mean() < 0, raw
    assert conf.empty, conf
    print(f"瞬间跳动测试 OK：不确认时 {len(raw)} 笔、每笔净 {(raw['gross_bps'] - 22).mean():.1f} bps；确认后不开仓")


def test_breaker_live():
    """实时引擎：一个币连续亏损超过熔断线后，不再开仓。"""
    import asyncio
    import json as _json
    from engine import Engine
    cfg = _json.load(open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "config.default.json")))
    cfg["backtest"].update(latency_ms=0, stop_loss_bps=50, max_basis_bps=500, confirm_ms=0,
                           max_daily_loss_bps=100, notional_usd_per_leg=2000, leverage=2,
                           funding_block_before_min=0, funding_block_after_min=0, stop_cooldown_min=0)
    cfg["paper"] = {"fee_scenario": "双吃单", "default_entry_bps": 8, "use_backtest_thresholds": False}

    async def run(d):
        e = Engine(cfg, ["XYZ"], d, warmup_override_min=0)
        def quote(okx_bps):
            p = 100 * (1 + okx_bps * 1e-4)
            e.bbo("bitget", "XYZ", 100.0, 1e4, 100.0, 1e4, 0)
            e.bbo("okx", "XYZ", p, 1e4, p, 1e4, 0)
        quote(0)
        for _ in range(10):                          # 每轮：开仓 → 价差继续扩大 → 止损，每次约亏 (60+22) bps
            quote(40); quote(40)
            await asyncio.sleep(0.02)
            quote(100)
            await asyncio.sleep(0.02)
            quote(0); await asyncio.sleep(0.02)
        return e, e.state()

    with tempfile.TemporaryDirectory() as d:
        e, st = asyncio.run(run(d))
    losses = [t["net_usd"] for t in e.trades]
    assert 1 <= len(losses) <= 2 and sum(losses) <= -20, losses          # 熔断线 = 2000 × 1% = 20 USD
    assert st["rows"][0]["status"].startswith("熔断"), st["rows"][0]["status"]
    print(f"熔断测试 OK：亏 {sum(losses):.1f} USD（{len(losses)} 笔）后停止开仓")


def _live_cfg(**bt):
    import json as _json
    cfg = _json.load(open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "config.default.json")))
    cfg["backtest"].update(latency_ms=0, confirm_ms=0, funding_block_before_min=0, funding_block_after_min=0,
                           notional_usd_per_leg=2000, leverage=2, max_basis_bps=500)
    cfg["backtest"].update(bt)
    cfg["paper"] = {"fee_scenario": "双吃单", "default_entry_bps": 8, "use_backtest_thresholds": False}
    return cfg


def _quote(e, okx_bps, depth=1e4, ts_exch=0):
    p = 100 * (1 + okx_bps * 1e-4)
    e.bbo("bitget", "XYZ", 100.0, depth, 100.0, depth, ts_exch)
    e.bbo("okx", "XYZ", p, depth, p, depth, ts_exch)


def test_quiet_and_dead_feed():
    """盘口 30 秒没变但连接活着 → 行情有效，超时照常平仓；连接死了 → 行情无效。"""
    import asyncio
    import engine as eng

    async def run(d):
        clock = [1_800_000_000_000 + 1_234_567]              # 不要正好落在整点（资金费结算窗口）
        real, eng.now_ms = eng.now_ms, lambda: clock[0]
        try:
            e = eng.Engine(_live_cfg(max_hold_min=1, stop_loss_bps=0), ["XYZ"], d, warmup_override_min=0)
            st = e.syms["XYZ"]
            _quote(e, 0); _quote(e, 40); _quote(e, 40)
            await asyncio.sleep(0.02)
            assert st.pos is not None
            clock[0] += 30_000                                   # 30 秒没有任何新盘口
            assert e._calc(st, clock[0]) is not None             # 连接活着：盘口仍然有效
            clock[0] += 40_000                                   # 持仓超过 1 分钟，仍然没有新盘口
            assert e._calc(st, clock[0]) is None                 # 超过 60 秒没更新：不再信任
            _quote(e, 40)                                        # 来一个新盘口 → 超时平仓
            await asyncio.sleep(0.02)
            assert st.pos is None and e.trades[-1]["reason"] == "超时", e.trades
            e.alive = lambda v, s: v != "bitget"                 # Bitget 连接死了
            _quote(e, 40)
            assert e._calc(st, clock[0]) is None and "行情中断" in e.state()["rows"][0]["status"]
        finally:
            eng.now_ms = real

    with tempfile.TemporaryDirectory() as d:
        asyncio.run(run(d))
    print("行情存活测试 OK：不变价不算失效，连接断开才算")


def test_lag_depth_cooldown_cap():
    """行情延迟时不开仓；下单金额不超过盘口一档；止损后冷却；持仓数上限。"""
    import asyncio
    import time as _time
    from engine import Engine

    async def run(d):
        now = lambda: int(_time.time() * 1000)
        # 行情延迟：交易所时间戳比基线晚 5 秒
        e = Engine(_live_cfg(), ["XYZ"], d, warmup_override_min=0)
        _quote(e, 0, ts_exch=now())
        _quote(e, 40, ts_exch=now() - 5000); _quote(e, 40, ts_exch=now() - 5000)
        await asyncio.sleep(0.02)
        assert e.syms["XYZ"].pos is None and "延迟" in e.state()["rows"][0]["status"]
        # 盘口只有 600 USD → 只下 600；只有 100 USD（低于 25%）→ 不开仓
        e = Engine(_live_cfg(), ["XYZ"], d, warmup_override_min=0)
        _quote(e, 0); _quote(e, 40, depth=100); _quote(e, 40, depth=100)
        await asyncio.sleep(0.02)
        assert e.syms["XYZ"].pos is None
        _quote(e, 40, depth=600); _quote(e, 40, depth=600)
        await asyncio.sleep(0.02)
        assert e.syms["XYZ"].pos["size"] == 600
        _quote(e, 120, depth=600)                                # 止损
        await asyncio.sleep(0.02)
        tr = e.trades[-1]
        assert tr["reason"] == "止损" and tr["notional"] == 600 and abs(tr["fee_usd"] - 600 * 22e-4) < 1e-6
        _quote(e, 0); _quote(e, 40); _quote(e, 40)               # 冷却中：不再开仓
        await asyncio.sleep(0.02)
        assert e.syms["XYZ"].pos is None and "冷却" in e.state()["rows"][0]["status"]
        # 持仓数上限
        e = Engine(_live_cfg(max_open_positions=1), ["XYZ"], d, warmup_override_min=0)
        e.n_open = 1
        _quote(e, 0); _quote(e, 40); _quote(e, 40)
        await asyncio.sleep(0.02)
        assert e.syms["XYZ"].pos is None and "上限" in e.state()["rows"][0]["status"]

    with tempfile.TemporaryDirectory() as d:
        asyncio.run(run(d))
    print("延迟 / 深度 / 冷却 / 持仓上限测试 OK")


def test_funding_exit_and_restore():
    """快要结算的资金费太贵 → 提前平仓；未平仓的仓位重启后还在。"""
    import asyncio
    import time as _time
    from engine import Engine

    async def run(d):
        e = Engine(_live_cfg(), ["XYZ"], d, warmup_override_min=0)
        _quote(e, 0); _quote(e, 40); _quote(e, 40)               # 方向 A：空 OKX、多 Bitget
        await asyncio.sleep(0.02)
        assert e.syms["XYZ"].pos is not None and Engine.held_symbols(d) == ["XYZ"]
        e2 = Engine(_live_cfg(), ["XYZ"], d, warmup_override_min=0)     # 模拟重启
        assert e2.syms["XYZ"].pos["dir"] == "A" and e2.n_open == 1
        soon = int(_time.time() * 1000) + 30_000
        e2.funding("bitget", "XYZ", 0.0003, 8, soon)             # 多头要付 3 bps：不值得平
        _quote(e2, 40)
        await asyncio.sleep(0.02)
        assert e2.syms["XYZ"].pos is not None
        e2.funding("bitget", "XYZ", 0.0142, 8, soon)             # 多头要付 142 bps：平仓躲开
        _quote(e2, 40)
        await asyncio.sleep(0.02)
        assert e2.syms["XYZ"].pos is None and e2.trades[-1]["reason"] == "避开资金费"
        assert e2.trades[-1]["funding_usd"] == 0 and Engine.held_symbols(d) == []

    with tempfile.TemporaryDirectory() as d:
        asyncio.run(run(d))
    print("资金费规避 / 持仓恢复测试 OK")


def test_backtest_funding_and_depth():
    """回测：资金费计入盈亏、太贵时提前平仓；下单金额按盘口深度缩小。"""
    n = 3 * 3600 * 5
    t0 = 1_700_000_000_000
    t = t0 + np.arange(n) * 200
    bg = np.full(n, 100.0)
    k = np.arange(n)
    okx = bg * (1 + np.where(k >= 3600 * 5, 40.0, 0.0) * 1e-4)   # 预热 1 小时后 OKX 贵 40 bps，一直不回归
    settle = t0 + 5400_000                                       # 开仓 30 分钟后结算
    with tempfile.TemporaryDirectory() as d:
        write_bbo(os.path.join(d, "bbo_x.csv"), t, okx, bg)
        g = analyze.build_grid(analyze.load_bbo(d), 200, 2000)

    def run(rate_bg_bps, **kw):
        ev = (np.array([settle]), np.array([0.0]), np.array([rate_bg_bps]))
        return analyze.run_symbol(g, 8, dict(P, fee_rt_bps=22, confirm_ms=0, stop_loss_bps=0,
                                             funding_block_before_min=0, funding_block_after_min=0,
                                             fund_events=ev, **kw)).iloc[0]

    cheap = run(3.0)                                             # 多 Bitget 付 3 bps：持有并记账
    assert cheap["reason"] != "避开资金费" and abs(cheap["funding_bps"] + 3.0) < 1e-9, cheap
    dear = run(142.0)                                            # 付 142 bps：结算前 1 分钟平仓
    assert dear["reason"] == "避开资金费" and dear["funding_bps"] == 0, dear
    assert abs(dear["hold_s"] - (1800 - 60)) < 2, dear["hold_s"]
    s = analyze.summarize(pd.DataFrame([cheap]), 1, 22, P)
    assert abs(s["funding_usd_day"] + 3.0 * 1000 / 1e4) < 1e-9

    with tempfile.TemporaryDirectory() as d:                     # 盘口只有 300 USD（名义 1000）
        rows = []
        for v, m in (("okx", okx), ("bitget", bg)):
            rows.append(pd.DataFrame(dict(ts_local_ms=t, venue=v, symbol="TEST", bid=m, bid_sz_usd=300,
                                          ask=m, ask_sz_usd=300, ts_exch_ms=t)))
        pd.concat(rows).sort_values("ts_local_ms").to_csv(os.path.join(d, "bbo_x.csv"), index=False)
        g2 = analyze.build_grid(analyze.load_bbo(d), 200, 2000)
    tr = analyze.run_symbol(g2, 8, dict(P, fee_rt_bps=22, confirm_ms=0))
    assert (tr["size_usd"] == 300).all() and len(tr) >= 1
    print("回测资金费 / 深度测试 OK")


def test_heartbeat_and_watchdog():
    """心跳：连接活着时不变价的币每 5 秒补写一行；连接断了不写。看门狗：长时间没数据会重连。"""
    import asyncio
    import collector
    with tempfile.TemporaryDirectory() as d:
        up = {"okx": True}
        import time as _time
        r = collector.Recorder(d, alive=lambda v, s: up[v], heartbeat_ms=50)
        r.bbo("okx", "SOL", 10.0, 100, 10.01, 100, 0)
        r.drain()
        _time.sleep(0.07)
        r.last_hb_scan = 0; r.drain()                            # 没有新盘口，但连接活着 → 写心跳
        up["okx"] = False
        _time.sleep(0.07)
        r.last_hb_scan = 0; r.drain()                            # 连接断了 → 不写
        r.flush()
        assert len(pd.read_csv(r.f.name)) == 2

    class FakeWS:
        def __init__(self): self.sent = []
        async def __aenter__(self): return self
        async def __aexit__(self, *a): return False
        async def send(self, m): self.sent.append(m)
        async def recv(self):
            await asyncio.sleep(3600)

    async def run():
        stats, real = collector.Stats(), collector.websockets.connect
        collector.websockets.connect = lambda *a, **k: FakeWS()
        try:
            task = asyncio.create_task(collector.ws_loop("x#1", "ws://x", [], lambda m: 0, stats,
                                                         ping_every=0.05, silence_s=0.2, no_data_s=0.2))
            await asyncio.sleep(0.6)
            task.cancel()
        finally:
            collector.websockets.connect = real
        return stats

    stats = asyncio.run(run())
    assert stats.connected["x#1"] is False and "没有" in stats.last_error["x#1"], stats.last_error
    print("心跳 / 连接看门狗测试 OK")


def test_funding_window():
    """资金费结算前 5 分钟到结算后 2 分钟不开仓（回测和实时引擎）。"""
    import asyncio
    import json as _json
    import time as _time
    from engine import Engine
    # 回测：结算时间点附近的跳动不开仓，其他时间正常开仓
    t = np.array([0, 4 * 60_000, 6 * 60_000, 11 * 60_000, 13 * 60_000]) + 1_700_000_000_000
    blocked = analyze.settle_blocked(t, [1_700_000_000_000 + 10 * 60_000], 5 * 60_000, 2 * 60_000)
    assert blocked.tolist() == [False, False, True, True, False], blocked
    hourly = analyze.settle_blocked(np.array([3_600_000 * 5 - 60_000, 3_600_000 * 5 + 30 * 60_000]), None,
                                    5 * 60_000, 2 * 60_000)
    assert hourly.tolist() == [True, False]          # 没有数据时按整点结算处理

    # 实时：告诉引擎 1 分钟后结算 → 有信号也不开仓
    cfg = _json.load(open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "config.default.json")))
    cfg["backtest"].update(latency_ms=0, confirm_ms=0, funding_block_before_min=5, funding_block_after_min=2)
    cfg["paper"] = {"fee_scenario": "双吃单", "default_entry_bps": 8, "use_backtest_thresholds": False}

    async def run(d, settle_in_ms):
        e = Engine(cfg, ["XYZ"], d, warmup_override_min=0)
        e.funding("okx", "XYZ", 0.0001, 8, int(_time.time() * 1000) + settle_in_ms)
        def quote(okx_bps):
            p = 100 * (1 + okx_bps * 1e-4)
            e.bbo("bitget", "XYZ", 100.0, 1e4, 100.0, 1e4, 0)
            e.bbo("okx", "XYZ", p, 1e4, p, 1e4, 0)
        quote(0); quote(40); quote(40)
        await asyncio.sleep(0.05)
        return e.syms["XYZ"].pos, e.state()["rows"][0]["status"]

    with tempfile.TemporaryDirectory() as d:
        pos, status = asyncio.run(run(d, 60_000))
    assert pos is None and "资金费" in status, status
    with tempfile.TemporaryDirectory() as d:
        pos, _ = asyncio.run(run(d, 30 * 60_000))   # 30 分钟后才结算 → 正常开仓
    assert pos is not None
    print("资金费结算窗口测试 OK：结算前后不开仓，其他时间正常")


def test_funding_credit_and_reset():
    """持仓跨过结算后，交易所已把"下次结算时间"刷新，资金费仍要记上；清空记录会取消排队中的开仓。"""
    import asyncio
    import engine as eng

    async def run(d):
        clock = [1_800_000_000_000 + 1_234_567]
        real, eng.now_ms = eng.now_ms, lambda: clock[0]
        try:
            e = eng.Engine(_live_cfg(), ["XYZ"], d, warmup_override_min=0)
            settle = clock[0] + 600_000
            e.funding("okx", "XYZ", 0.0001, 8, settle)
            e.funding("bitget", "XYZ", 0.0003, 8, settle)
            _quote(e, 0); _quote(e, 40); _quote(e, 40)           # 方向 A：空 OKX（收）、多 Bitget（付）
            await asyncio.sleep(0.02)
            assert e.syms["XYZ"].pos is not None
            clock[0] = settle + 400_000                          # 结算已过，交易所返回的是下一期
            e.funding("okx", "XYZ", 0.0009, 8, settle + 8 * 3_600_000)
            e.funding("bitget", "XYZ", -0.0009, 8, settle + 8 * 3_600_000)
            _quote(e, 40)
            await asyncio.sleep(0.02)
            assert abs(e.syms["XYZ"].pos["funding_usd"] - (0.0001 - 0.0003) * 2000) < 1e-9, e.syms["XYZ"].pos
            _quote(e, 40)                                        # 同一次结算不重复记
            assert abs(e.syms["XYZ"].pos["funding_usd"] + 0.4) < 1e-9

            e2 = eng.Engine(_live_cfg(latency_ms=200), ["XYZ"], d + "/b", warmup_override_min=0)
            _quote(e2, 0); _quote(e2, 40); _quote(e2, 40)
            assert e2.syms["XYZ"].pending
            e2.reset_trades()
            await asyncio.sleep(0.3)
            assert e2.syms["XYZ"].pos is None and not e2.syms["XYZ"].pending and e2.n_open == 0
        finally:
            eng.now_ms = real

    with tempfile.TemporaryDirectory() as d:
        asyncio.run(run(d))
    print("资金费记账 / 清空记录测试 OK")


def test_funding_diff():
    """资金费差：周期不同先换算成每天；按当前方向用实际结算记录算每天实收、稳定天数、回本和年化。"""
    import funding_diff as fd
    import collector as col
    H, D = 3_600_000, 86_400_000
    now = 1_800_000_000_000
    # OKX 每 8 小时 +0.01%（每天 3 bps）；Bitget 每 4 小时 +0.03%（每天 18 bps）→ 空 Bitget 多 OKX，每天收 15 bps
    ho = [(now - k * 8 * H, 0.0001) for k in range(22)][::-1]
    hb = [(now - k * 4 * H, 0.0003) for k in range(43)][::-1]
    cur = {"okx": (0.0001, now + 8 * H, ""), "bitget": (0.0003, now + 4 * H, "4")}
    r = fd.compute("XYZ", cur, {"okx": ho, "bitget": hb}, now, 22, 2, leverage=2)
    assert r["direction"] == "空Bitget 多OKX" and abs(r["now_daily_bps"] - 15) < 1e-6, r
    assert r["okx"]["interval_h"] == 8 and r["bitget"]["interval_h"] == 4
    assert abs(r["d3"] - 15) < 0.6 and abs(r["d7"] - 15) < 0.6, r
    assert r["stable"] == [7, 7] and r["cost_bps"] == 24 and abs(r["breakeven_days"] - 1.6) < 0.1
    assert abs(r["apr_pct"] - (r["d3"] - 24 / 7) / 1e4 * 365 * 100) < 0.1
    # 费率前几天反向：稳定天数下降、7 天平均变小
    hb2 = [(t, -0.0003 if t < now - 3 * D else 0.0003) for t, _ in hb]
    r2 = fd.compute("XYZ", cur, {"okx": ho, "bitget": hb2}, now, 22, 2)
    assert r2["stable"][0] == 3 and r2["d7"] < r2["d3"], r2
    # 只有一边有费率 → 不给方向；历史太短 → 不算 7 天
    assert fd.compute("XYZ", {"okx": cur["okx"], "bitget": None}, None, now, 22, 2)["direction"] is None
    r3 = fd.compute("XYZ", cur, {"okx": ho[-4:], "bitget": hb[-7:]}, now, 22, 2)
    assert r3["d7"] is None and r3["d1"] is not None
    # 拉取：解析两个交易所的返回格式，一边失败不影响另一边
    real = col.http_json
    def fake(url):
        if "okx" in url:
            return {"data": [{"fundingTime": "1800000000000", "fundingRate": "0.0002", "realizedRate": "0.00019"},
                             {"fundingTime": "1799971200000", "fundingRate": "0.0001", "realizedRate": ""}]}
        raise OSError("bitget down")
    col.http_json = fake
    try:
        h = fd.fetch_history("XYZ")
    finally:
        col.http_json = real
    assert h["okx"] == [(1799971200000, 0.0001), (1800000000000, 0.00019)] and h["bitget"] is None, h
    print("资金费差测试 OK：周期换算、实收、稳定天数、回本、年化")


def test_alerts():
    """微信提醒：候选出现/消失、冷却期不重复、连接断开/恢复、每日汇总只发一次。"""
    import asyncio
    import json
    import types
    import alerts
    import collector as col

    sent = []
    clock = [1_800_000_000.0]
    stats = col.Stats()
    stats.connected = {"okx#1": True}
    stats.last_msg = {"okx#1": clock[0]}
    app = types.SimpleNamespace(stats=stats, engine=None, started=clock[0], symbols=["XYZ"],
                                args=types.SimpleNamespace(demo=False))
    cand = dict(symbol="XYZ", candidate=True, direction="空OKX 多Bitget", d1=12.0, d3=12.0, d7=10.0,
                stable=[7, 7], breakeven_days=2.0, apr_pct=35.0, now_daily_bps=12.0)
    plain = dict(cand, candidate=False, d3=1.0, d7=1.0, apr_pct=-5.0)
    early = dict(plain, symbol="ABC", now_daily_bps=40.0, d1=25.0)
    snd = lambda ch, title, c: (sent.append(title + "\n" + c) or (True, "ok"))

    async def run(d):
        a = alerts.Alerter(app, ("serverchan", "k"), {}, os.path.join(d, "s.json"), sender=snd, clock=lambda: clock[0])
        await a.check_funding([cand, early])
        assert len(sent) == 2 and "候选：XYZ" in sent[0] and "+35.0%" in sent[0] and "ABC" in sent[1], sent
        await a.check_funding([cand, early])                 # 冷却期内不重复
        assert len(sent) == 2
        await a.check_funding([plain])                        # 候选消失
        assert len(sent) == 3 and "不再是候选" in sent[2]
        b = alerts.Alerter(app, ("serverchan", "k"), {}, os.path.join(d, "s.json"), sender=snd, clock=lambda: clock[0])
        await b.check_funding([early])                        # 重启后冷却状态还在
        assert len(sent) == 3
        # 连接：断开不到 5 分钟不提醒，超过提醒一次，恢复再提醒
        stats.connected["okx#1"] = False
        await a.check_connections(); clock[0] += 200; await a.check_connections()
        assert len(sent) == 3
        clock[0] += 200; await a.check_connections(); await a.check_connections()
        assert len(sent) == 4 and "断开" in sent[3]
        stats.connected["okx#1"], stats.last_msg["okx#1"] = True, clock[0]
        await a.check_connections()
        assert len(sent) == 5 and "恢复" in sent[4]
        # 每日汇总：北京时间 9 点发一次
        while a._local().tm_hour != 9:
            clock[0] += 3600
        await a.check_daily([cand]); await a.check_daily([cand])
        assert len(sent) == 6 and "每日汇总" in sent[5] and "XYZ" in sent[5], sent[5:]
        # 没配置 Webhook：不发，记录失败原因
        c = alerts.Alerter(app, None, {}, os.path.join(d, "c.json"), clock=lambda: clock[0])
        ok, msg = await c.send("t", ["x"])
        assert not ok and "PERP_ARB_SERVERCHAN_KEY" in msg
        # 三种推送方式的请求格式
        ch = alerts.channel_from_env({"PERP_ARB_SERVERCHAN_KEY": " SCT123abc "})
        url, body, _ = alerts.build_request(ch, "标题", "**x** <font color=\"info\">+1%</font>")
        assert url == "https://sctapi.ftqq.com/SCT123abc.send" and json.loads(body) == {"title": "标题", "desp": "**x** +1%"}
        url, _, _ = alerts.build_request(("serverchan", "sctp9527tABC"), "t", "x")
        assert url == "https://9527.push.ft07.com/send/sctp9527tABC.send"
        url, body, _ = alerts.build_request(alerts.channel_from_env({"PERP_ARB_PUSHPLUS_TOKEN": "tok"}), "t", "x")
        assert url.endswith("pushplus.plus/send") and json.loads(body)["token"] == "tok"
        ch = alerts.channel_from_env({"PERP_ARB_WECOM_WEBHOOK": "abc"})
        assert ch == ("wecom", alerts.WECOM + "abc") and alerts.channel_from_env({}) is None

    with tempfile.TemporaryDirectory() as d:
        asyncio.run(run(d))
    print("微信提醒测试 OK：候选、冷却、连接断开恢复、每日汇总")


def test_bitget_funding():
    import bitget_funding as bf
    H = bf.H
    # 排名：按每天折算排序，成交额太小的剔除，1 小时一结的费率折算更大
    raw = [dict(symbol="A", rate=0.001, interval_h=8, last=1, change24h=0, volume_usd=5e6, oi_usd=1),
           dict(symbol="B", rate=0.0005, interval_h=1, last=1, change24h=0, volume_usd=5e6, oi_usd=1),
           dict(symbol="C", rate=-0.002, interval_h=4, last=1, change24h=0, volume_usd=5e6, oi_usd=1),
           dict(symbol="D", rate=0.05, interval_h=8, last=1, change24h=0, volume_usd=1e5, oi_usd=1)]
    rk = bf.ranking(raw, 10 * H + 5, min_volume_usd=1e6)
    assert [r["symbol"] for r in rk["positive"]] == ["B", "A"], rk
    assert rk["negative"][0]["symbol"] == "C" and rk["negative"][0]["receive"] == "做多收钱"
    assert abs(rk["positive"][0]["daily_pct"] - 1.2) < 1e-9 and rk["positive"][1]["next_ms"] == 16 * H
    # 规律：构造"负费率结算后 4 小时必涨 1%、正费率结算后必跌 1%"的数据，统计应该能认出来
    t_end = 2000 * H
    candles, funding, p = [], [], 100.0
    bump = {}
    for k in range(40):
        t = t_end - 900 * H + k * 20 * H
        sign = -1 if k % 2 == 0 else 1
        funding.append((t, sign * 0.002))
        for j in range(1, 16):
            bump[t + j * H] = -sign * (0.01 if j >= 4 else 0.0025 * j)
    for k in range(1000):
        t = t_end - 1000 * H + k * H
        po = 100 * (1 + bump.get(t, 0)); pc = 100 * (1 + bump.get(t + H, 0))
        candles.append((t, po, pc))
    st = bf.study({"X": (funding, candles)}, threshold=0.001, fee_bps=12)
    neg, pos = st["negative"], st["positive"]
    assert neg["n"] == 20 and pos["n"] == 20
    assert neg["post4h"]["mean"] > 90 and neg["post4h"]["up"] == 1.0
    assert pos["post4h"]["mean"] < -90 and pos["post4h"]["up"] == 0.0
    assert neg["verdict"]["dir"] is None, "样本 < 30 不该下结论"
    st2 = bf.study({"X": (funding, candles), "Y": (funding, candles)}, threshold=0.001, fee_bps=12)
    assert st2["negative"]["verdict"]["dir"] == "多" and st2["positive"]["verdict"]["dir"] == "空"
    # 抢资金费：负费率前 1h 开多、后 1h 平 = 涨 25 bps + 收 20 bps − 12 bps 手续费
    assert abs(st2["negative"]["grab"]["mean"] - 33) < 0.5, st2["negative"]["grab"]
    # 低于阈值的结算不计入
    assert bf.study({"X": (funding, candles)}, threshold=0.003)["negative"]["n"] == 0
    raw, hist = bf.demo(t_end)
    assert raw and hist and bf.study(hist)["positive"]["n"] > 0
    print("ok  Bitget 资金费排名和规律统计")


def test_breakout():
    import breakout as bo
    D = 86_400_000
    def bar(k, o, h, l, c, v):
        return (k * D, o, h, l, c, v)
    # 25 根横盘（阻力线 105）→ 第 25 根放 4 倍量收 104 以上… 这里收 106 → 第 26 根开 106.5 买入 → 一路涨到 +20% → 跌破 10 日均线卖出
    cs = [bar(k, 100, 105, 95, 100, 1000) for k in range(25)]
    cs.append(bar(25, 100, 107, 100, 106, 4000))
    px = 106.5
    for k in range(26, 40):
        cs.append(bar(k, px, px * 1.03, px * 0.99, px * 1.02, 1500)); px *= 1.02
    top = px
    for k in range(40, 50):
        cs.append(bar(k, px, px * 1.005, px * 0.93, px * 0.94, 1500)); px *= 0.94
    p = dict(bo.BASE)
    tr = bo.run_symbol("X", cs, p)
    assert len(tr) == 1, tr
    t = tr[0]
    assert t["entry_t"] == 26 * D and t["vol_x"] == 4.0 and t["tp"] and t["reason"] == "跌破均线", t
    assert t["ret_pct"] > 10, t
    # 同样的走势，但突破那天只有 1.5 倍量 → 原版不买；不看量时买
    cs2 = list(cs); cs2[25] = bar(25, 100, 107, 100, 106, 1500)
    assert bo.run_symbol("X", cs2, p) == []
    assert len(bo.run_symbol("X", cs2, dict(p, vol_mult=0))) == 1
    # 开盘已经高出阻力线 5% 以上 → 不追
    cs3 = list(cs); cs3[26] = bar(26, 111, 112, 110, 111, 1500)
    assert bo.run_symbol("X", cs3, p) == []
    # 第二天就跌回阻力线下面 → 第三天开盘卖，小亏
    cs4 = cs[:27] + [bar(27, 106, 106.5, 103, 103.5, 1500), bar(28, 103, 104, 102, 103, 1000)] + [bar(k, 103, 104, 102, 103, 1000) for k in range(29, 35)]
    cs4[26] = bar(26, 106.5, 107, 105.5, 106, 1500)
    t4 = bo.run_symbol("X", cs4, p)[0]
    assert t4["reason"] == "跌回阻力线" and t4["exit_t"] == 28 * D and -5 < t4["ret_pct"] < 0, t4
    # 改未来的数据不应该影响之前的信号（没有偷看未来）
    cs5 = list(cs4); cs5[30] = bar(30, 103, 200, 1, 150, 99999)
    assert bo.run_symbol("X", cs5, p)[0]["entry_t"] == t4["entry_t"]
    import stocks, datetime as dt
    assert stocks.quad_witching(stocks._day_ms(dt.date(2025, 12, 19))) and not stocks.quad_witching(stocks._day_ms(dt.date(2025, 12, 12)))
    # 季度交割日那天的放量不算
    assert bo.run_symbol("X", cs, p, skip_day=lambda t: t == 25 * D) == []
    # 美股日线：去掉还没收盘的当天
    today = dt.datetime(2026, 12, 22, 15, 0, tzinfo=dt.timezone.utc)
    fake = [(stocks._day_ms(dt.date(2026, 12, d)), 1, 1, 1, 1, 1) for d in (18, 19, 22)] * 25
    orig = stocks._from_yahoo
    stocks._from_yahoo = lambda t, y: fake
    try:
        got = stocks.fetch_daily("X", now=today)
    finally:
        stocks._from_yahoo = orig
    assert got[-1][0] == stocks._day_ms(dt.date(2026, 12, 19)), got[-3:]
    stocks._from_yahoo = lambda t, y: fake
    try:
        got2 = stocks.fetch_daily("X", now=dt.datetime(2026, 12, 22, 22, 0, tzinfo=dt.timezone.utc))
    finally:
        stocks._from_yahoo = orig
    assert got2[-1][0] == stocks._day_ms(dt.date(2026, 12, 22)), "收盘后当天这根应该保留"
    # 账户模拟：两笔交易同一天买入，只有 1 个仓位 → 买放量更大的那笔，另一笔跳过
    cal = [k * D for k in range(10)]
    t1 = dict(symbol="A", entry_t=2 * D, exit_t=5 * D, entry=10.0, ret_pct=10.0, vol_x=3.5)
    t2 = dict(symbol="B", entry_t=2 * D, exit_t=4 * D, entry=10.0, ret_pct=-5.0, vol_x=5.0)
    px = {"A": [(k * D, 10, 10, 10, 10, 1) for k in range(10)], "B": [(k * D, 10, 10, 10, 10, 1) for k in range(10)]}
    acc = bo.account_sim([t1, t2], px, cal, slots=1, start_cash=1000)
    assert acc["taken"] == 1 and acc["skipped"] == 1 and abs(acc["curve"][-1][1] - 950) < 1e-6, acc
    acc2 = bo.account_sim([t1, t2], px, cal, slots=2, start_cash=1000)
    assert acc2["taken"] == 2 and abs(acc2["curve"][-1][1] - (500 * 1.1 + 500 * 0.95)) < 1e-6
    be = bo.benchmarks({"A": px["A"], "SPY": [(k * D, 1, 1, 1, 100 + k, 1) for k in range(10)]}, ["A"], cal)
    assert be["equal"]["total_pct"] == 0 and abs(be["SPY"]["total_pct"] - 9.0) < 1e-9
    r = bo.run_all(bo.demo("1D", 400, n_sym=8), "1D")
    assert len(r["variants"]) == 4 and r["scan"] and isinstance(bo.verdict(r), str)
    print("ok  放量突破回测：买点、不追高、跌回阻力线、分批卖、不偷看未来")


def test_sentiment():
    import sentiment as se
    H = se.H
    # 解析：两种接口格式都能读出多空比
    assert se._parse_ratio_items([{"timestamp": 5, "longShortRatio": "1.5"}]) == [(5, 1.5)]
    (t7, r7), = se._parse_ratio_items([{"ts": "7", "longAccountRatio": "0.6", "shortAccountRatio": "0.4"}])
    assert t7 == 7 and abs(r7 - 1.5) < 1e-9
    # 信号：高于 24 小时均线做空，低于做多
    base = [(k * H, 1.0) for k in range(23)]
    assert se.signal(base + [(23 * H, 1.2)]) == -1 and se.signal(base + [(23 * H, 0.8)]) == 1
    assert se.signal(base) is None
    # 账户：做多 1 BTC@100 → 反手做空 @110 → 盈亏和两次手续费
    a = se.new_account(100.0)
    assert se.step(a, 0, 100.0, base + [(23 * H, 0.8)], fee_bps=10)
    assert a["pos"] == 1 and abs(a["qty"] - 1.0) < 1e-12 and abs(a["cash"] - 99.9) < 1e-9
    assert not se.step(a, 1, 100.0, base + [(23 * H, 0.8)], fee_bps=10), "同一小时的数据不重复处理"
    assert se.step(a, 2, 110.0, base + [(23 * H, 0.8), (24 * H, 1.5)], fee_bps=10)
    assert a["pos"] == -1 and abs(a["cash"] - (99.9 + 10 - 0.11 - a["qty"] * 110 * 0.001)) < 1e-9
    assert abs(se.equity(a, 100.0) - (a["cash"] + a["qty"] * 10)) < 1e-9
    # 资金费：做空时遇到正费率 → 收钱；之前结算过的不重复记
    a["last_funding_t"] = 1
    c0 = a["cash"]
    assert se.apply_funding(a, [(3, 0.001)], 100.0) and abs(a["cash"] - c0 - a["qty"] * 100 * 0.001) < 1e-9
    assert not se.apply_funding(a, [(3, 0.001)], 100.0)
    # 回放：多空比公布后才成交，没有偷看
    now = 1000 * H
    r, c = se.demo_ratios(now, 200), se.demo_candles(now, 200)
    rp = se.replay(r, c)
    assert rp and rp["trades"] > 0 and rp["from"] >= r[23][0] + H
    print("ok  BTC 情绪反转模拟盘：信号、调仓、手续费、资金费、回放")


def test_predict15():
    import predict15 as p
    assert p.prob_up(100, 100, 0.001, 10) == 0.5 and p.prob_up(100, 101, 0.001, 0) == 1.0 and p.prob_up(100, 99, 0.001, 0) == 0.0
    assert p.prob_up(100, 100.1, 0.001, 2) > p.prob_up(100, 100.1, 0.001, 12) > 0.5, "领先相同，剩余时间越少越有把握"
    cfg = dict(stake=50.0, start_cash=2000.0, min_edge=0.05, min_left=2.0, max_left=12.0, fee_pct=2.0)
    rs, now = 0, 5 * p.M                                   # 还剩 10 分钟
    mkt = dict(up=(0.50, 1000), down=(0.52, 1000))
    b = p.new_book()
    assert not p.maybe_enter(b, now, rs, 100, 101, 0.54, mkt, cfg), "只便宜 4 个点不买"
    assert not p.maybe_enter(b, 14 * p.M, rs, 100, 101, 0.70, mkt, cfg), "只剩 1 分钟不买"
    assert not p.maybe_enter(b, now, rs, 100, 101, 0.70, None, cfg), "没有市场价格不买"
    assert not p.maybe_enter(b, now, rs, 100, 101, 0.70, dict(up=(0.50, 10), down=(0.52, 10)), cfg), "量不够不买"
    assert p.maybe_enter(b, now, rs, 100, 101, 0.70, mkt, cfg) and b["open"]["side"] == "up" and b["cash"] == 1950
    assert not p.maybe_enter(b, now, rs, 100, 101, 0.70, mkt, cfg), "每场最多一笔"
    assert p.settle(b, rs, 100, 100, p.ROUND) and abs(b["trades"][0]["pnl"] - 48) < 1e-9, "平价算涨赢：49/0.5 − 50"
    b2 = p.new_book()
    assert p.maybe_enter(b2, now, rs, 100, 99, 0.30, mkt, cfg) and b2["open"]["side"] == "down"
    p.settle(b2, rs, 100, 101, p.ROUND)
    assert b2["cash"] == 1950 and b2["trades"][0]["pnl"] == -50
    c = p.calibrate(p.demo_candles(20 * 1440, 1))
    assert c["rounds"] > 1500 and all(abs(x["pred"] - x["actual"]) < 7 for x in c["calibration"]), c["calibration"]
    sn = p.snapshot_stats([dict(round=1, k=5, prob=0.9, up=0.6, down=0.42, result="涨", src="官方")])
    assert sn["brier_model"] < sn["brier_market"]
    print("ok  BTC 15 分钟预测：概率、入场条件、结算、校准")


def test_predict60():
    import asyncio
    import json
    import tempfile
    import types
    import app as appmod
    import chainlink
    import predict15 as p
    H, rs = p.HOUR, 500_000 * p.HOUR
    # 官方信息解析 + 结束时间核对
    ev = [dict(title="t", markets=[dict(outcomes='["Up","Down"]', clobTokenIds='["a","b"]', endDate="2026-12-23T03:00:00Z",
                                        closed=True, outcomePrices='["0","1"]', description="规则", resolutionSource="src")])]
    old, r0 = p.collector.http_json, 1797991200_000
    seen = []
    def fake(url, *a):
        seen.append(url)
        return ev if "gamma" in url else dict(asks=[dict(price="0.6", size="9"), dict(price="0.55", size="7")])
    p.collector.http_json = fake
    try:
        e = p.event(r0, 60)
        assert e["result"] == "跌" and e["end"] == r0 + H and "btc-updown-1h-1797991200" in seen[0]
        assert p.market(r0, e, 60)["up"] == (0.55, 7.0)
        try:
            p.market(r0 - H, e, 60); assert False
        except RuntimeError:
            pass
        ev[0]["markets"][0].update(outcomePrices='["0.5","0.5"]')
        assert p.event(r0, 60)["result"] is None, "没公布就不能当结果"
    finally:
        p.collector.http_json = old
    # 两种场次都走一遍真实循环：买入 → 结束后一直等官方 → 官方和 Bitget 相反时按官方记账；等的时候不耽误下一场
    keep, keep_time = {n: getattr(p, n) for n in ("fetch_1m_recent", "event", "market")}, appmod.time
    for mins in (15, 60):
        L = mins * p.M
        with tempfile.TemporaryDirectory() as d:
            s = types.SimpleNamespace(cfg={}, data_dir=d, chainlink=chainlink.Feed())
            for n in ("_predict_save", "_predict_load", "_predict_official", "_predict_step"):
                setattr(s, n, types.MethodType(getattr(appmod.App, n), s))
            cfg = getattr(appmod.App, f"_p{mins}_cfg")(s)
            assert (cfg["min_left"], cfg["max_left"]) == ((8.0, 48.0) if mins == 60 else (2.0, 12.0))
            # 改版前的旧账本：一笔按 Bitget 记成赢，官方其实是输
            r_old = rs - 50 * L
            old = dict(round=r_old, t=r_old, side="up", price=0.5, shares=98.5, stake=50, fee=.75, p_model=.8, edge=.3, p_start=100, p_entry=100,
                       left=5, result="涨", win=True, pnl=48.5, settled=r_old + L, p_end=101)
            json.dump(dict(book=dict(cash=2048.5, start_cash=2000.0, trades=[old], open=None, curve=[[1, 2048.5]], start_t=1, last_round=r_old),
                           snaps=[dict(round=r_old, k=5, prob=.8, up=.5, down=.52, result="涨")], rounds=[]), open(f"{d}/predict{mins}.json", "w"))
            P = dict(snaps=[], now=None, errors={})
            s._predict_load(P, mins)
            assert json.load(open(f"{d}/predict{mins}.before-official.json"))["book"]["cash"] == 2048.5
            assert p.snapshot_stats(P["snaps"])["n"] == 0 and p.check_stats(P["book"], P["snaps"])["old"] == 1
            clock, official, lag = [0], {}, [0]
            p.fetch_1m_recent = lambda: [(t, 100 + (t // p.M % 2) * .01, 100.05 + (t // p.M % 2) * .01)
                                         for t in range(clock[0] // p.M * p.M - 299 * p.M, clock[0] - lag[0] + 1, p.M)]
            p.event = lambda r, m: dict(title="t", source="s", rule="r", result=official.get(r), end=r + L)
            p.market = lambda r, e, m: dict(up=(0.40, 1e6), down=(0.62, 1e6), slug="x")
            appmod.time = types.SimpleNamespace(time=lambda: clock[0] / 1000)
            async def step(minute):
                clock[0] = rs + int(minute * p.M)
                await s._predict_step(asyncio.get_running_loop(), P, cfg, mins)
            async def go():
                b = P["book"]
                await step(1); assert not b["open"], "太早不买"
                official[r_old] = "跌"
                lag[0] = 4 * p.M
                await step(mins / 3); assert not b["open"] and "延迟" in P["errors"]["price"], "价格太旧不买"
                lag[0] = 0
                await step(mins / 3)
                assert b["open"]["side"] == "up" and len(P["snaps"]) == 2 and b["open"]["px"] == "bitget" and P["now"]["px"] == "bitget"
                await step(mins / 3 + 11)                        # 旧记录 10 分钟后再问一次
                assert b["trades"][0]["pnl"] == -50 and b["trades"][0]["bg"] == "涨" and b["cash"] == 1900 and b["curve"][0][1] == 1950, b
                await step(mins + 1); assert not b["open"] and len(b["waiting"]) == 1 and b["waiting"][0]["bg"] == "涨"
                assert p.book_stats(b)["pnl"] == -50, "等结果的钱不算亏"
                # 第二场开始前 Chainlink 连上了：开场价约 200（开场前 60 秒平均），现价 199 → 模型改看 Chainlink，买"跌"
                f = s.chainlink
                for k in range(-90, int(mins / 3 * 60) + 1):
                    f.add(rs + L + k * 1000, 200.0 if k <= 0 else 199.0)
                await step(mins + mins / 3)
                o = b["open"]
                assert o["round"] == rs + L and len(b["waiting"]) == 1, "没公布就一直等，不影响下一场"
                assert o["px"] == "chainlink" and o["side"] == "down" and o["p_start"] == 200.0 and o["bg_start"] < 101 and P["now"]["px"] == "chainlink", o
                assert P["used"][-1] == [rs + L, 200.0, "chainlink"] and P["snaps"][-1]["px"] == "chainlink"
                official[rs] = "跌"
                await step(mins + mins / 3 + (11 if mins == 60 else 2))
                assert not b["waiting"] and len(b["trades"]) == 2 and b["trades"][1]["src"] == "官方" and not b["trades"][1]["win"]
                assert p.book_stats(b)["pnl"] == -100 and b["curve"][-1][1] == 1900 and b["cash"] == 1850
                r = P["rev"]                                      # 反向账本：第一场主账本买涨@0.40 输了，反向买跌@0.62 赢
                assert len(r["trades"]) == 1 and r["trades"][0]["side"] == "down" and r["trades"][0]["win"] and r["trades"][0]["src"] == "官方"
                assert abs(r["trades"][0]["pnl"] - (49.25 / 0.62 - 50)) < 1e-3 and r["open"]["side"] == "up" and r["open"]["price"] == 0.40
                assert abs(r["cash"] - (2000 + 49.25 / 0.62 - 50 - 50)) < 1e-3 and len(b["trades"]) == 2, "两个账本互不影响"
                cp = p.compare(b, r, mins)                        # 只比两边都结算的同一场；更早的旧交易不算
                assert cp["n"] == 1 and cp["fwd"]["pnl"] == -50 and abs(cp["rev"]["pnl"] - 29.44) < 0.01 and cp["before"] == 1 and cp["waiting"] == 1
                assert cp["curve"] == [[rs, 0.0, 0.0], [rs + L, -50.0, cp["rev"]["pnl"]]] and cp["rows"][0][:3] == [rs, "跌", "up"], cp
                c = p.check_stats(b, P["snaps"])
                assert c["n"] == 2 and c["diff"] == 2 and c["old"] == 0 and c["big"] == 2 and c["big_pnl"] == -100, c
            try:
                asyncio.run(go())
            finally:
                appmod.time = keep_time
                for n, f in keep.items():
                    setattr(p, n, f)
            sv = json.load(open(f"{d}/predict{mins}.json"))
            assert sv["official_only"] and len(sv["book"]["trades"]) == 2 and len(sv["rev"]["trades"]) == 1
    print("ok  BTC 15 分钟 / 1 小时：只认官方结果、旧记录改正、备份、等待不耽误下一场")


def test_chainlink():
    import json
    import chainlink
    f, t = chainlink.Feed(), 1_800_000_000_000
    assert f.parse("PONG") == 0 and f.parse(json.dumps(dict(topic="crypto_prices", payload=dict(symbol="btcusdt", timestamp=t, value=1)))) == 0
    hist = [dict(timestamp=t - 70_000 + k * 1000, value=100 + (k >= 40)) for k in range(70)]      # 一次给一批历史
    assert f.parse(json.dumps(dict(topic="crypto_prices_chainlink", type="subscribe", payload=dict(symbol="btc/usd", data=hist)))) == 70
    assert f.prices(t, t - 500) is None and "缺开场价" in f.why, "这一场的开场窗口还没走完"
    one = lambda ts, v: json.dumps(dict(topic="crypto_prices_chainlink", type="update", timestamp=ts, payload=dict(symbol="BTC/USD", timestamp=ts, value=v)))
    assert f.parse(one(t + 1000, 105.0)) == 1 and f.parse(one(t + 1000, 999.0)) == 0, "重复的时间不要"
    s0, cur = f.prices(t, t + 2000)
    assert cur == 105.0 and abs(s0 - (100 * 29 + 101 * 30) / 59) < 1e-9, s0      # 开场前 60 秒的平均
    f.parse(one((t + 5000) // 1000, 106.0))                                        # 秒也认
    assert f.prices(t, t + 6000) == (s0, 106.0), "开场价算出来就不再变"
    assert f.prices(t, t + 60_000) is None and "延迟" in f.why
    assert f.prices(t + 900_000, t + 6000) is None and chainlink.Feed().prices(t, t) is None
    print("ok  Chainlink 价格：两种消息格式、60 秒平均开场价、延迟和缺数据时不用")


def test_thresh():
    import asyncio
    import types
    import app as appmod
    import predict15 as p
    import thresh as th
    L, rs = 5 * p.M, 6_000_000 * 5 * p.M
    b = p.new_book(th.START)
    assert th.signal(b, rs + p.M, rs, L, 100, 100.08, th.TH[5]) is None, "没到门槛"
    assert th.signal(b, rs + p.M, rs, L, 100, 100.09, th.TH[5]) == "up" and th.signal(b, rs + p.M, rs, L, 100, 99.9, th.TH[5]) == "down"
    assert th.signal(b, rs + L - 20_000, rs, L, 100, 101, th.TH[5]) is None, "快结束了不买"
    mk = dict(up=(0.88, 1e6), down=(0.14, 1e6), slug="x")
    assert th.enter(b, rs + p.M, rs, L, "up", 100, 100.09, dict(mk, up=(0.99, 1e6))) == "票价超过 0.98" and not b["open"]
    assert th.enter(b, rs + p.M, rs, L, "up", 100, 100.09, dict(mk, up=(0.88, 10))) == "卖一档的量不够"
    assert th.enter(b, rs + p.M, rs, L, "up", 100, 100.09, mk) is None and b["open"]["move"] == 0.09 and b["cash"] == 1950
    assert th.signal(b, rs + 2 * p.M, rs, L, 100, 101, th.TH[5]) is None, "每场一笔"
    # 整个循环：触发 → 买入 → 等官方 → 记账；三个周期互不影响
    c = th.clean_cfg(dict(on={"15": False, "5": 1}, stake=9999, day_stop=-3, key="x"))
    assert {k: c[k] for k in ("on", "stake", "day_stop")} == dict(on={"5": True, "15": False, "60": True}, stake=500, day_stop=0) and th.clean_cfg("x")["stake"] == 50 and th.clean_cfg(dict(stake=True))["stake"] == 50
    b2 = p.new_book(th.START)
    assert th.enter(b2, rs + p.M, rs, L, "up", 100, 100.09, mk, 10) is None and b2["open"]["stake"] == 10 and b2["cash"] == 1990
    b2["trades"] = [dict(pnl=-50, settled=rs), dict(pnl=20, settled=rs), dict(pnl=-500, settled=rs - 90_000_000)]
    assert th.lost_24h(b2, rs + p.M) == 30
    # 真实手续费：份数 × 费率 × 价格 × (1 − 价格)。0.80 的票、50 U、费率 0.05 → 手续费 0.5 U（官方表：100 份 0.80 收 0.80）
    b3 = p.new_book(th.START)
    assert th.enter(b3, rs + p.M, rs, L, "up", 100, 100.09, dict(up=(0.8, 1e6), slug="x"), 50, 0.05) is None
    assert abs(b3["open"]["fee"] - 0.5) < 1e-9 and abs(b3["open"]["shares"] - 61.875) < 1e-6
    # 实盘设置：默认关、金额和亏损上限有范围
    lv = th.clean_cfg({})["live"]
    assert lv == dict(on=False, periods={"5": False, "15": False, "60": False}, stakes={"5": 5, "15": 5, "60": 5}, day_stop=10)
    lv = th.clean_cfg(dict(live=dict(on="yes", stake=9999, day_stop=0, periods={"5": True})))["live"]
    assert lv["on"] is False and lv["stakes"] == {"5": 50, "15": 50, "60": 50} and lv["day_stop"] == 1 and lv["periods"] == {"5": True, "15": False, "60": False}, "on 必须是 true 才算开"
    assert th.clean_cfg(dict(live=dict(stake=4, stakes={"5": 2, "60": 99})))["live"]["stakes"] == {"5": 2, "15": 4, "60": 50}, "各周期各自的金额；没写的用旧的统一金额"
    lv = th.clean_cfg(dict(live=dict(on=True, stake=2, day_stop=3, periods={"5": True})))["live"]
    lb = p.new_book(0.0)
    assert th.live_ready(lb, rs, rs, lv, 5) is None and th.live_ready(lb, rs, rs, lv, 15) == "" and th.live_ready(lb, rs, rs, dict(lv, on=False), 5) == ""
    lb["trades"] = [dict(pnl=-3, settled=rs)]
    assert th.live_ready(lb, rs + 1, rs, lv, 5) == "24 小时亏损到上限"
    lb["trades"] = []
    th.live_open(lb, rs + p.M, rs, L, "up", 100, 100.09, "slug", dict(spent=2.0, shares=2.35, price=0.8511, order_id="o1"))
    assert lb["open"]["stake"] == 2.0 and lb["open"]["shares"] == 2.35 and th.live_ready(lb, rs + 2 * p.M, rs, lv, 5) == "", "每场一笔"
    s = types.SimpleNamespace(thresh={m: dict(book=p.new_book(th.START), snaps=[], errors={}, skips={}, now=None) for m in th.TH},
                              thresh_cfg=th.clean_cfg(dict(stake=20)))
    for n in ("_predict_official", "_thresh_step"):
        setattr(s, n, types.MethodType(getattr(appmod.App, n), s))
    import polylive
    s.data_dir, orders, fills = None, [], [dict(ok=True, spent=3.0, shares=3.3, price=0.9091, order_id="o1", asset="P1")]
    keep_live = polylive.load, polylive.buy
    acct_live = dict(key="0x" + "ab" * 32, sig=0, funder="", relayer_key="", relayer_addr="")
    polylive.load = lambda d: acct_live
    claims, keep_redeem = [], polylive.redeem
    def fake_redeem(acct, asset):
        claims.append(asset)
        return dict(ok=len(claims) > 1, error="还没结算好")
    polylive.redeem = fake_redeem
    def fake_buy(acct, slug, side, amount, max_price):
        orders.append((slug, side, amount, max_price))
        return fills.pop(0) if fills else dict(ok=False, error="这个价格买不到（没有全部成交，已取消）")
    polylive.buy = fake_buy
    clock, official, px = [0], {}, [100.0]
    keep, keep_time = {n: getattr(p, n) for n in ("fetch_1m_recent", "event", "market")}, appmod.time
    p.fetch_1m_recent = lambda: [(t, 100.0, 100.0 if t < clock[0] // p.M * p.M else px[0]) for t in range(clock[0] // p.M * p.M - 299 * p.M, clock[0] + 1, p.M)]
    p.event = lambda r, m: dict(title="t", source="s", rule="r", result=official.get((r, m)), end=r + m * p.M, ptb=None)
    def fake_market(r, e, m, need):
        assert need in ("up", "down")
        return {need: (0.9, 1e6), "slug": "x"}
    p.market = fake_market
    keep["quotes"] = p.quotes
    qlog = []
    def fake_quotes(e, side):
        qlog.append(side)
        return dict(bid=(0.30, 1e6), ask=(0.72, 1e6))
    p.quotes = fake_quotes
    appmod.time = types.SimpleNamespace(time=lambda: clock[0] / 1000)
    rs = 500_000 * p.HOUR
    async def step(minute):
        clock[0] = rs + int(minute * p.M)
        async def run(f, *a):
            return f(*a)
        return await s._thresh_step(run)
    keep_flip, th.FLIP_MINS = th.FLIP_MINS, (5,)           # 反手版平时是停用的，这里打开来测
    async def go():
        B = {m: s.thresh[m]["book"] for m in th.TH}
        await step(1); assert not any(b["open"] for b in B.values())
        px[0] = 100.078                                    # +0.078%：不够现在的门槛（0.083%），够 B 版的（低 10%）
        await step(1.5); assert not B[5]["open"] and s.thresh[5]["alt"]["open"]["side"] == "up" and not s.thresh[15]["alt"]["open"]
        px[0] = 100.1                                      # +0.10%：只够 5 分钟的门槛
        assert await step(2) and B[5]["open"]["side"] == "up" and not B[15]["open"] and not B[60]["open"]
        px[0] = 100.2                                      # +0.20%：15 分钟也触发，1 小时还不够
        await step(3); assert B[15]["open"]["price"] == 0.9 and not B[60]["open"] and B[5]["open"]["move"] == 0.1
        # 反手版（只有 5 分钟有）：跟着主账本买；价格跌回开场价以下 → 卖掉买反方向；主账本不动
        AB = s.thresh[5]["alt"]
        assert AB["open"]["side"] == "up" and not s.thresh[60]["alt"]["open"], "B 版：5 分钟也买了"
        F = s.thresh[5]["flip"]
        assert F["open"]["side"] == "up" and F["open"]["shares"] == B[5]["open"]["shares"] and "flip" not in s.thresh[15] and qlog == []
        px[0] = 99.95
        await step(4)
        o = F["open"]
        assert qlog == ["up", "down"] and o["side"] == "down" and o["flips"] == 1 and o["first_side"] == "up" and B[5]["open"]["side"] == "up"
        assert abs(o["shares"] - 22.1111 * 0.30 * (1 - 0.05 * 0.7) * (1 - 0.05 * 0.28) / 0.72) < 1e-3 and o["stake"] == 20, "卖出、买入都扣手续费"
        await step(4.2); assert o["flips"] == 1, "方向已经对了，不再反手"
        px[0] = 100.01
        await step(4.6); assert o["flips"] == 1 and o["side"] == "down", "最后 30 秒不反手"
        px[0] = 100.0
        await step(6); assert not B[5]["open"] and len(B[5]["waiting"]) == 1, "结束后等官方"
        official[(rs, 5)] = "跌"
        await step(7)
        ft = F["trades"][0]; fs = th.flip_summary(F, B[5])
        assert ft["win"] and abs(ft["pnl"] - (ft["shares"] - 20)) < 1e-6 and fs["n"] == 1 and fs["flips"] == 1 and fs["base_pnl"] == -20 and fs["base_wins"] == 0
        assert th.flip(dict(shares=5, side="up", flips=0), 0, None, (0.5, 9), 0.05) == "没有对手单" and th.flip(dict(shares=5, side="up", flips=0), 0, (0.3, 9), (0.99, 9), 0.05) == "反方向票价超过 0.98"
        t = B[5]["trades"][0]
        assert t["src"] == "官方" and not t["win"] and t["pnl"] == -20 and th.summary(B[5])["n"] == 1 and th.summary(B[15])["waiting"] == 1
        # 关掉 5 分钟：不再买；亏损到上限：也不买，并记下原因
        s.thresh_cfg = th.clean_cfg(dict(on={"5": False}, stake=20)); px[0] = 100.5
        await step(11); assert not B[5]["open"] and len(B[5]["trades"]) + len(B[5]["waiting"]) == 1, "关掉的周期不买"
        s.thresh_cfg = th.clean_cfg(dict(stake=20, day_stop=15))
        await step(16); assert not B[5]["open"] and "24 小时亏损到上限" in s.thresh[5]["skips"].values()
        s.thresh_cfg = th.clean_cfg(dict(stake=20, day_stop=25))
        await step(21); assert B[5]["open"] and B[5]["open"]["stake"] == 20, "没到上限照常买"
        assert orders == [], "实盘没开，一笔真单都不能发"
        # 开实盘（只开 5 分钟，每笔 3 U）：模拟买一笔，实盘跟一笔
        s.thresh_cfg = th.clean_cfg(dict(stake=20, live=dict(on=True, stake=3, day_stop=5, periods={"5": True})))
        official[(rs + 20 * p.M, 5)] = "涨"
        await step(26); await step(27)
        LB = s.thresh[5]["rev"]
        assert orders == [("x", "up", 3.0, 0.91)], orders                   # 最高价 = 看到的卖价 0.90 + 0.01
        assert LB["open"]["stake"] == 3.0 and LB["open"]["shares"] == 3.3 and not s.thresh[15].get("rev", {}).get("open"), "15 分钟没开实盘"
        await step(27.5); assert len(orders) == 1, "同一场不重复下单"
        official[(rs + 25 * p.M, 5)] = "涨"
        await step(31); await step(32)
        assert len(orders) == 2 and not LB["open"] and s.thresh[5]["lskips"], "第二场没买到：记下原因，不留持仓"
        t = LB["trades"][0]
        assert t["src"] == "官方" and t["win"] and abs(t["pnl"] - 0.3) < 1e-9, "实盘按实际花的钱和到手的份数结算"
        assert th.summary(LB)["n"] == 1 and abs(th.summary(LB)["breakeven"] - 0.909) < 1e-9
        sr = th.same_rounds(LB, B[5]); assert sr["n"] == 1 and sr["wins"] == 1 and 0.9 < sr["breakeven"] < 0.91, sr
        assert claims == [] and th.summary(LB)["unclaimed"] == 3.3, "没填 Relayer Key：不自动领，页面上提示没领"
        acct_live["relayer_key"] = "rk-12345678"
        await step(33); assert claims == ["P1"] and not t.get("claimed") and t["claim_err"] == "还没结算好"
        await step(33.5); assert claims == ["P1"], "两分钟内不重复试"
        await step(36); assert claims == ["P1", "P1"] and t["claimed"] and th.summary(LB)["unclaimed"] == 0, "第二次领到了"
        await step(39); assert len(claims) == 2, "领过的不再领"
    try:
        asyncio.run(go())
    finally:
        appmod.time = keep_time
        polylive.load, polylive.buy = keep_live
        polylive.redeem = keep_redeem
        th.FLIP_MINS = keep_flip
        for n, f in keep.items():
            setattr(p, n, f)
    # 按买入价分段：边界归上一段，各段加起来等于总数
    tr = lambda price, win, stake=50: dict(price=price, win=win, stake=stake, shares=stake / price, pnl=stake / price - stake if win else -stake, src="官方")
    bd = th.by_price([tr(0.69, False), tr(0.7, True), tr(0.79, False, 10), tr(0.8, True), tr(0.9, True), tr(0.98, True)])
    assert [(x["n"], x["wins"]) for x in bd] == [(1, 0), (2, 1), (1, 1), (2, 2)], bd
    assert abs(bd[1]["breakeven"] - 0.745) < 1e-9 and bd[1]["per10"] == round((50 / 0.7 - 50 - 10) / 60 * 10, 2) and bd[0]["pnl"] == -50
    assert [x["n"] for x in th.by_price([])] == [0] * 4 and th.by_price([])[0]["breakeven"] is None
    d = th.summary(th.demo(5))
    assert sum(x["n"] for x in d["bands"]) == d["n"] and sum(x["wins"] for x in d["bands"]) == d["wins"] and abs(sum(x["pnl"] for x in d["bands"]) - d["pnl"]) < 0.05
    assert d["n"] > 200 and 0.8 < d["wins"] / d["n"] < 0.97 and abs(d["wins"] / d["n"] - d["avg_price"]) < 0.06, d
    print("ok  涨跌跟随：门槛、每场一笔、官方结算、真实手续费、实盘（没开不下单、每场一笔、没买到不留持仓）、反手版（只模拟）")


def test_polylive():
    import json
    import stat
    import tempfile
    import types
    import polylive as pl
    K = "ab" * 32
    req = lambda remote="127.0.0.1", **h: types.SimpleNamespace(remote=remote, headers=dict({"Host": "127.0.0.1:8080"}, **h))
    assert pl.is_local(req()) and pl.is_local(req(Host="localhost:8080")) and pl.is_local(req("::1", Host="[::1]:8080"))
    assert not pl.is_local(req("10.0.0.5")), "别的电脑"
    assert not pl.is_local(req(**{"X-Forwarded-For": "1.2.3.4"})) and not pl.is_local(req(**{"X-Real-IP": "1.2.3.4"})), "经过 nginx 转发"
    assert not pl.is_local(req(Host="548980.online")) and not pl.is_local(req(Host="192.168.1.5:8080")), "用域名或局域网地址打开"
    far = req(Host="548980.online", **{"X-Forwarded-For": "1.2.3.4", "X-Forwarded-Proto": "https"})
    assert pl.can_set(req(), False) == (True, "") and pl.can_set(far, True) == (True, ""), "本机，或有密码的 https 网页"
    ok, warn = pl.can_set(far, False); assert ok and "访问密码" in warn, "没设密码也能填，但要提醒"
    ok, warn = pl.can_set(req(Host="548980.online", **{"X-Forwarded-For": "1.2.3.4"}), True); assert ok and "https" in warn, "不是 https 要提醒"
    assert pl.clean(dict(key="0x" + K.upper(), sig=0, funder="乱填"))[0] == dict(key="0x" + K, sig=0, funder="", relayer_key="", relayer_addr="")
    assert pl.clean(dict(key=K, sig=0, relayer_key="rk-12345678"))[0] is None, "Relayer 两样要一起填"
    ar = pl.clean(dict(key=K, sig=0, relayer_key="rk-12345678", relayer_addr="0x" + "34" * 20))[0]
    assert ar["relayer_key"] == "rk-12345678" and pl.public(ar)["auto_claim"] and "rk-12345678" not in json.dumps(pl.public(ar))
    assert pl.clean(dict(key=K[:-1], sig=0))[0] is None and pl.clean(dict(key=K, sig=7))[0] is None and pl.clean("x")[0] is None
    assert pl.clean(dict(key=K, sig=1))[0] is None, "邮箱登录必须填账户地址"
    a, err = pl.clean(dict(key=K, sig=1, funder="0x" + "12" * 20)); assert a and not err
    with tempfile.TemporaryDirectory() as d:
        assert pl.load(d) is None and pl.public(pl.load(d)) == dict(saved=False)
        pl.save(d, a)
        assert stat.S_IMODE(os.stat(pl.path(d)).st_mode) == 0o600, "只有自己能读"
        assert pl.load(d) == a and K not in json.dumps(pl.public(pl.load(d))), "给页面看的内容里没有私钥"
        pl.remove(d); pl.remove(d); assert pl.load(d) is None
    class R:                                                  # SDK 下单的回复
        def __init__(self, **k): self.__dict__.update(k)
    class Out:
        def __init__(self, label, n): self.label, self.position_id, self.token_id = label, "P" + n, "T" + n
    class Fake:
        signer, wallet, wallet_type = "0xsigner", "0xwallet", "POLY_PROXY"
        def __init__(self, reply=None, fail=None): self.reply, self.fail, self.sent = reply, fail, []
        def close(self): pass
        def get_balance_allowance(self, asset_type):
            assert asset_type == "COLLATERAL"
            return types.SimpleNamespace(balance=49_900_000)
        def get_event(self, slug):
            mk = types.SimpleNamespace(version="v2", outcomes=types.SimpleNamespace(yes=Out("Up", "1"), no=Out("Down", "2")))
            return types.SimpleNamespace(markets=[mk])
        def place_market_order(self, **k):
            self.sent.append(k)
            if self.fail: raise self.fail
            return self.reply
    def run(fake, side="down"):
        pl.drop()
        return pl.buy(a, "slug", side, 3, 0.91, make=lambda acct: fake)
    pl.drop()
    r = pl.test(a, make=lambda acct: Fake()); assert r == dict(ok=True, address="0xsigner", account="0xwallet", wallet_type="POLY_PROXY", balance=49.9), r
    def boom(acct): raise RuntimeError(f"403 blocked key={K} 0x{K}")
    pl.drop(); r = pl.test(a, make=boom); assert not r["ok"] and "登录 Polymarket" in r["error"] and K not in r["error"], r
    f = Fake(R(ok=True, status="matched", making_amount="3", taking_amount="3.3", order_id="o1"))
    r = run(f); assert r == dict(ok=True, spent=3.0, shares=3.3, price=0.9091, order_id="o1", asset="P2"), r
    assert f.sent == [dict(asset_id="P2", side="BUY", amount="3.00", max_price="0.91", order_type="FOK")], f.sent   # 买"跌"用 Down 那一边；全部成交否则取消
    # 交易所以"份数小数位太多"退回：把金额调成能整除的再发一次
    class Picky(Fake):
        def place_market_order(self, **k):
            self.sent.append(k)
            if len(self.sent) == 1: raise RuntimeError("invalid amounts, the market buy orders maker amount supports a max accuracy of 2 decimals, taker amount a max of 4 decimals")
            return self.reply
    f = Picky(R(ok=True, status="matched", making_amount="2.73", taking_amount="3", order_id="o3"))
    r = run(f); assert r["ok"] and [k["amount"] for k in f.sent] == ["3.00", "2.73"], (r, f.sent)
    from decimal import Decimal as D
    for amt, mp in ((2, 0.98), (5, 0.97), (1, 0.91), (50, 0.89), (3, 0.5), (1, 0.98)):
        e = pl.even_amount(amt, mp)
        assert 1 <= e <= amt + 1 and (D(f"{e:.2f}") / D(f"{mp:.2f}") * 10_000) % 1 == 0, (amt, mp, e)
    r = run(Fake(R(ok=False, code="fok_not_filled", message="x"))); assert not r["ok"] and "买不到" in r["error"] and not r.get("unsure")
    r = run(Fake(R(ok=False, code="not_enough_balance", message="x"))); assert "余额不够" in r["error"]
    r = run(Fake(R(ok=True, status="delayed", making_amount="0", taking_amount="0", order_id="o2"))); assert not r["ok"] and r["unsure"] and "o2" in r["error"], "没确认成交不能当成买到了"
    r = run(Fake(fail=RuntimeError("order couldn't be fully filled. FOK orders are fully filled or killed."))); assert r["error"].startswith("这个价格买不到") and not r.get("unsure")
    class TransportError(Exception): pass
    r = run(Fake(fail=TransportError(f"断了 {K}"))); assert not r["ok"] and r["unsure"] and K not in r["error"], "下单途中断线：不确定有没有成交"
    # 领取：没填 Relayer Key 不领；填了就领；已经领过的不算失败；报错里不带 Key
    class H:
        def wait(self): return types.SimpleNamespace(transaction_hash="0xtx")
    class FR(Fake):
        def __init__(self, err=None): super().__init__(); self.err, self.red = err, []
        def redeem_positions(self, position_id):
            self.red.append(position_id)
            if self.err: raise RuntimeError(self.err)
            return H()
    pl.drop(); assert not pl.redeem(a, "P2", make=lambda acct: FR())["ok"]
    fr = FR(); pl.drop(); assert pl.redeem(ar, "P2", make=lambda acct: fr) == dict(ok=True, tx="0xtx") and fr.red == ["P2"]
    pl.drop(); assert pl.redeem(ar, "P2", make=lambda acct: FR("Position has no balance to redeem"))["ok"]
    pl.drop(); r = pl.redeem(ar, "P2", make=lambda acct: FR("bad rk-12345678")); assert not r["ok"] and "rk-12345678" not in r["error"]
    pl.drop()
    assert "requirements-live" in pl.NEED
    print("ok  Polymarket 账户：私钥不外传、文件权限、测试连接、下单（方向、限价、没成交、没确认、断线）—— 用的是假账户")


def test_dual1h():
    import copy
    import json
    import dual1h as d
    cs = d.demo_candles(1500, 5)
    now = cs[-1][0] + d.H
    # 第一次只记起点，不拿历史信号开仓
    a = d.new_account()
    assert d.advance(a, cs[:500], now) and a["n"] == 0 and not a["pos"] and not a["pending"]
    b = copy.deepcopy(a)
    d.advance(a, cs, now)
    assert a["n"] > 5 and not d.advance(a, cs, now), "没有新 K 线就不动"
    # 一根一根来、中途存盘重启，和一次算完的结果一样；也说明没有用到未来的 K 线
    for i in range(501, len(cs) + 1):
        b = json.loads(json.dumps(b))
        d.advance(b, cs[:i], cs[i - 1][0] + d.H)
    assert a["trades"] == b["trades"] and abs(a["cash"] - b["cash"]) < 1e-6
    # 没走完的 K 线不算
    c = copy.deepcopy(b); before = c["last_t"]
    assert not d.advance(c, cs + [(now, 1.0, 9e9, 0.1, 1.0)], now + 1000) and c["last_t"] == before
    # 账要对得上，每笔亏损约 1% 以内（跳空除外）
    assert abs(d.START_CASH + sum(t["pnl"] for t in a["trades"]) - (a["pos"]["fee"] if a["pos"] else 0) - a["cash"]) < 0.5
    # 同一根同时碰到止损止盈 → 按止损
    e = dict(d.new_account(), last_t=0, start_t=0, start_price=100.0, curve=[[0, 10000.0, 100.0]],
             pending=dict(side=1, t=0, atr=1.0, ext=99.0))
    d.advance(e, [(0, 100, 100, 100, 100), (d.H, 100.0, 105.0, 95.0, 100.0)], 2 * d.H)
    assert e["trades"][0]["why"] == "止损" and abs(e["trades"][0]["pnl"] + 100 + 100 * 199 * d.SIDE_COST) < 0.01, e["trades"]
    print("ok  双指标 1 小时模拟盘：起点、逐根一致、不偷看、对账、先止损")


if __name__ == "__main__":
    test_parsers()
    test_recorder()
    test_discover()
    test_square_wave()
    test_costs_only()
    test_latency_hurts()
    test_stop_loss_backtest()
    test_stop_loss_live()
    test_cost_aware_entry()
    test_flicker_filter()
    test_breaker_live()
    test_funding_window()
    test_quiet_and_dead_feed()
    test_lag_depth_cooldown_cap()
    test_funding_exit_and_restore()
    test_backtest_funding_and_depth()
    test_funding_credit_and_reset()
    test_heartbeat_and_watchdog()
    test_funding_diff()
    test_alerts()
    test_bitget_funding()
    test_breakout()
    test_sentiment()
    test_predict15()
    test_dual1h()
    test_thresh()
    test_polylive()
    test_chainlink()
    test_predict60()
    print("全部通过")
