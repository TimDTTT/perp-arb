"""
Polymarket 账户：保存账户、测试连接、实盘下单（用官方 SDK polymarket-client）。

私钥在网页上填写后存在 data/polymarket.account.json（权限 600，data/ 不进 git），任何接口都不会把它发回页面。
需要官方组件：pip install -r requirements-live.txt
下单方式：只发"全部成交否则取消"的市价买单，并带最高价格限制；不挂单、不卖出、不转账。
"""
import json
import os
import re
import threading

SIG = {0: "直接用钱包（资金就在这个钱包里）", 1: "邮箱 / Google 登录的账户", 2: "浏览器钱包登录的账户"}
LOCAL_HOSTS = ("127.0.0.1", "localhost", "[::1]", "::1")
NEED = "缺少官方组件。请在程序目录运行：pip install -r requirements-live.txt，然后重启程序"


def is_local(req):
    """是不是这台电脑自己直接打开的（经过 nginx 等转发的、用域名或局域网地址打开的都不算）。"""
    if req.remote not in ("127.0.0.1", "::1"):
        return False
    if any(h in req.headers for h in ("X-Forwarded-For", "X-Real-IP", "Forwarded", "X-Forwarded-Host")):
        return False
    host = req.headers.get("Host", "")
    return (host.rsplit(":", 1)[0] if not host.endswith("]") else host) in LOCAL_HOSTS


def can_set(req, has_password):
    """在这个页面上设置账户：都允许（按使用者的要求不强制访问密码），只返回提醒。返回 (True, 提醒)。"""
    if is_local(req):
        return True, ""
    https = req.headers.get("X-Forwarded-Proto", getattr(req, "scheme", "")) == "https"
    warn = [] if has_password else ["网站没有设访问密码：知道网址的人都能替换或删除这里的账户，也能开关实盘。"]
    warn += [] if https else ["现在不是 https 加密连接，私钥在传输途中可能被看到。"]
    return True, "".join(warn)


def clean(d):
    """检查页面填的内容。返回 (账户, None) 或 (None, 哪里不对)。"""
    if not isinstance(d, dict):
        return None, "格式不对"
    key = str(d.get("key") or "").strip()
    key = key[2:] if key.lower().startswith("0x") else key
    if not re.fullmatch(r"[0-9a-fA-F]{64}", key):
        return None, "私钥格式不对：应该是 64 位的十六进制字符（前面可以带 0x）"
    try:
        sig = int(d.get("sig", 0))
    except (TypeError, ValueError):
        sig = -1
    if sig not in SIG:
        return None, "登录方式不对"
    funder = str(d.get("funder") or "").strip()
    if sig and not re.fullmatch(r"0x[0-9a-fA-F]{40}", funder):
        return None, "这种登录方式要填 Polymarket 账户地址：0x 开头、后面 40 位（在 Polymarket 个人资料页可以复制）"
    if not sig:
        funder = ""
    # 自动领取赢的钱用的 Relayer API Key（可以不填；填就要两样都填）
    rkey, raddr = str(d.get("relayer_key") or "").strip(), str(d.get("relayer_addr") or "").strip()
    if rkey or raddr:
        if not re.fullmatch(r"[\x21-\x7e]{8,200}", rkey):
            return None, "Relayer API Key 格式不对（不能有空格）"
        if not re.fullmatch(r"0x[0-9a-fA-F]{40}", raddr):
            return None, "Relayer 的 Signer Address 格式不对：0x 开头、后面 40 位"
    return dict(key="0x" + key.lower(), sig=sig, funder=funder, relayer_key=rkey, relayer_addr=raddr), None


def path(data_dir):
    return os.path.join(data_dir, "polymarket.account.json")


def save(data_dir, acct):
    p = path(data_dir)
    fd = os.open(p + ".tmp", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(acct, f)
    os.chmod(p + ".tmp", 0o600)
    os.replace(p + ".tmp", p)
    drop()


def load(data_dir):
    try:
        with open(path(data_dir)) as f:
            return clean(json.load(f))[0]
    except (OSError, ValueError):
        return None


def remove(data_dir):
    drop()
    try:
        os.remove(path(data_dir))
    except FileNotFoundError:
        pass


def public(acct):
    """能给页面看的部分：永远不含私钥。"""
    if not acct:
        return dict(saved=False)
    return dict(saved=True, sig=acct["sig"], sig_name=SIG[acct["sig"]], funder=acct["funder"], auto_claim=bool(acct.get("relayer_key")))


def _scrub(text, acct):
    """报错原文里万一带着私钥，去掉。"""
    k, t = acct["key"], str(text)
    if acct.get("relayer_key"):
        t = t.replace(acct["relayer_key"], "〈Relayer Key〉")
    return t.replace(k, "〈私钥〉").replace(k[2:], "〈私钥〉")[:400]


# ---------------------------------------------------------------- 连接（同一个账户只登录一次，之后复用）
_lock, _cache = threading.Lock(), dict(key=None, client=None)


def _make(acct):
    from eth_account import Account
    from polymarket import SecureClient
    # 一定要给出账户地址：不给的话 SDK 会按"新建一个 Deposit Wallet"处理
    wallet = acct["funder"] or Account.from_key(acct["key"]).address
    if acct.get("relayer_key"):
        from polymarket import RelayerApiKey
        return SecureClient.create(private_key=acct["key"], wallet=wallet, api_key=RelayerApiKey(key=acct["relayer_key"], address=acct["relayer_addr"]))
    return SecureClient.create(private_key=acct["key"], wallet=wallet)


def drop():
    """账户换了或删了：断开旧连接。"""
    with _lock:
        c, _cache["client"], _cache["key"] = _cache["client"], None, None
    try:
        c and c.close()
    except Exception:
        pass


def _client(acct, make):
    k = (acct["key"], acct["funder"], acct.get("relayer_key"))
    if _cache["client"] is None or _cache["key"] != k:
        _cache["client"], _cache["key"] = (make or _make)(acct), k
    return _cache["client"]


def balance(c):
    return round(float(c.get_balance_allowance(asset_type="COLLATERAL").balance) / 1e6, 2)


def test(acct, make=None):
    """登录一次并读余额。不下单、不转账。返回 dict(ok, address, account, wallet_type, balance, error)。"""
    step = "登录 Polymarket"
    try:
        with _lock:
            c = _client(acct, make)
            step = "读取余额"
            return dict(ok=True, address=str(c.signer), account=str(c.wallet), wallet_type=str(c.wallet_type), balance=balance(c))
    except ImportError:
        return dict(ok=False, error=NEED)
    except Exception as ex:
        drop()
        return dict(ok=False, step=step, error="在「" + step + "」这一步失败：" + _scrub(f"{type(ex).__name__}: {ex}", acct))


def even_amount(amount, max_price):
    """离 amount 最近、且 金额 ÷ 最高价 不超过 4 位小数的金额（优先往下取；不到 1 U 就往上取）。"""
    a, q = int(round(amount * 100)), int(round(max_price * 100))
    ok = lambda c: c > 0 and c * 10_000 % q == 0
    down = next((c for c in range(a, 0, -1) if ok(c)), None)
    if down and down >= 100:
        return down / 100
    return next(c for c in range(max(a, 100), a + 200) if ok(c)) / 100


def buy(acct, slug, side, amount, max_price, make=None):
    """
    实盘买入：在 slug 这一场买 side（"up"/"down"），花 amount 美元，成交价不超过 max_price。
    全部成交否则取消。返回 dict(ok=True, spent, shares, price, order_id) 或 dict(ok=False, error)。
    """
    step = "登录 Polymarket"
    try:
        with _lock:
            c = _client(acct, make)
            step = "查找这一场"
            m = c.get_event(slug=slug).markets[0]
            want = "up" if side == "up" else "down"
            o = next((x for x in (m.outcomes.yes, m.outcomes.no) if str(x.label).strip().lower() == want), None)
            if o is None:
                return dict(ok=False, error="这一场里找不到“" + ("涨" if side == "up" else "跌") + "”这一边")
            asset = o.position_id if getattr(m, "version", None) == "v2" else o.token_id
            step = "下单"
            try:
                r = c.place_market_order(asset_id=asset, side="BUY", amount=f"{amount:.2f}", max_price=f"{max_price:.2f}", order_type="FOK")
            except Exception as ex:
                # 交易所要求"到手份数最多 4 位小数"。价格贴近 1 的时候市场的最小价位会变细，官方工具包算出来的份数会多一位而被退回；
                # 订单没有进场。把金额调成能整除的数再发一次。
                if "invalid amounts" not in str(ex):
                    raise
                r = c.place_market_order(asset_id=asset, side="BUY", amount=f"{even_amount(amount, max_price):.2f}", max_price=f"{max_price:.2f}", order_type="FOK")
        if not r.ok:
            why = {"fok_not_filled": "这个价格买不到（没有全部成交，已取消）", "not_enough_balance": "账户余额不够",
                   "market_not_ready": "这一场还不能下单"}.get(r.code, r.code)
            return dict(ok=False, error=f"{why}：{_scrub(r.message, acct)}" if r.message and why == r.code else why)
        spent, shares = float(r.making_amount), float(r.taking_amount)
        if r.status != "matched" or spent <= 0 or shares <= 0:
            return dict(ok=False, unsure=True, order_id=str(r.order_id),
                        error=f"订单已提交但没有立刻确认成交（状态 {r.status}）。请到 Polymarket 网站核对这一笔，订单号 {r.order_id}")
        return dict(ok=True, spent=round(spent, 4), shares=round(shares, 4), price=round(spent / shares, 4), order_id=str(r.order_id), asset=str(asset))
    except ImportError:
        return dict(ok=False, error=NEED)
    except Exception as ex:
        name = type(ex).__name__
        if name == "InsufficientLiquidityError":
            return dict(ok=False, error="这个价格买不到（盘口的量不够）")
        if "fully filled or killed" in str(ex) or "couldn't be fully filled" in str(ex):
            return dict(ok=False, error="这个价格买不到（没有全部成交，已取消，没有花钱）")
        if "not enough balance" in str(ex).lower():
            return dict(ok=False, error="账户余额不够（赢的钱可能还没领回余额）")
        return dict(ok=False, step=step, unsure=step == "下单" and name in ("TransportError", "TimeoutError", "ConnectionLostError"),
                    error="在「" + step + "」这一步失败：" + _scrub(f"{name}: {ex}", acct))


def redeem(acct, asset, make=None):
    """把一笔赢了的持仓领回余额（免 gas，需要 Relayer API Key）。返回 dict(ok) 或 dict(ok=False, error)。"""
    if not acct.get("relayer_key"):
        return dict(ok=False, error="没有填 Relayer API Key")
    try:
        with _lock:
            c = _client(acct, make)
            h = c.redeem_positions(position_id=asset)
        out = h.wait()                                             # 等链上确认，可能要十几秒；这时不占着连接
        return dict(ok=True, tx=str(getattr(out, "transaction_hash", "")))
    except ImportError:
        return dict(ok=False, error=NEED)
    except Exception as ex:
        if "no balance to redeem" in str(ex):
            return dict(ok=True, tx="", note="已经领过了")
        return dict(ok=False, error=_scrub(f"{type(ex).__name__}: {ex}", acct))
