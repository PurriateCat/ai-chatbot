"""Thin async client for the OpenRouter (OpenAI-compatible) chat API."""

import json
import logging
from collections.abc import AsyncGenerator

import httpx

from .config import settings

logger = logging.getLogger(__name__)


def _headers() -> dict[str, str]:
    return {
        "Authorization": f"Bearer {settings.openrouter_api_key}",
        "Content-Type": "application/json",
        "HTTP-Referer": settings.openrouter_app_url,
        "X-Title": settings.openrouter_app_title,
    }


def _payload(messages: list[dict], stream: bool, **kwargs) -> dict:
    body = {
        "model": settings.openrouter_model,
        "messages": messages,
        "stream": stream,
    }
    tools = kwargs.pop("tools", None)
    tool_choice = kwargs.pop("tool_choice", None)
    if tools:
        body["tools"] = tools
        if tool_choice:
            body["tool_choice"] = tool_choice
    body.update(kwargs)
    return body


async def stream_chat(
    messages: list[dict], **kwargs
) -> AsyncGenerator[str, None]:
    """Yield text deltas from a streamed chat completion."""
    url = f"{settings.openrouter_base_url}/chat/completions"
    payload = _payload(messages, stream=True, **kwargs)
    logger.debug(
        "LLM stream request: model=%s messages=%d", settings.openrouter_model, len(messages)
    )

    chunks = 0
    async with httpx.AsyncClient(timeout=httpx.Timeout(120.0)) as client:
        async with client.stream(
            "POST", url, headers=_headers(), json=payload
        ) as resp:
            if resp.status_code >= 400:
                body = await resp.aread()
                logger.error("OpenRouter error %s: %s", resp.status_code, body[:500])
                raise httpx.HTTPStatusError(
                    f"OpenRouter returned {resp.status_code}",
                    request=resp.request,
                    response=resp,
                )
            async for line in resp.aiter_lines():
                if not line or not line.startswith("data:"):
                    continue
                data = line[len("data:"):].strip()
                if data == "[DONE]":
                    break
                try:
                    chunk = json.loads(data)
                except json.JSONDecodeError:
                    continue
                choices = chunk.get("choices") or []
                if not choices:
                    continue
                delta = choices[0].get("delta") or {}
                content = delta.get("content")
                if content:
                    chunks += 1
                    yield content
    logger.debug("LLM stream finished: %d chunks", chunks)


async def complete(messages: list[dict], **kwargs) -> str:
    """Return the full assistant message content (non-streamed)."""
    url = f"{settings.openrouter_base_url}/chat/completions"
    payload = _payload(messages, stream=False, **kwargs)
    logger.debug(
        "LLM request: model=%s messages=%d", settings.openrouter_model, len(messages)
    )

    async with httpx.AsyncClient(timeout=httpx.Timeout(120.0)) as client:
        resp = await client.post(url, headers=_headers(), json=payload)
        if resp.status_code >= 400:
            logger.error("OpenRouter error %s: %s", resp.status_code, resp.text[:500])
        resp.raise_for_status()
        data = resp.json()
        return data["choices"][0]["message"]["content"] or ""


def _extract_json(text: str) -> dict:
    """Best-effort extraction of a JSON object from a model response."""
    text = text.strip()
    if text.startswith("```"):
        # Strip ```json ... ``` fences.
        text = text.split("```", 2)
        text = text[1] if len(text) > 1 else ""
        if text.startswith("json"):
            text = text[4:]
        text = text.strip().rstrip("`").strip()
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        start = text.find("{")
        end = text.rfind("}")
        if start != -1 and end != -1 and end > start:
            try:
                return json.loads(text[start : end + 1])
            except json.JSONDecodeError:
                pass
    return {}


async def text_to_speech(text: str, voice: str | None = None) -> bytes:
    """Synthesize speech for a voice note. Returns raw audio bytes."""
    url = f"{settings.openrouter_base_url}/audio/speech"
    payload = {
        "model": settings.openrouter_tts_model,
        "input": text,
        "voice": voice or settings.tts_voice,
        "response_format": settings.tts_format,
    }
    async with httpx.AsyncClient(timeout=httpx.Timeout(120.0)) as client:
        resp = await client.post(url, headers=_headers(), json=payload)
        if resp.status_code >= 400:
            logger.error("OpenRouter TTS error %s: %s", resp.status_code, resp.text[:500])
        resp.raise_for_status()
        return resp.content


async def complete_turn(messages: list[dict], **kwargs) -> dict:
    """One non-streaming turn that may request tool calls.

    Returns {"content": str, "tool_calls": list|None, "finish_reason": str|None}.
    `tool_calls` are in OpenAI format and can be appended straight back.
    """
    url = f"{settings.openrouter_base_url}/chat/completions"
    payload = _payload(messages, stream=False, **kwargs)

    async with httpx.AsyncClient(timeout=httpx.Timeout(120.0)) as client:
        resp = await client.post(url, headers=_headers(), json=payload)
        if resp.status_code >= 400:
            logger.error("OpenRouter error %s: %s", resp.status_code, resp.text[:500])
        resp.raise_for_status()
        choice = resp.json()["choices"][0]
        msg = choice.get("message") or {}
        return {
            "content": msg.get("content") or "",
            "tool_calls": msg.get("tool_calls") or None,
            "finish_reason": choice.get("finish_reason"),
        }


async def stream_turn(messages: list[dict], **kwargs) -> AsyncGenerator[dict, None]:
    """Stream one turn, surfacing content deltas and (if any) assembled tool calls.

    Yields {"type": "content", "text": ...} for each delta, then exactly one
    terminal {"type": "complete", "content", "tool_calls", "finish_reason"}.
    """
    url = f"{settings.openrouter_base_url}/chat/completions"
    payload = _payload(messages, stream=True, **kwargs)

    content_parts: list[str] = []
    tool_acc: dict[int, dict] = {}
    finish_reason: str | None = None

    async with httpx.AsyncClient(timeout=httpx.Timeout(120.0)) as client:
        async with client.stream(
            "POST", url, headers=_headers(), json=payload
        ) as resp:
            if resp.status_code >= 400:
                body = await resp.aread()
                logger.error("OpenRouter error %s: %s", resp.status_code, body[:500])
                raise httpx.HTTPStatusError(
                    f"OpenRouter returned {resp.status_code}",
                    request=resp.request,
                    response=resp,
                )
            async for line in resp.aiter_lines():
                if not line or not line.startswith("data:"):
                    continue
                data = line[len("data:"):].strip()
                if data == "[DONE]":
                    break
                try:
                    chunk = json.loads(data)
                except json.JSONDecodeError:
                    continue
                choices = chunk.get("choices") or []
                if not choices:
                    continue
                choice = choices[0]
                delta = choice.get("delta") or {}
                if delta.get("content"):
                    content_parts.append(delta["content"])
                    yield {"type": "content", "text": delta["content"]}
                for tc in delta.get("tool_calls") or []:
                    idx = tc.get("index", 0)
                    slot = tool_acc.setdefault(
                        idx,
                        {"id": "", "type": "function", "function": {"name": "", "arguments": ""}},
                    )
                    if tc.get("id"):
                        slot["id"] = tc["id"]
                    fn = tc.get("function") or {}
                    if fn.get("name"):
                        slot["function"]["name"] += fn["name"]
                    if fn.get("arguments"):
                        slot["function"]["arguments"] += fn["arguments"]
                if choice.get("finish_reason"):
                    finish_reason = choice["finish_reason"]

    tool_calls = [tool_acc[i] for i in sorted(tool_acc)] or None
    yield {
        "type": "complete",
        "content": "".join(content_parts),
        "tool_calls": tool_calls,
        "finish_reason": finish_reason,
    }


async def complete_json(messages: list[dict], **kwargs) -> dict:
    """Run a completion and parse the result as a JSON object."""
    kwargs.setdefault("response_format", {"type": "json_object"})
    try:
        text = await complete(messages, **kwargs)
    except httpx.HTTPStatusError:
        # Some models reject response_format; retry without it.
        kwargs.pop("response_format", None)
        text = await complete(messages, **kwargs)
    return _extract_json(text)
