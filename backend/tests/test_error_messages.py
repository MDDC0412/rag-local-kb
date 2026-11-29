"""统一错误文案的测试。

用户在意的不是「错误码对不对」，而是**看到那句话知不知道下一步怎么办**。
所以这里断言的是：文案存在、是人话、带动作建议，而不是断言具体措辞
（措辞会调整，这里锁的是「必须能指导用户」这个性质）。
"""

from __future__ import annotations

import httpx
import openai
import pytest

from app.core import errors
from app.providers.base import ProviderSpec
from app.providers.llm import describe_model_error

_SPEC = ProviderSpec(
    kind="llm",
    name="测试网关",
    base_url="http://example.invalid/v1",
    api_key="sk-should-never-appear",
    model="test-model",
    protocol="openai",
)


def _status_error(cls, code: int, body: dict) -> Exception:
    """造一个带 HTTP 响应的 OpenAI SDK 异常。"""
    request = httpx.Request("POST", "http://example.invalid/v1/chat/completions")
    response = httpx.Response(code, request=request, json=body)
    return cls(str(body), response=response, body=body)


@pytest.mark.parametrize(
    "code",
    [
        errors.PROVIDER_UNAVAILABLE,
        errors.PROVIDER_AUTH_FAILED,
        errors.SCANNED_PDF,
        errors.NO_RELEVANT_CONTENT,
        errors.FILE_TOO_LARGE,
        errors.UNSUPPORTED_FILE_TYPE,
        errors.EMPTY_FILE,
    ],
)
def test_every_common_error_has_message(code: str) -> None:
    """用户最常撞到的这几类都必须有登记文案，不能只剩一个错误码。"""
    message = errors.message_for(code)

    assert message, f"{code} 没有统一文案，前端只能显示错误码"
    assert len(message) > 10, f"{code} 的文案太短，说不清问题"


@pytest.mark.parametrize(
    "code",
    [
        errors.PROVIDER_UNAVAILABLE,
        errors.PROVIDER_AUTH_FAILED,
        errors.SCANNED_PDF,
        errors.NO_RELEVANT_CONTENT,
        errors.FILE_TOO_LARGE,
        errors.UNSUPPORTED_FILE_TYPE,
        errors.EMPTY_FILE,
    ],
)
def test_messages_tell_user_what_to_do(code: str) -> None:
    """每句话都要给出下一步，不能只说「失败了」。"""
    message = errors.message_for(code)
    actionable = ("请", "建议", "可以", "只支持", "先", "换")

    assert any(word in message for word in actionable), f"{code} 的文案没说下一步怎么办：{message}"


def test_scanned_pdf_mentions_no_ocr() -> None:
    """扫描件这条要明确说「不做图片识别」，否则用户会一直重试。"""
    message = errors.message_for(errors.SCANNED_PDF)
    assert "扫描" in message
    assert "图片" in message


def test_no_relevant_content_is_gentle() -> None:
    """「没找到」不能说得像错误，给用户台阶。"""
    message = errors.message_for(errors.NO_RELEVANT_CONTENT)
    assert "没有找到" in message
    assert "资料" in message


def test_file_too_large_mentions_limit() -> None:
    """超限要说清上限是多少。"""
    message = errors.message_for(errors.FILE_TOO_LARGE)
    assert "50MB" in message


def test_unsupported_type_lists_formats() -> None:
    """格式不支持要列出支持的格式。"""
    message = errors.message_for(errors.UNSUPPORTED_FILE_TYPE)
    for ext in ("txt", "md", "pdf", "docx"):
        assert ext in message


def test_message_for_falls_back() -> None:
    """没登记的码返回调用方给的兜底文案，而不是空串。"""
    assert errors.message_for("SOME_UNKNOWN_CODE", "兜底说明") == "兜底说明"
    assert errors.message_for("SOME_UNKNOWN_CODE") == ""


def test_no_message_leaks_secrets_placeholder() -> None:
    """文案里不能出现任何像密钥的东西。"""
    for message in errors.MESSAGES.values():
        assert "sk-" not in message
        assert "Bearer" not in message


# --------------------------------------------------------------------------- #
# 模型调用失败：要说清是哪一环（网络 / 密钥 / 限流 / 供应商 / 格式）
# --------------------------------------------------------------------------- #
def test_auth_error_points_at_api_key() -> None:
    """401 要指出是密钥问题，并说清去哪改。"""
    exc = _status_error(openai.AuthenticationError, 401, {"message": "invalid api key"})
    message = describe_model_error(exc, _SPEC)

    assert "鉴权" in message or "401" in message
    assert "API Key" in message
    assert "模型供应商" in message


def test_gateway_400_is_reported_as_upstream_flake() -> None:
    """网关的 400「could not be processed」要说明是供应商侧抖动，而不是参数写错。"""
    exc = _status_error(
        openai.BadRequestError,
        400,
        {"message": "The request could not be processed. Please check the request parameters."},
    )
    message = describe_model_error(exc, _SPEC)

    assert "上游" in message
    assert "HTTP 400" in message
    assert "稍后" in message, "要让用户知道这是可以重试的"


def test_parameter_400_keeps_provider_detail() -> None:
    """真正的参数错误要把供应商的原话带出来，否则没法排查。"""
    exc = _status_error(openai.BadRequestError, 400, {"message": "model not found: test-model"})
    message = describe_model_error(exc, _SPEC)

    assert "model not found" in message
    assert "检查" in message


def test_server_error_is_retryable_sounding() -> None:
    """5xx 是供应商那边的问题，别让用户去改自己的配置。"""
    exc = _status_error(openai.InternalServerError, 503, {"message": "overloaded"})
    message = describe_model_error(exc, _SPEC)

    assert "服务端错误" in message
    assert "稍后" in message


def test_timeout_and_connection_are_distinguished() -> None:
    """超时和连不上是两种问题，提示不能混成一句「失败」。"""
    request = httpx.Request("POST", "http://example.invalid/v1/chat/completions")
    timeout = describe_model_error(openai.APITimeoutError(request=request), _SPEC)
    refused = describe_model_error(openai.APIConnectionError(request=request), _SPEC)

    assert "超时" in timeout
    assert "连不上" in refused or "连接失败" in refused
    assert "example.invalid" in refused, "要指出连的是哪个地址"


def test_bad_model_output_is_a_format_issue() -> None:
    """模型回的不是 JSON，要说「格式不对」，不能算成网络问题。"""
    message = describe_model_error(ValueError("优化结果里没有 JSON 对象"), _SPEC)

    assert "格式" in message


@pytest.mark.parametrize(
    "exc",
    [
        _status_error(openai.AuthenticationError, 401, {"message": "bad"}),
        _status_error(openai.BadRequestError, 400, {"message": "bad"}),
    ],
)
def test_model_error_never_leaks_key(exc: Exception) -> None:
    """错误提示一定会展示给用户，绝不能把密钥带出来。"""
    assert "sk-should-never-appear" not in describe_model_error(exc, _SPEC)
