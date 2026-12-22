"""
放量突破回测用的美股数据：只取在 Bitget 上有对应代币（Ondo / xStocks 现货代币、股票永续合约）的美股和 ETF，
用真实的美股日线（Yahoo Finance，失败时用 Stooq）。
"""
import csv
import datetime as dt
import io
import json
import urllib.request

import collector

# 候选名单：Bitget 上常见的美股代币（股票合约 + Ondo / xStocks）。运行时会去 Bitget 核对，只保留真的有代币的。
UNIVERSE = [
    "AAPL", "MSFT", "NVDA", "AMZN", "GOOGL", "META", "TSLA", "AVGO", "AMD", "NFLX", "ORCL", "PLTR", "COIN", "MSTR",
    "HOOD", "CRCL", "TSM", "INTC", "MU", "QCOM", "ARM", "ADBE", "CRM", "SNOW", "UBER", "SHOP", "PYPL", "BABA",
    "JD", "PDD", "NIO", "XYZ", "IBM", "CSCO", "DIS", "NKE", "KO", "PEP", "MCD", "WMT", "COST", "JPM", "BAC", "GS",
    "V", "MA", "LLY", "UNH", "JNJ", "PFE", "MRNA", "XOM", "CVX", "BA", "GE", "CAT", "SBUX", "ABNB", "RBLX", "RDDT",
    "SMCI", "MARA", "RIOT", "CRWD", "PANW", "NOW", "INTU", "AMAT", "LRCX", "ASML", "APP", "SPOT", "DELL", "ANET",
    "SPY", "QQQ", "IWM", "DIA", "GLD", "SLV", "TLT",
]
MARKET = "SPY"          # 大盘过滤用：SPY 收盘在 50 日均线上方才算大盘上涨


def _get(url, timeout=20):
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (X11; Linux x86_64)", "Accept": "*/*"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode()


# ---------------------------------------------------------------- 美股日线
def _from_yahoo(t, years):
    d = json.loads(_get(f"https://query1.finance.yahoo.com/v8/finance/chart/{t}?range={years}y&interval=1d&includePrePost=false"))
    r = d["chart"]["result"][0]
    q = r["indicators"]["quote"][0]
    out = []
    for k, ts in enumerate(r.get("timestamp") or []):
        o, h, l, c, v = (q[x][k] for x in ("open", "high", "low", "close", "volume"))
        if None in (o, h, l, c, v) or c <= 0:
            continue
        day = dt.datetime.fromtimestamp(ts, dt.timezone.utc).date()
        out.append((_day_ms(day), float(o), float(h), float(l), float(c), float(v) * float(c)))
    return out


def _from_stooq(t, years):
    txt = _get(f"https://stooq.com/q/d/l/?s={t.lower().replace('.', '-')}.us&i=d")
    since = dt.date.today() - dt.timedelta(days=365 * years)
    out = []
    for row in csv.DictReader(io.StringIO(txt)):
        try:
            day = dt.date.fromisoformat(row["Date"])
            o, h, l, c, v = (float(row[k]) for k in ("Open", "High", "Low", "Close", "Volume"))
        except (KeyError, ValueError):
            continue
        if day >= since and c > 0:
            out.append((_day_ms(day), o, h, l, c, v * c))
    return out


def _day_ms(day):
    """一天用 UTC 0 点的毫秒数表示（只用来排序和显示日期）。"""
    return int(dt.datetime(day.year, day.month, day.day, tzinfo=dt.timezone.utc).timestamp() * 1000)


def fetch_daily(t, years=10, now=None):
    """[(日期ms, 开, 高, 低, 收, 成交额美元)]，拆股已调整，去掉还没收盘的当天。"""
    last = None
    for f in (_from_yahoo, _from_stooq):
        try:
            cs = f(t, years)
            if len(cs) > 60:
                break
        except Exception as ex:
            last = ex
            cs = []
    if not cs:
        raise RuntimeError(f"{t} 日线拉取失败：{last}")
    cs = sorted({c[0]: c for c in cs}.values())
    now = now or dt.datetime.now(dt.timezone.utc)
    # 美东 16:00 收盘 = UTC 20:00（夏令时）或 21:00；当天 UTC 21:30 之前，最后一根当作还没走完
    if cs and cs[-1][0] + int(21.5 * 3_600_000) > now.timestamp() * 1000:
        cs = cs[:-1]
    return cs


# ---------------------------------------------------------------- 季度交割日（每年 3/6/9/12 月第三个星期五）
def quad_witching(ms):
    d = dt.datetime.fromtimestamp(ms / 1000, dt.timezone.utc).date()
    return d.month in (3, 6, 9, 12) and d.weekday() == 4 and 15 <= d.day <= 21


# ---------------------------------------------------------------- Bitget 上有没有代币
def bitget_tokens(tickers):
    """{美股代码: ["NVDAON（Ondo 现货）", "NVDAUSDT（股票合约）", ...]}。拿不到 Bitget 的列表时返回 None。"""
    spot, fut = set(), set()
    try:
        for x in collector.http_json(f"{collector.BG_REST}/api/v2/spot/public/symbols", 20)["data"]:
            if x.get("status", "online") in ("online", "gray"):
                spot.add(x.get("baseCoin", "").upper())
    except Exception:
        pass
    try:
        for x in collector.http_json(f"{collector.BG_REST}/api/v2/mix/market/contracts?productType=USDT-FUTURES", 20)["data"]:
            if x.get("symbolStatus", "normal") == "normal":
                fut.add(x.get("baseCoin", "").upper())
    except Exception:
        pass
    if not spot and not fut:
        return None
    out = {}
    for t in tickers:
        k = t.replace("-", "").replace(".", "").upper()
        hit = []
        if k + "ON" in spot:
            hit.append(f"{k}ON（Ondo 现货）")
        if k + "X" in spot:
            hit.append(f"{k}X（xStocks 现货）")
        if k in fut:
            hit.append(f"{k}USDT（股票合约）")
        if hit:
            out[t] = hit
    return out


# ---------------------------------------------------------------- 演示
def demo(years=6, seed=21):
    import breakout
    names = UNIVERSE[:30]
    data = breakout.demo("1D", 365 * years, n_sym=30, seed=seed)
    data = {n: [c for c in cs if dt.datetime.fromtimestamp(c[0] / 1000, dt.timezone.utc).weekday() < 5]
            for n, cs in zip(names, data.values())}
    data[MARKET] = data.pop(names[0])
    return data, {n: [f"{n}ON（Ondo 现货）"] for n in data}
