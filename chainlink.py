"""
Chainlink BTC/USD 实时价格 —— 官方判输赢用的就是这个价格（开始和结束时各取 60 秒平均）。

来源：Polymarket 公开的实时数据接口（不需要账号）。这个接口可能随时调整或下线，所以：
  读得到 → 模型用 Chainlink 的开场价（开场前 60 秒平均）和现价；
  读不到、价格太旧、或这一场开始时还没连上 → 这一场退回用 Bitget 价格，页面上写明原因。
"""
import asyncio
import json
import logging
import time
from collections import deque

import websockets

log = logging.getLogger("chainlink")
URL = "wss://ws-live-data.polymarket.com"
SUB = json.dumps({"action": "subscribe", "subscriptions": [
    {"topic": "crypto_prices_chainlink", "type": "*", "filters": json.dumps({"symbol": "btc/usd"})}]})
KEEP = 80 * 60_000          # 留 80 分钟，够 1 小时场次算开场价
FRESH = 15_000              # 现价超过 15 秒没更新就不用


class Feed:
    def __init__(self):
        self.ticks = deque()            # (时间ms, 价格)，从早到晚
        self.starts = {}                # 场次开始时间 → 开场价，算出来就不再变
        self.error = "还没连上"
        self.why = None                 # 这一轮没用 Chainlink 的原因

    def add(self, ts, px):
        ts, px = int(float(ts)), float(px)
        ts = ts * 1000 if ts < 10 ** 12 else ts
        if px <= 0 or (self.ticks and ts <= self.ticks[-1][0]):
            return 0
        self.ticks.append((ts, px))
        while self.ticks[0][0] < ts - KEEP:
            self.ticks.popleft()
        return 1

    def parse(self, raw):
        """收到一条消息，返回新增了几个价格。格式不认识就忽略。"""
        try:
            m = json.loads(raw)
        except (ValueError, TypeError):
            return 0
        p = m.get("payload") if isinstance(m, dict) else None
        if not isinstance(p, dict) or "chainlink" not in str(m.get("topic", "chainlink")) \
                or str(p.get("symbol", "btc/usd")).lower() != "btc/usd":
            return 0
        n = 0
        for d in (p["data"] if isinstance(p.get("data"), list) else [p]):
            try:
                n += self.add(d["timestamp"], d["value"])
            except (KeyError, TypeError, ValueError):
                pass
        return n

    def twap(self, t_end, win=60_000):
        """t_end 之前 60 秒的平均价；这段时间的数据不全就返回 None。"""
        w = [(t, p) for t, p in self.ticks if t_end - win < t <= t_end]
        if len(w) < 3 or w[0][0] > t_end - win + 20_000 or w[-1][0] < t_end - 20_000 or self.ticks[-1][0] <= t_end:
            return None
        return sum(p for _, p in w) / len(w)

    def prices(self, rs, now):
        """这一场的（开场价, 现价）；不能用就返回 None，原因写在 self.why。"""
        cur = self.ticks[-1] if self.ticks else None
        if not cur or now - cur[0] > FRESH:
            self.why = (f"价格延迟了 {(now - cur[0]) // 1000} 秒" if cur else "还没收到价格") + (f"（{self.error}）" if self.error else "")
            return None
        if rs not in self.starts:
            s = self.twap(rs)
            if s is None:
                self.why = "这一场开始时还没连上，缺开场价，下一场开始用"
                return None
            self.starts = {k: v for k, v in self.starts.items() if k > rs - 2 * 3_600_000}
            self.starts[rs] = s
        self.why = None
        return self.starts[rs], cur[1]

    def status(self, now):
        return dict(n=len(self.ticks), age=round((now - self.ticks[-1][0]) / 1000, 1) if self.ticks else None,
                    error=self.error, why=self.why)

    async def run(self):
        while True:
            try:
                async with websockets.connect(URL, ping_interval=None, open_timeout=15) as ws:
                    await ws.send(SUB)
                    self.error, got, ping = "已连接，还没收到价格", time.time(), 0
                    while True:
                        if time.time() - ping > 5:
                            await ws.send("PING"); ping = time.time()
                        try:
                            raw = await asyncio.wait_for(ws.recv(), 5)
                        except asyncio.TimeoutError:
                            raw = None
                        if raw is not None and self.parse(raw):
                            self.error, got = None, time.time()
                        if time.time() - got > 60:
                            raise RuntimeError("连上了，但 60 秒没有收到价格")
            except Exception as ex:
                msg = f"{type(ex).__name__}: {ex}"
                if msg != self.error:
                    log.warning("Chainlink 价格读不到：%s", msg)
                self.error = msg
                await asyncio.sleep(10)
