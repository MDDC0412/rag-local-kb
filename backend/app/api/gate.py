"""进站人机验证接口 + 全局 gate 依赖。

- `GET  /api/gate/status`：gate 是否启用、当前浏览器是否已通过、站点 key。
- `POST /api/gate/verify`：兑换前端 widget 的 token，成功则下发签名 cookie。
- `require_gate`：挂到除 health / gate 之外的**所有**路由上，统一挡在业务逻辑之前。
"""

from __future__ import annotations

import logging

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from app.config import get_settings
from app.core.errors import GATE_MISCONFIGURED, GATE_REQUIRED, AppError
from app.services import turnstile
from app.services.turnstile import COOKIE_NAME

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/gate", tags=["gate"])


class GateStatusOut(BaseModel):
    """给前端决定要不要显示验证页。"""

    enabled: bool
    verified: bool
    sitekey: str
    ttl: int
    error: str = Field(default="", description="配置错误时的人话说明；非空时前端直接展示")


class GateVerifyIn(BaseModel):
    """前端 widget 拿到的 token。"""

    token: str = Field(min_length=1, max_length=turnstile.MAX_TOKEN_LENGTH)


class GateVerifyOut(BaseModel):
    """验证通过后下发的会话信息。"""

    ok: bool
    expires_in: int


def client_ip(request: Request) -> str:
    """取真实客户端 IP（nginx 会覆盖写 X-Real-IP），只用于风控与内网判断。

    为什么不优先用 X-Forwarded-For：那是客户端可以自己带的头，nginx 只是往后追加。
    X-Real-IP 由我们的 nginx 用 ``$remote_addr`` **覆盖**写入，才是"连到 nginx 的那一跳"。
    """
    real = request.headers.get("x-real-ip", "").strip()
    if real:
        return real
    return request.client.host if request.client else ""


def lan_bypass(request: Request) -> bool:
    """内网直通：来源 IP 命中 ``TURNSTILE_TRUST_CIDRS`` 时跳过验证。

    这是给"局域网 IP 直接访问"准备的：Turnstile 的 hostname 只接受域名，
    用 192.168.x.x:端口 访问时 widget 根本加载不出来。网段默认是空的（fail closed），
    需要时显式配置；公网来源的 IP 不在网段里，仍然要验证。
    """
    settings = get_settings()
    networks = settings.turnstile_trust_networks
    if not networks:
        return False
    return turnstile.ip_in_networks(client_ip(request), networks)


def _is_https(request: Request) -> bool:
    """判断浏览器这一侧是不是 HTTPS，用于决定 cookie 的 Secure 属性。

    前面可能还有一层反向代理，所以先看 X-Forwarded-Proto，再看本连接 scheme。
    """
    proto = request.headers.get("x-forwarded-proto", "").split(",")[0].strip().lower()
    return proto == "https" or request.url.scheme == "https"


async def require_gate(request: Request) -> None:
    """业务路由的前置依赖：没通过人机验证就 403。

    未配置密钥时直接放行（本机开发默认），但会在启动日志里 WARNING 提醒。
    配置了密钥却没配域名属于配置错误：返回 503 并说清改哪个变量，而不是悄悄放行。
    """
    settings = get_settings()
    if not turnstile.gate_enabled():
        return
    if not settings.turnstile_host_list:
        raise AppError(
            GATE_MISCONFIGURED,
            "人机验证配置不完整：TURNSTILE_HOSTNAMES 为空，请在前端域名白名单里填上访问域名",
            status_code=503,
        )
    if turnstile.session_valid(request.cookies.get(COOKIE_NAME), settings.turnstile_secret.strip()):
        return
    if lan_bypass(request):
        return
    raise AppError(
        GATE_REQUIRED,
        "请先完成人机验证：刷新页面完成验证后即可继续使用",
        status_code=403,
    )


@router.get("/status", response_model=GateStatusOut)
async def gate_status(request: Request) -> JSONResponse:
    """告知前端 gate 状态；gate 关闭时 verified=true，前端直接放行。"""
    settings = get_settings()
    enabled = turnstile.gate_enabled()
    error = ""
    verified = True

    if enabled:
        if not settings.turnstile_host_list:
            error = (
                "服务端没有配置前端域名白名单（TURNSTILE_HOSTNAMES），"
                "人机验证无法完成；请联系管理员"
            )
            verified = False
        else:
            verified = lan_bypass(request) or turnstile.session_valid(
                request.cookies.get(COOKIE_NAME), settings.turnstile_secret.strip()
            )

    payload = GateStatusOut(
        enabled=enabled,
        verified=verified,
        sitekey=turnstile.sitekey(),
        ttl=turnstile.gate_ttl(),
        error=error,
    )
    return JSONResponse(payload.model_dump(), headers={"Cache-Control": "no-store"})


@router.post("/verify", response_model=GateVerifyOut)
async def gate_verify(payload: GateVerifyIn, request: Request) -> JSONResponse:
    """兑换 widget token；成功后下发 HttpOnly 会话 cookie（默认 12 小时）。"""
    settings = get_settings()
    if not turnstile.gate_enabled():
        # 没启用就不该走到这里；按成功返回，避免前端卡在验证页
        return JSONResponse({"ok": True, "expires_in": 0})

    await turnstile.verify_token(payload.token, remote_ip=client_ip(request))

    ttl = turnstile.gate_ttl()
    value, _ = turnstile.make_session(settings.turnstile_secret.strip(), ttl)
    response = JSONResponse({"ok": True, "expires_in": ttl})
    response.set_cookie(
        COOKIE_NAME,
        value,
        max_age=ttl,
        path="/",
        httponly=True,
        samesite="lax",
        secure=_is_https(request),
    )
    logger.info("人机验证通过，已下发会话 cookie（%s 秒）", ttl)
    return response
