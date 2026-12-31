"""
Polymarket 账户连接（只做"保存账户"和"测试连接"，不下单）。

私钥可以在本机（http://127.0.0.1）填写，也可以在设了访问密码（PERP_ARB_PASSWORD）的网页上填写；
存在 data/polymarket.account.json（权限 600，data/ 不进 git），任何接口都不会把它发回页面。
测试连接需要官方组件：pip install -r requirements-live.txt
"""
import json
import os
import re

HOST, CHAIN = "https://clob.polymarket.com", 137
SIG = {0: "直接用钱包（MetaMask 等私钥，资金就在这个钱包里）", 1: "邮箱 / Google 登录的账户", 2: "浏览器钱包登录的账户"}
LOCAL_HOSTS = ("127.0.0.1", "localhost", "[::1]", "::1")


def is_local(req):
    """是不是这台电脑自己直接打开的（经过 nginx 等转发的、用域名或局域网地址打开的都不算）。"""
    if req.remote not in ("127.0.0.1", "::1"):
        return False
    if any(h in req.headers for h in ("X-Forwarded-For", "X-Real-IP", "Forwarded", "X-Forwarded-Host")):
        return False
    host = req.headers.get("Host", "")
    return (host.rsplit(":", 1)[0] if not host.endswith("]") else host) in LOCAL_HOSTS


def can_set(req, has_password):
    """能不能在这个页面上设置账户：本机直接打开，或者网站设了访问密码。返回 (行不行, 提醒)。"""
    if is_local(req):
        return True, ""
    if not has_password:
        return False, "这个网站没有设访问密码，任何知道网址的人都能打开。请先给程序设置 PERP_ARB_PASSWORD 再来配置账户。"
    https = req.headers.get("X-Forwarded-Proto", getattr(req, "scheme", "")) == "https"
    return True, "" if https else "现在不是 https 加密连接，私钥在传输途中可能被看到。建议用 https 的网址打开再填。"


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
    return dict(key="0x" + key.lower(), sig=sig, funder=funder), None


def path(data_dir):
    return os.path.join(data_dir, "polymarket.account.json")


def save(data_dir, acct):
    p = path(data_dir)
    fd = os.open(p + ".tmp", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(acct, f)
    os.chmod(p + ".tmp", 0o600)
    os.replace(p + ".tmp", p)


def load(data_dir):
    try:
        with open(path(data_dir)) as f:
            return clean(json.load(f))[0]
    except (OSError, ValueError):
        return None


def remove(data_dir):
    try:
        os.remove(path(data_dir))
    except FileNotFoundError:
        pass


def public(acct):
    """能给页面看的部分：永远不含私钥。"""
    if not acct:
        return dict(saved=False)
    return dict(saved=True, sig=acct["sig"], sig_name=SIG[acct["sig"]], funder=acct["funder"])


def _scrub(text, acct):
    """报错原文里万一带着私钥，去掉。"""
    k = acct["key"]
    return str(text).replace(k, "〈私钥〉").replace(k[2:], "〈私钥〉")[:400]


def test(acct, make_client=None):
    """用保存的账户登录一次并读余额。不下单、不转账。返回 dict(ok, address, balance, error)。"""
    try:
        if make_client is None:
            from py_clob_client.client import ClobClient
            make_client = lambda: ClobClient(HOST, chain_id=CHAIN, key=acct["key"], signature_type=acct["sig"], funder=acct["funder"] or None)
        from py_clob_client.clob_types import AssetType, BalanceAllowanceParams
    except ImportError:
        return dict(ok=False, error="缺少官方组件。请在程序目录运行：pip install -r requirements-live.txt，然后重启程序")
    step = "读取钱包地址"
    try:
        c = make_client()
        address = c.get_address()
        step = "登录 Polymarket"
        c.set_api_creds(c.create_or_derive_api_creds())
        step = "读取余额"
        r = c.get_balance_allowance(BalanceAllowanceParams(asset_type=AssetType.COLLATERAL, signature_type=acct["sig"]))
        return dict(ok=True, address=address, account=acct["funder"] or address, balance=round(float(r.get("balance", 0)) / 1e6, 2))
    except Exception as ex:
        return dict(ok=False, step=step, error="在「" + step + "」这一步失败：" + _scrub(f"{type(ex).__name__}: {ex}", acct))
