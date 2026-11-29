"""LLM 工厂：用 langchain-openai 的 ChatOpenAI，base_url 指向任意兼容服务。"""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Any

from langchain_core.messages import HumanMessage, SystemMessage
from langchain_openai import ChatOpenAI

from app.core.errors import PROVIDER_INVALID, AppError
from app.core.net import async_client, sync_client
from app.providers.base import ProviderSpec

logger = logging.getLogger(__name__)

DEFAULT_SYSTEM = "你是严谨的中文助手，请严格按用户的要求完成任务，不要输出要求之外的内容。"

# 同样是 400，但属于「供应商上游临时拒绝」，不是我们参数写错
_GATEWAY_REJECT_HINTS = ("upstream_error", "could not be processed", "bad gateway")

# 网关「上游抖动」的典型特征：400 但带 upstream_error，或明确的限流/网关错误
_TRANSIENT_HINTS = (*_GATEWAY_REJECT_HINTS, "rate limit")


def build_chat_model(
    spec: ProviderSpec, *, temperature: float | None = None, streaming: bool = True
) -> ChatOpenAI:
    """构造对话模型。temperature 未给时取 params.temperature，默认 0.3。

    显式传入 httpx 客户端：openai SDK 默认 trust_env=True 会去读 Windows 注册表代理，
    而本机那个代理是坏的，必须绕开。
    """
    if spec.kind != "llm":
        raise AppError(PROVIDER_INVALID, f"{spec.name} 不是对话模型供应商")
    if not spec.model:
        raise AppError(PROVIDER_INVALID, f"{spec.name} 未配置模型名")

    params: dict[str, Any] = spec.params or {}
    temp = temperature if temperature is not None else float(params.get("temperature", 0.3))
    timeout = float(params.get("timeout", 120))

    kwargs: dict[str, Any] = {
        "model": spec.model,
        "base_url": spec.base,
        "api_key": spec.api_key,
        "temperature": temp,
        "streaming": streaming,
        "timeout": timeout,
        "max_retries": int(params.get("max_retries", 2)),
        "http_client": sync_client(timeout=timeout),
        "http_async_client": async_client(timeout=timeout),
    }
    if params.get("max_tokens"):
        kwargs["max_tokens"] = int(params["max_tokens"])
    return ChatOpenAI(**kwargs)


async def invoke_prompt(
    model: Any,
    prompt: str,
    *,
    system: str = DEFAULT_SYSTEM,
    attempts: int = 3,
) -> str:
    """把一段提示词包成 system + user 两条消息调用模型，返回纯文本。

    为什么不直接 ``model.ainvoke("一段话")``：那样只会发出一条 user 消息，
    而本项目用的网关（`deepseek-v4.1-flash`，2026-11-26 实测）对「只有 user」的请求
    直接回 400 `upstream_error`；补一条 system 就正常。凡是「整段提示词 → 一段文本」
    的调用都走这里，别各自拼。

    另外这个网关会成片地返回 400 `upstream_error`（同一请求体，坏窗口里连发必失败、
    过几分钟又全成功）。所以对「看起来像上游抖动」的错误做 1–2 次短重试；
    真正的参数错误（如 401 无效密钥）立刻抛出，不浪费用户时间。
    """
    messages = [SystemMessage(content=system), HumanMessage(content=prompt)]
    last: Exception | None = None
    for index in range(max(1, attempts)):
        try:
            response = await model.ainvoke(messages)
            content = response.content
            return content if isinstance(content, str) else str(content)
        except Exception as exc:
            last = exc
            if index >= attempts - 1 or not _looks_transient(exc):
                raise
            logger.warning("模型调用失败（第 %s 次），稍后重试：%s", index + 1, exc)
            await asyncio.sleep(0.5 * (index + 1))
    raise last  # pragma: no cover - 循环必然 return 或 raise


def _looks_transient(exc: Exception) -> bool:
    """判断异常是否属于「再试一次可能就好」的上游抖动。"""
    text = str(exc).lower()
    if any(hint in text for hint in _TRANSIENT_HINTS):
        return True
    status = getattr(exc, "status_code", None)
    return isinstance(status, int) and (status == 429 or status >= 500)


def _error_body(exc: BaseException) -> str:
    """从 OpenAI 风格异常里取服务端响应体摘要；取不到就退回 str(exc)。"""
    body = getattr(exc, "body", None)
    if isinstance(body, dict):
        message = body.get("message") or body.get("error") or body
        text = message if isinstance(message, str) else json.dumps(message, ensure_ascii=False)
    else:
        response = getattr(exc, "response", None)
        text = getattr(response, "text", "") or ""
    return str(text or exc).strip().replace("\n", " ")[:200]


def describe_model_error(exc: BaseException, spec: ProviderSpec | None = None) -> str:
    """把一次模型调用失败翻译成「哪一环出错 + 下一步怎么办」的一句话。

    为什么值得单独写：用户看到的不能是 ``Error code: 400 - The request could not
    be processed``（谁知道这是网络、密钥还是供应商的锅），也不能全是
    「服务暂时不可用」这种放之四海皆准的废话。这里按异常类型分成
    超时 / 连不上 / 鉴权 / 限流 / 供应商拒绝 / 供应商 5xx / 格式不对 几类，
    每类都写清是**谁**的问题、用户下一步该做什么。

    只用于提示与日志，不改变控制流；不读取也不输出任何密钥。
    """
    who = f"「{spec.name}」" if spec is not None else "对话模型"
    where = spec.base if spec is not None else ""

    try:
        import openai
    except Exception:  # pragma: no cover - 依赖缺失时退回通用判断
        openai = None  # type: ignore[assignment]

    if openai is not None:
        if isinstance(exc, openai.APITimeoutError):
            return f"{who}请求超时：网络慢或供应商响应超时，请检查网络/代理后重试"
        if isinstance(exc, openai.APIConnectionError):
            return f"{who}连不上（{where or '服务地址'}）：请检查网络、代理与 Base URL 是否可达"
        if isinstance(exc, (openai.AuthenticationError, openai.PermissionDeniedError)):
            return (
                f"{who}鉴权失败：API Key 无效、已过期或没有该模型权限，请到「模型供应商」重新填写"
            )
        if isinstance(exc, openai.RateLimitError):
            return f"{who}被限流（额度用尽或请求过快）：稍后重试，或换一个模型"
        if isinstance(exc, openai.APIStatusError):
            code = getattr(exc, "status_code", None)
            body = _error_body(exc)
            if code in (400, 422):
                if any(hint in body.lower() for hint in _GATEWAY_REJECT_HINTS):
                    return (
                        f"{who}的上游网关拒绝了这次请求（HTTP {code}，通常是供应商侧临时抖动）："
                        "同一个问题稍后再试一次；连续失败请换一个对话模型"
                    )
                return f"{who}不接受这次请求（HTTP {code}）：{body}。请检查模型名与请求参数"
            if isinstance(code, int) and code >= 500:
                return f"{who}服务端错误（HTTP {code}）：供应商那边的问题，稍后重试"
            return f"{who}返回 HTTP {code}：{body}"

    if isinstance(exc, (TimeoutError, asyncio.TimeoutError)):
        return f"{who}请求超时：网络慢或供应商响应超时，请检查网络/代理后重试"
    if isinstance(exc, (ConnectionError, OSError)):
        return f"{who}连接失败：{where or '服务地址'}不可达，请检查网络、代理与 Base URL"
    if isinstance(exc, ValueError):
        return f"{who}返回的内容不符合约定格式：{str(exc)[:120] or '空内容'}"
    return f"{who}调用失败（{type(exc).__name__}）：{str(exc)[:160] or '无详细报错'}"
