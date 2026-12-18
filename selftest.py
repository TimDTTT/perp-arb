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


if __name__ == "__main__":
    test_parsers()
    test_square_wave()
    test_costs_only()
    test_latency_hurts()
    print("全部通过")
