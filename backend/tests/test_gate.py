"""进站人机验证的测试：cookie 签名、siteverify 结果判定、gate 依赖与接口。

这里不触网：`_siteverify` 被替换成假数据。真实 Cloudflare 校验需要真 token 与真密钥，
属于部署后的验证步骤（见 README）。
"""

from __future__ import annotations

from typing import Any

import pytest
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

from app.api import gate as gate_api
from app.config import get_settings
from app.core.errors import GATE_FAILED, GATE_MISCONFIGURED, GATE_REQUIRED, AppError
from app.services import turnstile
from app.services.turnstile import (
    COOKIE_NAME,
    check_payload,
    make_session,
    session_valid,
    verify_token,
)


@pytest.fixture
def settings_on(monkeypatch: pytest.MonkeyPatch) -> None:
    """打开 gate：密钥 + 允许域名。"""
    settings = get_settings()
    monkeypatch.setattr(settings, "turnstile_secret", "test-secret")
    monkeypatch.setattr(settings, "turnstile_hostnames", "rag.example.com,localhost")
    monkeypatch.setattr(settings, "turnstile_gate_ttl", 43200)
    monkeypatch.setattr(settings, "turnstile_trust_cidrs", "")


def _success_payload(**overrides: Any) -> dict[str, Any]:
    payload = {"success": True, "hostname": "rag.example.com", "action": "gate"}
    payload.update(overrides)
    return payload


# --------------------------------------------------------------------------- #
# 会话 cookie
# --------------------------------------------------------------------------- #
def test_session_roundtrip() -> None:
    """自己签的 cookie 必须认得出来。"""
    value, expires = make_session("secret-a", 3600)
    assert session_valid(value, "secret-a")
    assert expires > 0


def test_session_expired_is_rejected() -> None:
    """过期即失效。"""
    value, expires = make_session("secret-a", 60)
    assert session_valid(value, "secret-a", now=expires + 1) is False


def test_session_tampered_is_rejected() -> None:
    """改一位签名就不认（防止有人手搓 cookie）。"""
    value, _ = make_session("secret-a", 3600)
    expires, signature = value.split(".", 1)
    assert session_valid(f"{expires}.{signature[:-1]}0", "secret-a") is False
    assert session_valid(f"{expires}1.{signature}", "secret-a") is False


def test_session_signed_with_other_secret_is_rejected() -> None:
    """换密钥后旧 cookie 一律作废。"""
    value, _ = make_session("secret-a", 3600)
    assert session_valid(value, "secret-b") is False


def test_session_garbage_is_rejected() -> None:
    """脏数据不能抛异常。"""
    assert session_valid("", "secret-a") is False
    assert session_valid("abc", "secret-a") is False
    assert session_valid(None, "secret-a") is False


# --------------------------------------------------------------------------- #
# siteverify 结果判定
# --------------------------------------------------------------------------- #
def test_payload_success_passes(settings_on: None) -> None:
    assert check_payload(_success_payload()) == ""


def test_payload_hostname_mismatch_is_rejected(settings_on: None) -> None:
    reason = check_payload(_success_payload(hostname="evil.example.com"))
    assert "域名" in reason


def test_payload_action_mismatch_is_rejected(settings_on: None) -> None:
    reason = check_payload(_success_payload(action="login"))
    assert "动作" in reason


def test_payload_missing_action_is_rejected(settings_on: None) -> None:
    """测试 key 不返回 action，也要拒绝 —— 本项目只放行 action=gate。"""
    reason = check_payload(_success_payload(action=""))
    assert reason


def test_payload_invalid_secret_points_at_env(settings_on: None) -> None:
    reason = check_payload({"success": False, "error-codes": ["invalid-input-secret"]})
    assert "TURNSTILE_SECRET" in reason


def test_payload_duplicate_token_asks_to_refresh(settings_on: None) -> None:
    reason = check_payload({"success": False, "error-codes": ["timeout-or-duplicate"]})
    assert "刷新" in reason


def test_payload_without_expected_hosts_is_config_error(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = get_settings()
    monkeypatch.setattr(settings, "turnstile_secret", "test-secret")
    monkeypatch.setattr(settings, "turnstile_hostnames", "")
    reason = check_payload(_success_payload())
    assert "TURNSTILE_HOSTNAMES" in reason


# --------------------------------------------------------------------------- #
# verify_token
# --------------------------------------------------------------------------- #
@pytest.mark.asyncio
async def test_verify_token_success(settings_on: None, monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake(secret: str, token: str, remote_ip: str) -> dict[str, Any]:
        assert secret == "test-secret"
        return _success_payload()

    monkeypatch.setattr(turnstile, "_siteverify", fake)
    await verify_token("token-ok", remote_ip="127.0.0.1")


@pytest.mark.asyncio
async def test_verify_token_rejects_bad_payload(
    settings_on: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def fake(secret: str, token: str, remote_ip: str) -> dict[str, Any]:
        return {"success": False, "error-codes": ["invalid-input-response"]}

    monkeypatch.setattr(turnstile, "_siteverify", fake)
    with pytest.raises(AppError) as caught:
        await verify_token("token-bad")
    assert caught.value.code == GATE_FAILED
    assert caught.value.status_code == 403


@pytest.mark.asyncio
async def test_verify_token_network_failure_is_retryable(
    settings_on: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def boom(secret: str, token: str, remote_ip: str) -> dict[str, Any]:
        raise ConnectionError("network down")

    monkeypatch.setattr(turnstile, "_siteverify", boom)
    with pytest.raises(AppError) as caught:
        await verify_token("token-ok")
    assert caught.value.status_code == 503
    assert "稍后重试" in caught.value.message


@pytest.mark.asyncio
async def test_verify_token_requires_secret(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = get_settings()
    monkeypatch.setattr(settings, "turnstile_secret", "")
    with pytest.raises(AppError) as caught:
        await verify_token("token-ok")
    assert caught.value.code == GATE_MISCONFIGURED


@pytest.mark.asyncio
async def test_verify_token_rejects_oversized_token(settings_on: None) -> None:
    with pytest.raises(AppError) as caught:
        await verify_token("x" * (turnstile.MAX_TOKEN_LENGTH + 1))
    assert caught.value.code == GATE_FAILED


# --------------------------------------------------------------------------- #
# siteverify 响应解析
# --------------------------------------------------------------------------- #
class _FakeResponse:
    """伪装 httpx.Response 的最小集合。"""

    def __init__(self, status_code: int, body: bytes) -> None:
        self.status_code = status_code
        self.content = body

    def json(self) -> Any:
        import json

        return json.loads(self.content)


class _FakeClient:
    """伪装 httpx.AsyncClient（只用于 _siteverify）。"""

    def __init__(self, response: _FakeResponse) -> None:
        self.response = response

    async def __aenter__(self) -> _FakeClient:
        return self

    async def __aexit__(self, *_: Any) -> bool:
        return False

    async def post(self, url: str, data: dict[str, str]) -> _FakeResponse:
        return self.response


@pytest.mark.asyncio
async def test_siteverify_reads_json_even_on_http_400(
    settings_on: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """回归：密钥错时 Cloudflare 回 HTTP 400 + JSON，不能被当成"网络连不上"。"""
    response = _FakeResponse(400, b'{"success": false, "error-codes": ["invalid-input-secret"]}')
    monkeypatch.setattr(turnstile, "async_client", lambda timeout: _FakeClient(response))

    payload = await turnstile._siteverify("bad-secret", "token", "")

    assert payload["success"] is False
    # 解析出来的原因必须精确指向密钥，而不是"服务连不上"
    assert "TURNSTILE_SECRET" in check_payload(payload)


@pytest.mark.asyncio
async def test_siteverify_non_json_5xx_is_service_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """5xx + HTML 才是真的服务不可用。"""
    response = _FakeResponse(502, b"<html>bad gateway</html>")
    monkeypatch.setattr(turnstile, "async_client", lambda timeout: _FakeClient(response))

    with pytest.raises(ValueError):
        await turnstile._siteverify("secret", "token", "")


# --------------------------------------------------------------------------- #
# require_gate 依赖
# --------------------------------------------------------------------------- #
def _request_with_cookie(
    cookie: str | None = None,
    *,
    real_ip: str | None = None,
    forwarded_for: str | None = None,
) -> Request:
    headers: list[tuple[bytes, bytes]] = []
    if cookie is not None:
        headers.append((b"cookie", f"{COOKIE_NAME}={cookie}".encode()))
    if real_ip is not None:
        headers.append((b"x-real-ip", real_ip.encode()))
    if forwarded_for is not None:
        headers.append((b"x-forwarded-for", forwarded_for.encode()))
    scope = {
        "type": "http",
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": "/api/documents/1",
        "raw_path": b"/api/documents/1",
        "query_string": b"",
        "root_path": "",
        "headers": headers,
        "client": ("127.0.0.1", 12345),
        "server": ("testserver", 80),
    }
    return Request(scope)


@pytest.mark.asyncio
async def test_require_gate_disabled_without_secret(monkeypatch: pytest.MonkeyPatch) -> None:
    """没配密钥 = 本机开发模式，直接放行。"""
    monkeypatch.setattr(get_settings(), "turnstile_secret", "")
    await gate_api.require_gate(_request_with_cookie())


@pytest.mark.asyncio
async def test_require_gate_blocks_without_cookie(settings_on: None) -> None:
    with pytest.raises(AppError) as caught:
        await gate_api.require_gate(_request_with_cookie())
    assert caught.value.code == GATE_REQUIRED
    assert caught.value.status_code == 403


@pytest.mark.asyncio
async def test_require_gate_allows_valid_cookie(settings_on: None) -> None:
    value, _ = make_session("test-secret", 3600)
    await gate_api.require_gate(_request_with_cookie(value))


@pytest.mark.asyncio
async def test_require_gate_misconfigured_hosts(monkeypatch: pytest.MonkeyPatch) -> None:
    """配了密钥却没配域名：503 说清改哪个变量，而不是放行。"""
    settings = get_settings()
    monkeypatch.setattr(settings, "turnstile_secret", "test-secret")
    monkeypatch.setattr(settings, "turnstile_hostnames", "")
    with pytest.raises(AppError) as caught:
        await gate_api.require_gate(_request_with_cookie())
    assert caught.value.code == GATE_MISCONFIGURED
    assert "TURNSTILE_HOSTNAMES" in caught.value.message


# --------------------------------------------------------------------------- #
# 内网直通（用 192.168.x.x 访问时 Turnstile 出不了 token，只能按来源网段放行）
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize(
    ("ip", "cidrs", "expected"),
    [
        ("192.168.2.50", ["192.168.2.0/24"], True),
        ("192.168.2.10", ["192.168.2.0/24", "127.0.0.1/32"], True),
        ("127.0.0.1", ["192.168.2.0/24", "127.0.0.1/32"], True),
        ("::1", ["::1/128"], True),
        ("::ffff:192.168.2.50", ["192.168.2.0/24"], True),
        ("192.168.3.50", ["192.168.2.0/24"], False),
        ("8.8.8.8", ["192.168.2.0/24"], False),
        ("not-an-ip", ["192.168.2.0/24"], False),
        ("", ["192.168.2.0/24"], False),
        ("192.168.2.50", [], False),
    ],
)
def test_ip_in_networks(ip: str, cidrs: list[str], expected: bool) -> None:
    from ipaddress import ip_network

    networks = [ip_network(cidr) for cidr in cidrs]
    assert turnstile.ip_in_networks(ip, networks) is expected


def test_trust_cidrs_parsing_ignores_invalid(monkeypatch: pytest.MonkeyPatch) -> None:
    """写错的 CIDR 忽略，不能因为一行笔误把 gate 弄挂。"""
    settings = get_settings()
    monkeypatch.setattr(settings, "turnstile_trust_cidrs", "192.168.2.0/24, 127.0.0.1/32, 不是网段")
    assert [str(net) for net in settings.turnstile_trust_networks] == [
        "192.168.2.0/24",
        "127.0.0.1/32",
    ]


@pytest.mark.asyncio
async def test_require_gate_trusts_configured_cidr(
    settings_on: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(get_settings(), "turnstile_trust_cidrs", "192.168.2.0/24")
    await gate_api.require_gate(_request_with_cookie(real_ip="192.168.2.50"))


@pytest.mark.asyncio
async def test_require_gate_blocks_by_default(settings_on: None) -> None:
    """默认没有直通网段：内网 IP 也要验证。"""
    with pytest.raises(AppError) as caught:
        await gate_api.require_gate(_request_with_cookie(real_ip="192.168.2.50"))
    assert caught.value.code == GATE_REQUIRED


@pytest.mark.asyncio
async def test_require_gate_still_blocks_public_ip(
    settings_on: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(get_settings(), "turnstile_trust_cidrs", "192.168.2.0/24")
    with pytest.raises(AppError) as caught:
        await gate_api.require_gate(_request_with_cookie(real_ip="8.8.8.8"))
    assert caught.value.code == GATE_REQUIRED


def test_client_ip_prefers_x_real_ip() -> None:
    """X-Real-IP 是自家 nginx 覆盖写的；X-Forwarded-For 客户端可以伪造。"""
    request = _request_with_cookie(real_ip="192.168.1.7", forwarded_for="8.8.8.8")
    assert gate_api.client_ip(request) == "192.168.1.7"


def test_status_marks_lan_verified_when_trusted(
    settings_on: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """配置了直通网段时，前端拿到的就是 verified=true，不会渲染 widget。"""
    monkeypatch.setattr(get_settings(), "turnstile_trust_cidrs", "192.168.2.0/24")
    body = _client().get("/api/gate/status", headers={"X-Real-IP": "192.168.2.50"}).json()
    assert body["enabled"] is True
    assert body["verified"] is True


def test_status_requires_verification_for_public_ip(settings_on: None) -> None:
    body = _client().get("/api/gate/status", headers={"X-Real-IP": "8.8.8.8"}).json()
    assert body["enabled"] is True
    assert body["verified"] is False


# --------------------------------------------------------------------------- #
# HTTP 接口（不启 lifespan，只挂 gate 路由）
# --------------------------------------------------------------------------- #
def _client() -> TestClient:
    app = FastAPI()
    app.include_router(gate_api.router)

    @app.exception_handler(AppError)
    async def _handler(_: Request, exc: AppError) -> JSONResponse:
        return JSONResponse(
            status_code=exc.status_code,
            content={"error": {"code": exc.code, "message": exc.message}},
        )

    return TestClient(app)


def test_status_reports_enabled_and_unverified(settings_on: None) -> None:
    body = _client().get("/api/gate/status").json()
    assert body["enabled"] is True
    assert body["verified"] is False
    assert body["sitekey"]


def test_verify_sets_httponly_cookie_and_then_status_is_verified(
    settings_on: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def fake(secret: str, token: str, remote_ip: str) -> dict[str, Any]:
        return _success_payload()

    monkeypatch.setattr(turnstile, "_siteverify", fake)
    client = _client()

    response = client.post("/api/gate/verify", json={"token": "token-ok"})
    assert response.status_code == 200, response.text
    set_cookie = response.headers["set-cookie"]
    assert COOKIE_NAME in set_cookie
    assert "HttpOnly" in set_cookie
    assert "Max-Age=43200" in set_cookie

    assert client.get("/api/gate/status").json()["verified"] is True


def test_verify_rejects_bad_token(settings_on: None, monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake(secret: str, token: str, remote_ip: str) -> dict[str, Any]:
        return {"success": False, "error-codes": ["invalid-input-response"]}

    monkeypatch.setattr(turnstile, "_siteverify", fake)
    response = _client().post("/api/gate/verify", json={"token": "token-bad"})
    assert response.status_code == 403
    assert response.json()["error"]["code"] == GATE_FAILED
    assert "set-cookie" not in response.headers
