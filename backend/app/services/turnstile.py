"""人机验证（Cloudflare Turnstile）：服务端 siteverify + 进站会话 cookie。

为什么要"进站验证一次 + cookie"而不是每个接口都验
----------------------------------------------------
本项目的定位是单用户知识库，没有登录体系，但一旦部署到公网，所有接口（对话、上传、
改提示词、删文档）都是敞开的。按接口逐个加 widget 既啰嗦又容易漏；进站验一次、
后端签一个 12 小时的会话 cookie，语义上就是"这道门进来的人"，前端也只需要一个闸门。

安全边界（写清楚，别自欺欺人）
------------------------------
- 前端 widget 只是**拿 token**；真正放行的是后端。
- token 一次性：同一个 token 只能兑换一次；兑换成功后我们签**自己的** cookie。
- cookie 用 HMAC-SHA256 签名，密钥由 `TURNSTILE_SECRET` 派生，篡改或过期一律不认。
- 未配置 `TURNSTILE_SECRET` 时 gate **不启用**（本机开发默认），启动日志会 WARNING；
  一旦配置了密钥但没配域名，属于配置错误，按 503 拒绝而不是悄悄放行。
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import time
from collections.abc import Iterable
from ipaddress import IPv4Network, IPv6Network, ip_address
from typing import Any

from app.config import get_settings
from app.core.errors import GATE_FAILED, GATE_MISCONFIGURED, AppError
from app.core.net import async_client

logger = logging.getLogger(__name__)

SITEVERIFY_URL = "https://challenges.cloudflare.com/turnstile/v0/siteverify"
# 前端 widget 的 data-action；siteverify 返回的 action 必须完全一致
GATE_ACTION = "gate"
COOKIE_NAME = "rag_gate"
MAX_TOKEN_LENGTH = 2048
SITEVERIFY_TIMEOUT = 10.0

# 这些错误码说明 token 本身不可用/已用过，提示用户重新验证即可
_TOKEN_DEAD_CODES = (
    "invalid-input-response",
    "timeout-or-duplicate",
    "invalid-input-secret",
)


# --------------------------------------------------------------------------- #
# 配置
# --------------------------------------------------------------------------- #
def gate_enabled() -> bool:
    """是否启用了人机验证（有密钥才算启用）。"""
    return bool(get_settings().turnstile_secret.strip())


def sitekey() -> str:
    """公开的站点 key（给前端 widget 用）。"""
    return get_settings().turnstile_sitekey.strip()


def expected_hosts() -> list[str]:
    """允许的前端 hostname 列表。"""
    return get_settings().turnstile_host_list


def gate_ttl() -> int:
    """会话有效期（秒）。"""
    return max(60, int(get_settings().turnstile_gate_ttl))


def ip_in_networks(value: str, networks: Iterable[IPv4Network | IPv6Network]) -> bool:
    """判断客户端 IP 是否落在直通网段里。

    只用于「内网直通」开关：解析失败一律返回 False（按公网处理，宁严勿松）。
    IPv4-mapped IPv6（``::ffff:192.168.1.5``）先还原成 IPv4 再比较，
    否则会得出"不在网段里"的错误结论。
    """
    text = (value or "").strip()
    if not text:
        return False
    try:
        addr = ip_address(text)
    except ValueError:
        return False
    mapped = getattr(addr, "ipv4_mapped", None)
    if mapped is not None:
        addr = mapped
    return any(addr in network for network in networks)


# --------------------------------------------------------------------------- #
# 会话 cookie：自签，不依赖数据库
# --------------------------------------------------------------------------- #
def _sign_key(secret: str) -> bytes:
    """从 Turnstile 密钥派生 cookie 签名密钥。

    不复用 Turnstile 密钥原文：万一日志/配置泄漏用途，也拿不到可直接签 cookie 的钥匙；
    换密钥后所有旧 cookie 自动失效，符合"改配置即踢人"的直觉。
    """
    return hmac.new(secret.encode("utf-8"), b"rag-gate-cookie-v1", hashlib.sha256).digest()


def make_session(secret: str, ttl: int) -> tuple[str, int]:
    """生成会话 cookie 值，返回 (值, 过期时间戳)。"""
    expires = int(time.time()) + max(60, ttl)
    signature = hmac.new(_sign_key(secret), f"gate:{expires}".encode(), hashlib.sha256).hexdigest()
    return f"{expires}.{signature}", expires


def session_valid(value: str | None, secret: str, *, now: float | None = None) -> bool:
    """校验会话 cookie：格式、签名、过期时间。"""
    if not value or not secret:
        return False
    expires_text, _, signature = value.partition(".")
    if not expires_text.isdigit() or not signature:
        return False
    expires = int(expires_text)
    if expires < (now if now is not None else time.time()):
        return False
    expected = hmac.new(_sign_key(secret), f"gate:{expires}".encode(), hashlib.sha256).hexdigest()
    return hmac.compare_digest(signature, expected)


# --------------------------------------------------------------------------- #
# siteverify
# --------------------------------------------------------------------------- #
def check_payload(payload: dict[str, Any]) -> str:
    """校验 siteverify 的返回体，通过返回空串，否则返回人话原因。

    纯函数，方便单测。顺序按"最能指导用户"排：先看通没通过，再看动作，再看域名。
    """
    if not payload.get("success"):
        codes = [str(code) for code in (payload.get("error-codes") or [])]
        if any(code in codes for code in ("invalid-input-secret", "missing-input-secret")):
            return "服务端的人机验证密钥配置有误，请联系管理员检查 TURNSTILE_SECRET"
        if any(code in codes for code in _TOKEN_DEAD_CODES):
            return "验证已过期或已经用过，请刷新页面重新验证"
        detail = "、".join(codes) if codes else "未知原因"
        return f"Cloudflare 判定这次验证没有通过（{detail}），请重试"

    host = str(payload.get("hostname") or "").lower()
    allowed = expected_hosts()
    if not allowed:
        return "服务端没有配置允许的域名（TURNSTILE_HOSTNAMES），请联系管理员"
    if host not in allowed:
        return f"来源域名「{host or '空'}」不在允许列表里，请用已登记的域名访问"

    action = str(payload.get("action") or "")
    if action != GATE_ACTION:
        return f"验证动作不匹配（期望 {GATE_ACTION}，实际 {action or '空'}），请刷新页面重试"
    return ""


async def _siteverify(secret: str, token: str, remote_ip: str) -> dict[str, Any]:
    """调用 Cloudflare siteverify，返回 JSON。

    ⚠️ 不要在非 2xx 时直接 raise：密钥填错时 Cloudflare 返回的是 **HTTP 400** +
    `{"success": false, "error-codes": ["invalid-input-secret"]}`。按"网络失败"处理
    会把它误报成"验证服务连不上"，用户永远找不到真正原因（实测踩过）。
    因此只要求响应体是 JSON 对象；5xx 或非 JSON 才算服务不可用。
    """
    data = {"secret": secret, "response": token}
    if remote_ip:
        data["remoteip"] = remote_ip
    async with async_client(SITEVERIFY_TIMEOUT) as client:
        response = await client.post(SITEVERIFY_URL, data=data)

    try:
        payload = response.json()
    except ValueError as exc:
        raise ValueError(f"siteverify 返回非 JSON（HTTP {response.status_code}）") from exc
    if not isinstance(payload, dict):
        raise ValueError("siteverify 返回的不是 JSON 对象")
    if response.status_code >= 500:
        raise ValueError(f"siteverify 服务端错误（HTTP {response.status_code}）")
    return payload


async def verify_token(token: str, *, remote_ip: str = "") -> None:
    """兑换一次 Turnstile token；不通过直接抛 AppError（绝不静默放行）。

    失败语义：
    - 密钥/域名没配好 → 503（配置问题，重试无用）
    - token 空了、太长、被判定无效、域名/动作不对 → 403（让用户重新验证）
    - siteverify 连不上 → 503（网络问题，可稍后重试）
    """
    settings = get_settings()
    secret = settings.turnstile_secret.strip()
    if not secret:
        raise AppError(
            GATE_MISCONFIGURED,
            "服务端还没有配置人机验证密钥（TURNSTILE_SECRET），请联系管理员",
            status_code=503,
        )
    hosts = settings.turnstile_host_list
    if not hosts:
        raise AppError(
            GATE_MISCONFIGURED,
            "服务端没有配置允许的前端域名（TURNSTILE_HOSTNAMES），请联系管理员",
            status_code=503,
        )

    token = (token or "").strip()
    if not token or len(token) > MAX_TOKEN_LENGTH:
        raise AppError(GATE_FAILED, "没有收到有效的人机验证结果，请刷新页面重试", status_code=403)

    try:
        payload = await _siteverify(secret, token, remote_ip)
    except AppError:
        raise
    except Exception as exc:
        logger.warning("siteverify 调用失败：%s", exc)
        raise AppError(
            GATE_FAILED,
            "人机验证服务（challenges.cloudflare.com）暂时连不上，请稍后重试；"
            "若一直失败，请检查服务器的出网设置（APP_HTTP_PROXY）",
            status_code=503,
        ) from exc

    reason = check_payload(payload)
    if reason:
        logger.info(
            "人机验证未通过：hostname=%s action=%s codes=%s",
            payload.get("hostname"),
            payload.get("action"),
            payload.get("error-codes"),
        )
        raise AppError(GATE_FAILED, reason, status_code=403)
