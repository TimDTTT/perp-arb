"""
OKX / Bitget 永续价差回测

用 collector.py 录下的盘口做事件回测，回答一个问题：
  按我的手续费，哪些币的跨所价差来回摆动够大、够频繁，扣完成本还能赚钱？

策略（一次只持一笔仓，每个品种独立）：
  basis = (OKX 中间价 − Bitget 中间价) / 参考价，单位 bps；mu = basis 的指数加权均值
  预期净利 = 可成交价差偏离均值 − 平仓时还要付的买卖价差 − 往返手续费
  方向 A：OKX 偏贵 → 卖 OKX、买 Bitget。条件：(OKX bid − Bitget ask) − mu − 平仓成本 − 手续费 ≥ 阈值
  方向 B：Bitget 偏贵 → 卖 Bitget、买 OKX。条件：(Bitget bid − OKX ask) + mu − 平仓成本 − 手续费 ≥ 阈值
  信号要连续保持 confirm_ms 毫秒才开仓（过滤瞬间跳动的报价）
  平仓：basis 回到 mu，或者持仓超过 max_hold
  成交价：信号出现后再过 latency_ms，按当时的对手价成交（两腿都按吃单价算，偏保守）

每个品种的入场阈值只用前一半数据挑，然后报告后一半的结果（样本外），防止过拟合。

用法：
  python analyze.py                  # 读 data/ 下所有文件
  python analyze.py --data data --symbols SOL WIF
"""
import argparse
import glob
import json
import os
import shutil

import numpy as np
import pandas as pd

RULE_VERSION = 2   # 入场规则版本：2 = 按预期净利（扣平仓成本和手续费）入场


def bbo_files(data_dir):
    """所有行情文件；同一小时既有 .csv 又有 .csv.gz（正在压缩）时只用 .gz。"""
    gz = set(glob.glob(os.path.join(data_dir, "bbo_*.csv.gz")))
    plain = [f for f in glob.glob(os.path.join(data_dir, "bbo_*.csv")) if f + ".gz" not in gz]
    files = sorted(list(gz) + plain)
    if not files:
        raise SystemExit(f"{data_dir} 下没有 bbo_*.csv 数据，先运行 collector.py 或 app.py")
    return files


def read_bbo_file(f, symbols=None):
    d = pd.read_csv(f, on_bad_lines="skip", dtype={"venue": "category", "symbol": "category"})
    if symbols:
        d = d[d["symbol"].isin(symbols)]
    d = d.dropna()
    return d[(d["bid"] > 0) & (d["ask"] >= d["bid"])]


def load_bbo(data_dir, symbols=None):
    """一次读入全部数据（只适合数据量小的情况，比如测试）。"""
    return pd.concat([read_bbo_file(f, symbols) for f in bbo_files(data_dir)], ignore_index=True)


def split_by_symbol(data_dir, symbols, tmp):
    """
    逐个文件读，按品种追加到 tmp/<品种>.csv。之后每次只把一个品种读进内存，
    这样几十个币、几天的数据在 2G 内存的服务器上也能跑。
    """
    shutil.rmtree(tmp, ignore_errors=True)
    os.makedirs(tmp)
    files = bbo_files(data_dir)
    for k, f in enumerate(files, 1):
        try:
            d = read_bbo_file(f, symbols)
        except Exception as e:                       # 例如正在写入的文件末尾不完整
            print(f"跳过 {os.path.basename(f)}: {e}")
            continue
        for sym, g in d.groupby("symbol", observed=True):
            p = os.path.join(tmp, f"{sym}.csv")
            g.to_csv(p, mode="a", header=not os.path.exists(p), index=False)
        print(f"读取数据 {k}/{len(files)}", flush=True)
    return sorted(f[:-4] for f in os.listdir(tmp) if f.endswith(".csv"))


def build_grid(df_sym, grid_ms, stale_ms):
    """把两边的 BBO 对齐到固定时间网格，超过 stale_ms 没更新的视为无效。"""
    lim = max(1, stale_ms // grid_ms)
    sides = {}
    for v in ("okx", "bitget"):
        d = df_sym[df_sym["venue"] == v]
        if d.empty:
            return None
        d = d.set_index(pd.to_datetime(d["ts_local_ms"], unit="ms")).sort_index()
        d = d[["bid", "ask", "bid_sz_usd", "ask_sz_usd"]]
        g = d.resample(f"{grid_ms}ms").last().ffill(limit=lim)
        sides[v] = g.add_prefix(v + "_")
    g = sides["okx"].join(sides["bitget"], how="inner").dropna()
    return g


def segments(index, max_gap_s=60):
    """数据中断超过 max_gap_s 就切成独立的段，每段单独算均值和预热。"""
    t = index.as_unit("ms").asi8
    breaks = np.flatnonzero(np.diff(t) > max_gap_s * 1000) + 1
    starts = np.r_[0, breaks]
    ends = np.r_[breaks, len(t)]
    return list(zip(starts, ends))


def first_ge(arr, x):
    k = np.searchsorted(arr, x)
    return arr[k] if k < len(arr) else None


def settle_blocked(t_ms, settles, before_ms, after_ms):
    """每个时间点是否落在某次资金费结算的 [结算前 before, 结算后 after] 窗口里。"""
    if settles is None or len(settles) == 0:          # 没有资金费数据：按整点结算处理
        h0, h1 = (t_ms[0] // 3_600_000) * 3_600_000, (t_ms[-1] // 3_600_000 + 2) * 3_600_000
        settles = np.arange(h0, h1, 3_600_000)
    S = np.sort(np.asarray(settles, dtype=np.int64))
    k = np.searchsorted(S, t_ms - after_ms)            # 第一个 ≥ t − after 的结算时间
    nxt = np.where(k < len(S), S[np.minimum(k, len(S) - 1)], np.iinfo(np.int64).max)
    return nxt <= t_ms + before_ms


def load_settlements(data_dir):
    """从 funding.csv 取每个币两个交易所的资金费结算时间。"""
    p = os.path.join(data_dir, "funding.csv")
    if not os.path.exists(p):
        return {}
    f = pd.read_csv(p, on_bad_lines="skip")
    f["next_funding_ms"] = pd.to_numeric(f["next_funding_ms"], errors="coerce")
    f = f[f["next_funding_ms"] > 0]
    return {s: np.unique(g["next_funding_ms"].to_numpy(np.int64)) for s, g in f.groupby("symbol")}


def confirmed(cond, K):
    """cond 在当前点及之前 K 个点都为真（信号持续了 K 个网格）。"""
    if K <= 0:
        return cond
    cs = np.concatenate([[0], np.cumsum(cond.astype(np.int64))])
    out = np.zeros(len(cond), dtype=bool)
    out[K:] = (cs[K + 1:] - cs[:-K - 1]) == K + 1
    return out


def simulate_segment(g, entry_bps, p):
    """返回该段的交易列表 [(t_entry, direction, gross_bps, hold_s, depth_usd)]"""
    n = len(g)
    if n < 10:
        return []
    ob, oa = g["okx_bid"].to_numpy(), g["okx_ask"].to_numpy()
    bb, ba = g["bitget_bid"].to_numpy(), g["bitget_ask"].to_numpy()
    ref = (ob + oa + bb + ba) / 4
    s_ob = (ob - ba) / ref * 1e4          # 卖 OKX 买 Bitget 的可成交价差
    s_bo = (bb - oa) / ref * 1e4          # 卖 Bitget 买 OKX 的可成交价差
    basis = ((ob + oa) - (bb + ba)) / 2 / ref * 1e4
    mu = pd.Series(basis, index=g.index).ewm(
        halflife=pd.Timedelta(minutes=p["mean_halflife_min"]), times=g.index).mean().to_numpy()
    t_ms = g.index.as_unit("ms").asi8
    L = max(0, int(round(p["latency_ms"] / p["grid_ms"])))
    warm = np.searchsorted(t_ms, t_ms[0] + p["warmup_min"] * 60_000)
    max_hold = p["max_hold_min"] * 60_000

    okx_bid_sz, okx_ask_sz = g["okx_bid_sz_usd"].to_numpy(), g["okx_ask_sz_usd"].to_numpy()
    bg_bid_sz, bg_ask_sz = g["bitget_bid_sz_usd"].to_numpy(), g["bitget_ask_sz_usd"].to_numpy()

    stop = p.get("stop_loss_bps", 50)
    fee = p.get("fee_rt_bps", 0.0)
    exit_cost = ((oa - ob) + (ba - bb)) / 2 / ref * 1e4    # 按当前盘口，平仓时要付的两边半个买卖价差之和
    sane = np.abs(basis) <= p.get("max_basis_bps", 200)   # 两边价格差太多（可能不是同一个币）不开仓
    K = max(0, int(round(p.get("confirm_ms", 1000) / p["grid_ms"])))
    sane &= ~settle_blocked(t_ms, p.get("settles"), p.get("funding_block_before_min", 5) * 60_000,
                            p.get("funding_block_after_min", 2) * 60_000)   # 资金费结算前后不开仓
    idx = np.arange(n)
    okA = confirmed((s_ob - mu - exit_cost - fee >= entry_bps) & sane, K)
    okB = confirmed((s_bo + mu - exit_cost - fee >= entry_bps) & sane, K)
    candA = idx[okA & (idx >= warm) & (idx < n - 1 - L)]
    candB = idx[okB & (idx >= warm) & (idx < n - 1 - L)]
    exitA = idx[basis <= mu]
    exitB = idx[basis >= mu]

    trades = []
    pos = 0
    while True:
        a, b = first_ge(candA, pos), first_ge(candB, pos)
        if a is None and b is None:
            break
        if b is None or (a is not None and a <= b):
            i, d, ex = a, "A", exitA
        else:
            i, d, ex = b, "B", exitB
        e = i + L                                     # 实际开仓位置
        trig = first_ge(ex, e + 1)
        cut = int(np.searchsorted(t_ms, t_ms[e] + max_hold))
        stop_i = None
        if stop > 0:                                  # 止损：按当时价格平仓的毛利 ≤ −stop
            end = min(cut, n - 1)
            close_arr, open_v = (s_bo, s_ob[e]) if d == "A" else (s_ob, s_bo[e])
            k = np.flatnonzero(close_arr[e + 1:end + 1] <= -stop - open_v)
            stop_i = e + 1 + int(k[0]) if k.size else None
        j_trig = min(x for x in (trig, cut, stop_i, n - 1) if x is not None)
        j = min(j_trig + L, n - 1)                    # 实际平仓位置
        if d == "A":
            gross = s_ob[e] + s_bo[j]
            depth = min(okx_bid_sz[e], bg_ask_sz[e])
        else:
            gross = s_bo[e] + s_ob[j]
            depth = min(bg_bid_sz[e], okx_ask_sz[e])
        trades.append((t_ms[e], d, gross, (t_ms[j] - t_ms[e]) / 1000, depth))
        pos = j + 1
    return trades


def run_symbol(g, entry_bps, p):
    out = []
    for s, e in segments(g.index):
        out += simulate_segment(g.iloc[s:e], entry_bps, p)
    return pd.DataFrame(out, columns=["t_ms", "dir", "gross_bps", "hold_s", "depth_usd"])


def summarize(tr, days, fee_rt_bps, p):
    capital = 2 * p["notional_usd_per_leg"] / p["leverage"]
    if tr.empty or days <= 0:
        return dict(trades=0, cycles_day=0.0, gross_bps=np.nan, win=np.nan,
                    net_bps_day=0.0, apr_pct=0.0, hold_min=np.nan, depth_med=np.nan,
                    spread_usd_day=0.0, fee_usd_day=0.0, net_usd_day=0.0)
    net = tr["gross_bps"] - fee_rt_bps
    pnl_usd = (net * p["notional_usd_per_leg"] / 1e4).sum()
    return dict(
        trades=len(tr),
        spread_usd_day=(tr["gross_bps"] * p["notional_usd_per_leg"] / 1e4).sum() / days,
        fee_usd_day=len(tr) * fee_rt_bps * p["notional_usd_per_leg"] / 1e4 / days,
        net_usd_day=pnl_usd / days,
        cycles_day=len(tr) / days,
        gross_bps=tr["gross_bps"].mean(),
        win=(net > 0).mean(),
        net_bps_day=pnl_usd / capital * 1e4 / days,
        apr_pct=pnl_usd / capital / days * 365 * 100,
        hold_min=tr["hold_s"].median() / 60,
        depth_med=tr["depth_usd"].median(),
    )


def spark_series(dev, buckets=240):
    """把偏离序列压缩成 buckets 段，每段给均值和上下沿，用于报告里的小图。"""
    dev = dev.dropna()
    if dev.empty:
        return []
    k = np.array_split(np.arange(len(dev)), min(buckets, len(dev)))
    v = dev.to_numpy()
    t = dev.index.as_unit("ms").asi8
    return [[int(t[ix[0]]), round(float(v[ix].mean()), 2), round(float(v[ix].min()), 2),
             round(float(v[ix].max()), 2)] for ix in k]


def fee_scenarios(fees):
    o, b = fees["okx"], fees["bitget"]
    taker = 2 * (o["taker"] + b["taker"])
    maker1 = 2 * min(o["maker"] + b["taker"], b["maker"] + o["taker"])
    return {"双吃单": taker, "单边挂单": maker1}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default="config.json")
    ap.add_argument("--data", default="data")
    ap.add_argument("--symbols", nargs="*")
    ap.add_argument("--out", default="report.csv")
    ap.add_argument("--html", default="report.html")
    args = ap.parse_args()

    cfg = json.load(open(args.config))
    p = cfg["backtest"]
    scen = fee_scenarios(cfg["fees_bps"])
    syms = [s.upper() for s in args.symbols] if args.symbols else None

    settlements = load_settlements(args.data)
    tmp = os.path.join(args.data, "_split")
    sym_list = split_by_symbol(args.data, syms, tmp)
    rows, sparks = [], {}
    t_first, t_last = None, None
    for n_sym, sym in enumerate(sym_list, 1):
        d = pd.read_csv(os.path.join(tmp, f"{sym}.csv"), dtype={"venue": "category", "symbol": "category"})
        print(f"回测 {n_sym}/{len(sym_list)} {sym}", flush=True)
        g = build_grid(d, p["grid_ms"], p["stale_ms"])
        if g is None or len(g) < 1000:
            print(f"{sym}: 数据不足，跳过")
            continue
        t_ms = g.index.as_unit("ms").asi8
        mid_t = np.median(t_ms)
        valid_s = sum((t_ms[e - 1] - t_ms[s]) / 1000 for s, e in segments(g.index))
        days_half = valid_s / 86400 / 2

        sweeps = {name: {E: run_symbol(g, E, dict(p, fee_rt_bps=fee, settles=settlements.get(sym)))
                         for E in p["entry_bps_grid"]}
                  for name, fee in scen.items()}
        basis = ((g["okx_bid"] + g["okx_ask"]) - (g["bitget_bid"] + g["bitget_ask"])) / \
                (g["okx_bid"] + g["okx_ask"] + g["bitget_bid"] + g["bitget_ask"]) * 2e4

        mu = basis.ewm(halflife=pd.Timedelta(minutes=p["mean_halflife_min"]), times=g.index).mean()
        sparks[sym] = spark_series(basis - mu)
        t_first = min(t_first or t_ms[0], t_ms[0])
        t_last = max(t_last or t_ms[-1], t_ms[-1])

        for name, fee in scen.items():
            sweep = sweeps[name]
            best_E, best_is = None, None
            for E, tr in sweep.items():
                s_is = summarize(tr[tr["t_ms"] < mid_t], days_half, fee, p)
                if best_is is None or s_is["apr_pct"] > best_is["apr_pct"]:
                    best_E, best_is = E, s_is
            tr = sweep[best_E]
            if best_is["apr_pct"] <= 0:                 # 前半段没有赚钱的阈值 → 不交易
                tr = tr.iloc[0:0]
            s_oos = summarize(tr[tr["t_ms"] >= mid_t], days_half, fee, p)
            verdict = "做" if best_is["apr_pct"] > 0 and s_oos["apr_pct"] > 0 else "不做"
            if valid_s / 3600 < p.get("min_hours", 24):
                verdict = "数据不足"
            rows.append(dict(
                symbol=sym, fee_scenario=name, verdict=verdict, fee_rt_bps=fee, rule_version=RULE_VERSION,
                hours=round(valid_s / 3600, 1), basis_std_bps=round(basis.std(), 2),
                entry_bps=best_E if best_is["apr_pct"] > 0 else np.nan,
                is_apr_pct=round(best_is["apr_pct"], 1),
                oos_apr_pct=round(s_oos["apr_pct"], 1),
                oos_cycles_day=round(s_oos["cycles_day"], 1),
                oos_gross_bps_per_cycle=round(s_oos["gross_bps"], 2),
                oos_win=round(s_oos["win"], 2) if s_oos["trades"] else np.nan,
                oos_hold_min=round(s_oos["hold_min"], 1) if s_oos["trades"] else np.nan,
                oos_depth_med_usd=round(s_oos["depth_med"]) if s_oos["trades"] else np.nan,
                oos_spread_usd_day=round(s_oos["spread_usd_day"], 2),
                oos_fee_usd_day=round(s_oos["fee_usd_day"], 2),
                oos_net_usd_day=round(s_oos["net_usd_day"], 2),
                oos_net_bps_day=round(s_oos["net_bps_day"], 2),
            ))

    shutil.rmtree(tmp, ignore_errors=True)
    if not rows:
        raise SystemExit("没有可分析的品种")
    rep = pd.DataFrame(rows).sort_values(["fee_scenario", "oos_apr_pct"], ascending=[True, False])
    rep.to_csv(args.out, index=False, encoding="utf-8-sig")

    notional = p["notional_usd_per_leg"]
    print(f"\n每腿名义 {notional} USD，{p['leverage']}x 杠杆；年化按占用保证金算。")
    print("is_ = 前半段（用来挑阈值），oos_ = 后半段（真正要看的）\n")
    pd.set_option("display.width", 200)
    pd.set_option("display.max_columns", 20)
    for name in scen:
        r = rep[rep["fee_scenario"] == name].drop(columns="fee_scenario")
        print(f"=== {name}：往返手续费 {scen[name]:.1f} bps ===")
        print(r.to_string(index=False))
        thin = r[r["oos_depth_med_usd"] < notional]["symbol"].tolist()
        if thin:
            print(f"注意：{' '.join(thin)} 的盘口一档深度中位数小于每腿名义，实际滑点会比回测大")
        print()
    import report_html
    meta = dict(t_first=int(t_first), t_last=int(t_last), notional=notional, leverage=p["leverage"],
                capital=2 * notional / p["leverage"], latency_ms=p["latency_ms"],
                scenarios=scen, halflife_min=p["mean_halflife_min"])
    with open(args.html, "w", encoding="utf-8") as f:
        f.write(report_html.render(meta, rep, sparks))
    print(f"已保存 {args.out} 和 {args.html}（用浏览器打开）")


if __name__ == "__main__":
    main()
