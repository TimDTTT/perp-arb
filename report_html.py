"""把回测结果渲染成一个独立的 HTML 页面（不依赖网络，直接用浏览器打开）。"""
import json
import math

TEMPLATE = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>OKX × Bitget 价差回测</title>
<style>
  :root {
    --page: #0b0b0b; --surface: #191919; --surface-2: #222222;
    --ink: #efefef; --ink-2: #9c9c9c; --grid: #303030; --axis: #474747;
    --pos: #53c556; --neg: #eb6263; --warn: #fbb315; --series: #338ced;
  }
  * { box-sizing: border-box; }
  body { margin: 0; background: var(--page); color: var(--ink);
         font: 14px/1.45 -apple-system, BlinkMacSystemFont, "PingFang SC", "Microsoft YaHei", sans-serif; }
  .wrap { max-width: 1320px; margin: 0 auto; padding: 28px 24px 48px; }
  h1 { font-size: 22px; font-weight: 600; margin: 0 0 4px; }
  .sub { color: var(--ink-2); font-size: 13px; }
  .bar { display: flex; flex-wrap: wrap; gap: 12px; align-items: center; margin: 22px 0 16px; }
  .seg { display: inline-flex; background: var(--surface); border: 1px solid var(--grid);
         border-radius: 8px; padding: 3px; }
  .seg button { background: none; border: 0; color: var(--ink-2); font: inherit; padding: 6px 14px;
                border-radius: 6px; cursor: pointer; }
  .seg button.on { background: var(--surface-2); color: var(--ink); box-shadow: inset 0 0 0 1px var(--axis); }
  .seg button:focus-visible { outline: 2px solid var(--series); }
  label.chk { color: var(--ink-2); font-size: 13px; cursor: pointer; user-select: none; }
  .tiles { display: grid; grid-template-columns: repeat(auto-fit, minmax(200px, 1fr)); gap: 12px; margin-bottom: 18px; }
  .tile { background: var(--surface); border: 1px solid var(--grid); border-radius: 10px; padding: 14px 16px; }
  .tile .k { color: var(--ink-2); font-size: 12px; }
  .tile .v { font-size: 26px; font-weight: 600; font-variant-numeric: tabular-nums; margin-top: 2px; }
  .tile .n { color: var(--ink-2); font-size: 12px; margin-top: 2px; }
  .tablebox { background: var(--surface); border: 1px solid var(--grid); border-radius: 10px; overflow-x: auto; }
  table { width: 100%; border-collapse: collapse; font-variant-numeric: tabular-nums; }
  th { text-align: right; font-weight: 500; color: var(--ink-2); font-size: 12px; padding: 10px 12px;
       border-bottom: 1px solid var(--grid); white-space: nowrap; cursor: pointer; user-select: none;
       position: sticky; top: 0; background: var(--surface); }
  th .s { display: block; font-size: 11px; opacity: .8; }
  th:first-child, td:first-child { text-align: left; }
  th.sorted::after { content: " ▾"; } th.sorted.asc::after { content: " ▴"; }
  td { text-align: right; padding: 9px 12px; border-bottom: 1px solid var(--grid); white-space: nowrap; }
  td .s { display: block; color: var(--ink-2); font-size: 12px; }
  tr:last-child td { border-bottom: 0; }
  tr.skip td { opacity: .55; }
  tr:hover td { background: #1f1f1f; }
  .sym { font-weight: 600; }
  .pos { color: var(--pos); } .neg { color: var(--neg); } .muted { color: var(--ink-2); }
  .badge { display: inline-block; font-size: 12px; padding: 1px 8px; border-radius: 10px; border: 1px solid; }
  .badge.go { color: var(--pos); border-color: var(--pos); }
  .badge.no { color: var(--ink-2); border-color: var(--axis); }
  .thin { color: var(--warn); }
  td.spark { padding: 4px 12px; }
  svg.sp { display: block; overflow: visible; }
  #tip { position: fixed; pointer-events: none; background: #000; border: 1px solid var(--axis);
         color: var(--ink); font-size: 12px; padding: 6px 8px; border-radius: 6px; display: none; z-index: 10;
         font-variant-numeric: tabular-nums; white-space: nowrap; }
  .notes { color: var(--ink-2); font-size: 12.5px; margin-top: 18px; line-height: 1.7; }
  .notes b { color: var(--ink); font-weight: 500; }
</style>
</head>
<body>
<div class="wrap">
  <h1>OKX × Bitget 永续价差回测</h1>
  <div class="sub" id="meta"></div>

  <div class="bar">
    <div class="seg" id="scen" role="tablist" aria-label="手续费情景"></div>
    <label class="chk"><input type="checkbox" id="onlygo"> 只看"做"的品种</label>
  </div>

  <div class="tiles" id="tiles"></div>

  <div class="tablebox">
    <table>
      <thead><tr id="head"></tr></thead>
      <tbody id="body"></tbody>
    </table>
  </div>

  <div class="notes">
    <b>怎么读：</b>入场阈值只用前半段数据挑选，表里的收益、循环、胜率都是<b>后半段（样本外）</b>的结果，换算成每天。
    "前半段年化"和样本外差很多，说明阈值是碰运气挑出来的。<br>
    <b>结论"做"</b>：前后两半都赚钱。<b>"数据不足"</b>：有效数据少于 24 小时，模拟交易继续用默认阈值。<b>每笔毛利</b>必须明显大于往返手续费才有意义。
    <span class="thin">⚠ 深度</span>：开仓时一档深度中位数小于每腿名义金额，回测已经按一档的量缩小了下单金额，所以这个币赚得少。<br>
    <b>价差偏离</b>小图：OKX 相对 Bitget 的价差减去它的 __HL__ 分钟均值（bps），线是均值，浅色带是区间，虚线是入场阈值。
    碰到虚线的次数越多，循环越多。<br>
    <b>"交易太少"</b>：赚钱但前后半段有一边不足 5 笔，可能只是运气，模拟交易继续用默认阈值。<br>
    <b>已计入：</b>手续费、买卖价差、下单延迟、资金费（按结算前的预测费率）、下单金额不超过盘口一档的量。
    <b>未计入：</b>一边成交另一边没成交的风险、两个交易所之间划转资金的费用。
  </div>
</div>
<div id="tip"></div>

<script>
const META = __META__;
const ROWS = __ROWS__;
const SPARKS = __SPARKS__;

const MINUS = "−";
const fmt = (v, d = 2, sign = false) => {
  if (v === null || v === undefined || Number.isNaN(v)) return "—";
  const s = Math.abs(v).toLocaleString("en-US", { minimumFractionDigits: d, maximumFractionDigits: d });
  if (v < 0) return MINUS + s;
  return (sign && v > 0 ? "+" : "") + s;
};
const cls = v => (v > 0 ? "pos" : v < 0 ? "neg" : "muted");
const dt = ms => new Date(ms).toLocaleString("zh-CN", { hour12: false, month: "2-digit", day: "2-digit",
                                                        hour: "2-digit", minute: "2-digit" });

const scenNames = Object.keys(META.scenarios);
let scen = scenNames[0], onlyGo = false, sortKey = "oos_apr_pct", sortAsc = false;

document.getElementById("meta").textContent =
  `数据 ${dt(META.t_first)} – ${dt(META.t_last)} · 每腿名义 ${META.notional} USD · ${META.leverage}x 杠杆` +
  `（每个品种占用保证金 ${META.capital} USD）· 下单延迟 ${META.latency_ms}ms · 两腿都按对手价成交`;

const COLS = [
  { k: "symbol", t: "品种", f: r => `<span class="sym">${r.symbol}</span>` },
  { k: "verdict", t: "结论", f: r => r.verdict === "做" ? '<span class="badge go">✓ 做</span>'
      : r.verdict === "数据不足" ? `<span class="badge no" title="有效数据 ${r.hours} 小时，不足以判断">数据不足</span>`
      : r.verdict === "交易太少" ? `<span class="badge no" title="赚钱，但样本外只有 ${r.oos_trades} 笔，可能只是运气">交易太少</span>` : '<span class="badge no">不做</span>' },
  { k: "oos_net_usd_day", t: "净收益", s: "bps/天 · USD/天",
    f: r => `<span class="${cls(r.oos_net_bps_day)}">${fmt(r.oos_net_bps_day, 1, true)} bps</span><span class="s">${fmt(r.oos_net_usd_day, 2, true)}</span>` },
  { k: "oos_spread_usd_day", t: "价差", s: "USD/天", f: r => `<span class="${cls(r.oos_spread_usd_day)}">${fmt(r.oos_spread_usd_day, 2, true)}</span>` },
  { k: "oos_fee_usd_day", t: "手续费", s: "USD/天 · 往返",
    f: r => `${fmt(r.oos_fee_usd_day, 2)}<span class="s">${fmt(r.fee_rt_bps, 1)} bps</span>` },
  { k: "oos_funding_usd_day", t: "资金费", s: "USD/天", f: r => `<span class="${cls(r.oos_funding_usd_day)}">${fmt(r.oos_funding_usd_day, 2, true)}</span>` },
  { k: "oos_cycles_day", t: "24h 循环", s: "其中止损", f: r => `${fmt(r.oos_cycles_day, 1)}<span class="s">${r.oos_stops ? r.oos_stops + " 笔止损" : "—"}</span>` },
  { k: "oos_gross_bps_per_cycle", t: "每笔毛利", s: "bps · 预期净利阈值",
    f: r => `${fmt(r.oos_gross_bps_per_cycle, 1)}<span class="s">${r.entry_bps == null || Number.isNaN(r.entry_bps) ? "—" : "≥ " + r.entry_bps}</span>` },
  { k: "oos_win", t: "胜率", f: r => r.oos_win == null || Number.isNaN(r.oos_win) ? "—" : Math.round(r.oos_win * 100) + "%" },
  { k: "oos_hold_min", t: "持仓", s: "分钟中位", f: r => fmt(r.oos_hold_min, 1) },
  { k: "oos_depth_med_usd", t: "一档深度", s: "USD 中位",
    f: r => r.oos_depth_med_usd == null || Number.isNaN(r.oos_depth_med_usd) ? "—" :
      (r.oos_depth_med_usd < META.notional ? `<span class="thin">⚠ ${fmt(r.oos_depth_med_usd, 0)}</span>` : fmt(r.oos_depth_med_usd, 0)) },
  { k: "oos_apr_pct", t: "样本外年化", s: "前半段",
    f: r => `<span class="${cls(r.oos_apr_pct)}">${fmt(r.oos_apr_pct, 1, true)}%</span><span class="s">${fmt(r.is_apr_pct, 1, true)}%</span>` },
  { k: "basis_std_bps", t: "价差偏离", s: "bps，全时段", spark: true },
];

function renderScen() {
  const box = document.getElementById("scen");
  box.innerHTML = "";
  for (const n of scenNames) {
    const b = document.createElement("button");
    b.textContent = `${n} · 往返 ${META.scenarios[n]} bps`;
    b.className = n === scen ? "on" : "";
    b.setAttribute("role", "tab");
    b.setAttribute("aria-selected", n === scen);
    b.onclick = () => { scen = n; render(); };
    box.appendChild(b);
  }
}

function tiles(rows) {
  const go = rows.filter(r => r.verdict === "做");
  const net = go.reduce((a, r) => a + r.oos_net_usd_day, 0);
  const cap = go.length * META.capital;
  const apr = cap ? net / cap * 365 * 100 : 0;
  const cyc = go.reduce((a, r) => a + r.oos_cycles_day, 0);
  const T = [
    ["组合净收益", `${fmt(net, 2, true)}`, `USD/天，只算"做"的品种`, cls(net)],
    ["组合年化", `${fmt(apr, 1, true)}%`, `按占用保证金 ${fmt(cap, 0)} USD`, cls(apr)],
    ["可做品种", `${go.length} / ${rows.length}`, "样本内外都赚钱", ""],
    ["每天循环", fmt(cyc, 1), "可做品种合计", ""],
  ];
  document.getElementById("tiles").innerHTML = T.map(([k, v, n, c]) =>
    `<div class="tile"><div class="k">${k}</div><div class="v ${c}">${v}</div><div class="n">${n}</div></div>`).join("");
}

function spark(sym, entry) {
  const S = SPARKS[sym] || [];
  const W = 170, H = 38;
  if (!S.length) return "";
  const absv = S.flatMap(p => [Math.abs(p[2]), Math.abs(p[3])]).sort((a, b) => a - b);
  let lim = absv[Math.floor(absv.length * 0.98)] || 1;
  if (entry) lim = Math.max(lim, entry * 1.15);
  const x = i => (i / (S.length - 1 || 1)) * W;
  const y = v => H / 2 - Math.max(-1, Math.min(1, v / lim)) * (H / 2 - 2);
  const band = S.map((p, i) => `${x(i).toFixed(1)},${y(p[3]).toFixed(1)}`).join(" ") + " " +
               S.map((p, i) => `${x(i).toFixed(1)},${y(p[2]).toFixed(1)}`).reverse().join(" ");
  const line = S.map((p, i) => `${x(i).toFixed(1)},${y(p[1]).toFixed(1)}`).join(" ");
  const ref = entry ? [entry, -entry].map(v =>
    `<line x1="0" x2="${W}" y1="${y(v)}" y2="${y(v)}" stroke="#9c9c9c" stroke-width="1" stroke-dasharray="3 3"/>`).join("") : "";
  return `<svg class="sp" width="${W}" height="${H}" data-sym="${sym}" data-lim="${lim}" role="img"
      aria-label="${sym} 价差偏离走势">
    <line x1="0" x2="${W}" y1="${H / 2}" y2="${H / 2}" stroke="#474747" stroke-width="1"/>
    ${ref}
    <polygon points="${band}" fill="#338ced" fill-opacity=".22"/>
    <polyline points="${line}" fill="none" stroke="#338ced" stroke-width="1.5" stroke-linejoin="round"/>
    <line class="cross" x1="0" x2="0" y1="0" y2="${H}" stroke="#efefef" stroke-width="1" visibility="hidden"/>
    <rect width="${W}" height="${H}" fill="transparent"/>
  </svg>`;
}

function render() {
  renderScen();
  let rows = ROWS.filter(r => r.fee_scenario === scen);
  tiles(rows);
  if (onlyGo) rows = rows.filter(r => r.verdict === "做");
  const val = r => {
    const v = sortKey === "verdict" ? (r.verdict === "做" ? 1 : 0) : r[sortKey];
    return v == null || Number.isNaN(v) ? -Infinity : v;
  };
  rows.sort((a, b) => sortKey === "symbol" ? (sortAsc ? 1 : -1) * a.symbol.localeCompare(b.symbol)
                                           : (sortAsc ? 1 : -1) * (val(a) - val(b)));
  document.getElementById("head").innerHTML = COLS.map(c =>
    `<th data-k="${c.k}" class="${c.k === sortKey ? "sorted" + (sortAsc ? " asc" : "") : ""}">${c.t}${c.s ? `<span class="s">${c.s}</span>` : ""}</th>`).join("");
  document.getElementById("body").innerHTML = rows.map(r =>
    `<tr class="${r.verdict === "做" ? "" : "skip"}">` + COLS.map(c =>
      c.spark ? `<td class="spark">${spark(r.symbol, r.entry_bps)}</td>` : `<td>${c.f(r)}</td>`).join("") + "</tr>").join("")
    || `<tr><td colspan="${COLS.length}" class="muted">这个情景下没有可做的品种</td></tr>`;
  document.querySelectorAll("th").forEach(th => th.onclick = () => {
    const k = th.dataset.k;
    if (k === sortKey) sortAsc = !sortAsc; else { sortKey = k; sortAsc = k === "symbol"; }
    render();
  });
}

document.getElementById("onlygo").onchange = e => { onlyGo = e.target.checked; render(); };

const tip = document.getElementById("tip");
document.addEventListener("mousemove", e => {
  const svg = e.target.closest && e.target.closest("svg.sp");
  document.querySelectorAll("svg.sp .cross").forEach(l => l.setAttribute("visibility", "hidden"));
  if (!svg) { tip.style.display = "none"; return; }
  const S = SPARKS[svg.dataset.sym];
  const r = svg.getBoundingClientRect();
  const i = Math.max(0, Math.min(S.length - 1, Math.round((e.clientX - r.left) / r.width * (S.length - 1))));
  const p = S[i];
  const cx = i / (S.length - 1 || 1) * r.width;
  const cross = svg.querySelector(".cross");
  cross.setAttribute("x1", cx); cross.setAttribute("x2", cx); cross.setAttribute("visibility", "visible");
  tip.innerHTML = `<b>${svg.dataset.sym}</b> · ${dt(p[0])}<br>偏离均值 ${fmt(p[1], 1, true)} bps<br>` +
                  `<span class="muted">区间 ${fmt(p[2], 1, true)} … ${fmt(p[3], 1, true)}</span>`;
  tip.style.display = "block";
  const tw = tip.offsetWidth;
  tip.style.left = (e.clientX + 14 + tw > innerWidth ? e.clientX - tw - 14 : e.clientX + 14) + "px";
  tip.style.top = (e.clientY + 14) + "px";
});

render();
</script>
</body>
</html>
"""


def _clean(v):
    if isinstance(v, float) and (math.isnan(v) or math.isinf(v)):
        return None
    if hasattr(v, "item"):
        return _clean(v.item())
    return v


def render(meta, rep_df, sparks):
    rows = [{k: _clean(v) for k, v in r.items()} for r in rep_df.to_dict("records")]
    js = lambda o: json.dumps(o, ensure_ascii=False).replace("</", "<\\/")
    return (TEMPLATE.replace("__META__", js(meta))
                    .replace("__ROWS__", js(rows))
                    .replace("__SPARKS__", js(sparks))
                    .replace("__HL__", str(meta["halflife_min"])))
