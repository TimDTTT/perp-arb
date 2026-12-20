"""
消息提醒。支持三种推送方式，用环境变量配置其中一个（密钥相当于密码，不放进 config.json 或 git）：
  PERP_ARB_SERVERCHAN_KEY   Server酱 SendKey：推送到个人微信（关注"方糖"服务号）
  PERP_ARB_PUSHPLUS_TOKEN   PushPlus token：推送到个人微信
  PERP_ARB_WECOM_WEBHOOK    企业微信群机器人 Webhook（完整地址，或只填 key= 后面那一串）

提醒内容：
  - 资金费差出现"候选"币 / 候选币消失
  - 提前关注：某个币当前资金费差很大，且近 24 小时也在收钱（行情变热的早期信号）
  - 行情连接断开超过几分钟 / 恢复
  - 程序启动
  - 每日汇总
"""
import asyncio
import collections
import json
import logging
import os
import re
import time
import urllib.request

import funding_diff

log = logging.getLogger("alerts")
WECOM = "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key="


CHANNEL_NAMES = {"serverchan": "Server酱（个人微信）", "pushplus": "PushPlus（个人微信）", "wecom": "企业微信群机器人"}


def channel_from_env(env=None):
    """返回 (方式, 密钥或地址)；都没设置时返回 None。"""
    env = os.environ if env is None else env
    for kind, var in (("serverchan", "PERP_ARB_SERVERCHAN_KEY"), ("pushplus", "PERP_ARB_PUSHPLUS_TOKEN"),
                      ("wecom", "PERP_ARB_WECOM_WEBHOOK")):
        v = env.get(var, "").strip()
        if v:
            if kind == "wecom" and not v.startswith("http"):
                v = WECOM + v
            return kind, v
    return None


def _plain_md(content):
    return re.sub(r"</?font[^>]*>", "", content)


def build_request(channel, title, content):
    """返回 (url, 请求体 bytes, Content-Type)。"""
    kind, key = channel
    if kind == "wecom":
        body = {"msgtype": "markdown", "markdown": {"content": content[:4000]}}
        return key, json.dumps(body).encode(), "application/json"
    text = _plain_md(content)
    if kind == "pushplus":
        body = {"token": key, "title": title[:100], "content": text, "template": "markdown"}
        return "https://www.pushplus.plus/send", json.dumps(body).encode(), "application/json"
    m = re.match(r"^sctp(\d+)t", key)                     # Server酱³ 的 SendKey 以 sctp 开头
    url = f"https://{m.group(1)}.push.ft07.com/send/{key}.send" if m else f"https://sctapi.ftqq.com/{key}.send"
    body = {"title": title[:32], "desp": text}
    return url, json.dumps(body).encode(), "application/json"


def post_message(channel, title, content, timeout=10):
    """发一条消息。返回 (成功?, 说明)。"""
    url, body, ctype = build_request(channel, title, content)
    req = urllib.request.Request(url, data=body, headers={"Content-Type": ctype})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            j = json.loads(r.read().decode())
    except Exception as e:
        return False, repr(e)
    if channel[0] == "wecom":
        return j.get("errcode") == 0, j.get("errmsg", "")
    if channel[0] == "pushplus":
        return j.get("code") == 200, str(j.get("msg", ""))
    return j.get("code") == 0, str(j.get("message") or j.get("info") or "")


class Alerter:
    def __init__(self, app, channel, cfg, state_path, sender=post_message, clock=time.time):
        self.app, self.channel, self.sender, self.clock = app, channel, sender, clock
        self.state_path = state_path
        self.recent = collections.deque(maxlen=20)       # (时间, 标题, 成功?, 说明)
        self.down_since, self.down_alerted = {}, set()
        self.cand_prev = None
        self.last = {}                                    # 提醒类型:品种 -> 上次发送时间
        self.daily_done = ""
        try:
            with open(state_path, encoding="utf-8") as f:
                s = json.load(f)
            self.last, self.daily_done = s.get("last", {}), s.get("daily_done", "")
        except (OSError, ValueError):
            pass
        self.reload(cfg)

    def reload(self, cfg):
        a = cfg.get("alerts", {})
        self.daily_hour = int(a.get("daily_hour", 9))
        self.tz_h = float(a.get("tz_offset_h", 8))
        self.conn_down_s = float(a.get("conn_down_min", 5)) * 60
        self.early_bps = float(a.get("early_diff_bps", 30))
        self.cooldown_s = float(a.get("cooldown_h", 12)) * 3600

    @property
    def configured(self):
        return bool(self.channel)

    @property
    def channel_name(self):
        return CHANNEL_NAMES.get(self.channel[0], "") if self.channel else ""

    def _save(self):
        tmp = self.state_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"last": self.last, "daily_done": self.daily_done}, f)
        os.replace(tmp, self.state_path)

    def _local(self, t=None):
        return time.gmtime((t if t is not None else self.clock()) + self.tz_h * 3600)

    def _stamp(self):
        return time.strftime("%m-%d %H:%M", self._local())

    async def send(self, title, lines):
        content = f"**{title}**\n" + "\n".join(lines) + f"\n<font color=\"comment\">{self._stamp()} · 套利控制台</font>"
        if not self.channel:
            ok, msg = False, "没有设置推送密钥（PERP_ARB_SERVERCHAN_KEY）"
        else:
            ok, msg = await asyncio.get_running_loop().run_in_executor(
                None, self.sender, self.channel, title, content)
        self.recent.appendleft((int(self.clock() * 1000), title, ok, msg))
        (log.info if ok else log.warning)("提醒 %s：%s %s", title, "已发送" if ok else "发送失败", msg)
        return ok, msg

    def _due(self, key):
        return self.clock() - self.last.get(key, 0) >= self.cooldown_s

    # ------------------------------------------------------------ 各项检查
    async def check_connections(self):
        st, now = self.app.stats, self.clock()
        back = []
        for name in sorted(st.connected):
            dead = not st.connected.get(name) or now - st.last_msg.get(name, 0) > 120
            if dead:
                self.down_since.setdefault(name, now)
                if now - self.down_since[name] >= self.conn_down_s and name not in self.down_alerted:
                    self.down_alerted.add(name)
                    await self.send("⚠ 行情连接断开", [
                        f"> {name} 已经断开 {int((now - self.down_since[name]) / 60)} 分钟，程序在自动重连",
                        f"> 最近错误：{st.last_error.get(name, '—')}",
                        "> 持续不恢复的话，检查服务器网络"])
            else:
                self.down_since.pop(name, None)
                if name in self.down_alerted:
                    self.down_alerted.discard(name)
                    back.append(name)
        if back:
            await self.send("✅ 行情连接已恢复", [f"> {' '.join(back)}"])

    async def check_funding(self, rows):
        if not any(r.get("d3") is not None for r in rows):
            return                                       # 历史记录还没拉到
        cand = {r["symbol"]: r for r in rows if r.get("candidate")}
        new = [r for s, r in cand.items() if (self.cand_prev is None or s not in self.cand_prev)
               and self._due("cand:" + s)]
        gone = [s for s in (self.cand_prev or {}) if s not in cand and "cand:" + s in self.last]
        if new:
            await self.send(f"🟢 资金费差候选：{' '.join(r['symbol'] for r in new)}", [
                f"> **{r['symbol']}** {r['direction']}：近 3 天每天收 {r['d3']:+.1f} bps，"
                f"近 7 天 {r['d7']:+.1f}，稳定 {r['stable'][0]}/{r['stable'][1]} 天，"
                f"回本 {r['breakeven_days']} 天，预估年化 <font color=\"info\">{r['apr_pct']:+.1f}%</font>"
                for r in new] + ["", "打开网页「资金费差」查看。目前只观察，不会自动开仓。"])
            for r in new:
                self.last["cand:" + r["symbol"]] = self.clock()
        if gone:
            await self.send(f"⚪ 不再是候选：{' '.join(gone)}", ["> 资金费差变小或不稳定了"])
            for s in gone:
                self.last.pop("cand:" + s, None)
        self.cand_prev = cand
        early = [r for r in rows if not r.get("candidate") and (r.get("now_daily_bps") or 0) >= self.early_bps
                 and (r.get("d1") or 0) >= self.early_bps / 2 and self._due("early:" + r["symbol"])]
        if early:
            await self.send("🟡 提前关注：资金费差变大", [
                f"> **{r['symbol']}** {r['direction']}：当前每天差 {r['now_daily_bps']:.1f} bps，"
                f"近 24 小时实收 {r['d1']:+.1f} bps/天" for r in early] +
                ["", "还没有连续几天的记录，先观察，等它变成「候选」。"])
            for r in early:
                self.last["early:" + r["symbol"]] = self.clock()
        if new or gone or early:
            self._save()

    async def check_daily(self, rows):
        lt = self._local()
        day = time.strftime("%Y-%m-%d", lt)
        if lt.tm_hour != self.daily_hour or self.daily_done == day:
            return
        self.daily_done = day
        self._save()
        a = self.app
        s = a.engine.state()["summary"] if a.engine else {}
        conns = a.stats.connected
        ok_n = sum(1 for v in conns.values() if v)
        top = sorted((r for r in rows if r.get("d3") is not None), key=lambda r: -r["d3"])[:3]
        cand = [r["symbol"] for r in rows if r.get("candidate")]
        await self.send("📋 每日汇总", [
            f"> 运行 {(self.clock() - a.started) / 3600:.0f} 小时，行情连接 {ok_n}/{len(conns)} 正常",
            f"> 价差策略（模拟）：24h {s.get('d_cycles', 0)} 笔，净 {s.get('d_net', 0):+.2f} USD，当前持仓 {s.get('open_positions', 0)}",
            f"> 资金费差候选：{' '.join(cand) if cand else '无'}",
            "> 近 3 天资金费差最大：" + ("、".join(f"{r['symbol']} {r['d3']:+.1f} bps/天（年化 {r['apr_pct']:+.1f}%）"
                                          for r in top) if top else "—")])

    async def run(self, every_s=60, funding_every_s=600):
        await self.send("🚀 套利控制台已启动", [f"> {len(self.app.symbols)} 个品种，{'演示模式' if self.app.args.demo else '实时行情'}"])
        last_f = 0
        while True:
            await asyncio.sleep(every_s)
            try:
                await self.check_connections()
                rows = self.app.funding_rows()
                if self.clock() - last_f >= funding_every_s:
                    last_f = self.clock()
                    await self.check_funding(rows)
                await self.check_daily(rows)
            except Exception:
                log.exception("提醒检查出错")
