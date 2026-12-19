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
    cfg = _json.load(open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "config.json")))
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
    cfg = _json.load(open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "config.json")))
    cfg["backtest"].update(latency_ms=0, stop_loss_bps=50, max_basis_bps=500, confirm_ms=0,
                           max_daily_loss_bps=100, notional_usd_per_leg=2000, leverage=2,
                           funding_block_before_min=0, funding_block_after_min=0)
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
    cfg = _json.load(open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "config.json")))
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
    print("全部通过")
