"""Thin async client for the OpenRouter (OpenAI-compatible) chat API."""

import json
import logging
from collections.abc import AsyncGenerator

import httpx

from .config import settings

logger = logging.getLogger(__name__)
# Verbose prompt/response dumps share the chat's LOG_PROMPTS-gated logger so all
# LLM traffic (chat + background) lands in one stream.
prompt_logger = logging.getLogger("app.prompt")


def _log_prompt(tag: str, messages: list[dict]) -> None:
    """Dump an outgoing prompt (messages + history) when LOG_PROMPTS is on.

    Only fires for *tagged* calls — the chat path is logged separately by
    prompt_builder, so it stays untagged here to avoid double-logging."""
    if not (tag and settings.log_prompts):
        return
    lines = [f"╔═══ LLM PROMPT [{tag}] ({len(messages)} messages) ═══"]
    for m in messages:
        content = m.get("content") or ""
        if isinstance(content, list):  # multimodal: text parts + image markers
            content = "\n".join(
                p.get("text", "") if p.get("type") == "text" else "[image]"
                for p in content
            )
        lines.append(f"╟─ [{m.get('role', '?')}] " + "─" * 40)
        lines.append(str(content))
    lines.append("╚═══ END PROMPT ═══")
    prompt_logger.info("\n".join(lines))


def _log_response(tag: str, text: str) -> None:
    """Dump the model's raw response for a tagged call when LOG_PROMPTS is on."""
    if not (tag and settings.log_prompts):
        return
    prompt_logger.info("╭─ LLM RESPONSE [%s] ─╮\n%s\n╰─ END RESPONSE ─╯", tag, text)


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
    messages: list[dict], *, tag: str = "", **kwargs
) -> AsyncGenerator[str, None]:
    """Yield text deltas from a streamed chat completion."""
    url = f"{settings.openrouter_base_url}/chat/completions"
    payload = _payload(messages, stream=True, **kwargs)
    _log_prompt(tag, messages)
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


async def complete(messages: list[dict], *, tag: str = "", **kwargs) -> str:
    """Return the full assistant message content (non-streamed)."""
    url = f"{settings.openrouter_base_url}/chat/completions"
    payload = _payload(messages, stream=False, **kwargs)
    _log_prompt(tag, messages)
    logger.debug(
        "LLM request: model=%s messages=%d", settings.openrouter_model, len(messages)
    )

    async with httpx.AsyncClient(timeout=httpx.Timeout(120.0)) as client:
        resp = await client.post(url, headers=_headers(), json=payload)
        if resp.status_code >= 400:
            logger.error("OpenRouter error %s: %s", resp.status_code, resp.text[:500])
        resp.raise_for_status()
        data = resp.json()
        content = data["choices"][0]["message"]["content"] or ""
        _log_response(tag, content)
        return content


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


async def complete_turn(messages: list[dict], *, tag: str = "", **kwargs) -> dict:
    """One non-streaming turn that may request tool calls.

    Returns {"content": str, "tool_calls": list|None, "finish_reason": str|None}.
    `tool_calls` are in OpenAI format and can be appended straight back.
    """
    url = f"{settings.openrouter_base_url}/chat/completions"
    payload = _payload(messages, stream=False, **kwargs)
    _log_prompt(tag, messages)

    async with httpx.AsyncClient(timeout=httpx.Timeout(120.0)) as client:
        resp = await client.post(url, headers=_headers(), json=payload)
        if resp.status_code >= 400:
            logger.error("OpenRouter error %s: %s", resp.status_code, resp.text[:500])
        resp.raise_for_status()
        choice = resp.json()["choices"][0]
        msg = choice.get("message") or {}
        tool_calls = msg.get("tool_calls") or None
        content = msg.get("content") or ""
        if tag:
            names = ", ".join(
                tc.get("function", {}).get("name", "?") for tc in (tool_calls or [])
            )
            _log_response(tag, content + (f"\n[tool_calls: {names}]" if names else ""))
        return {
            "content": content,
            "tool_calls": tool_calls,
            "finish_reason": choice.get("finish_reason"),
        }


async def stream_turn(
    messages: list[dict], *, tag: str = "", **kwargs
) -> AsyncGenerator[dict, None]:
    """Stream one turn, surfacing content deltas and (if any) assembled tool calls.

    Yields {"type": "content", "text": ...} for each delta, then exactly one
    terminal {"type": "complete", "content", "tool_calls", "finish_reason"}.
    """
    url = f"{settings.openrouter_base_url}/chat/completions"
    payload = _payload(messages, stream=True, **kwargs)
    _log_prompt(tag, messages)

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


async def generate_image(prompt: str, seed: int | None = None) -> bytes:
    """Generate an image via chat completions (image model) and return raw bytes.

    grok-imagine and similar image models on OpenRouter are accessed through the
    standard chat completions endpoint, not /images/generations. The response
    content is either a URL (downloaded) or base64-encoded image data.
    """
    import base64

    url = f"{settings.openrouter_base_url}/chat/completions"
    payload: dict = {
        "model": settings.image_model,
        "messages": [{"role": "user", "content": prompt}],
        "modalities": ["image"],
    }
    if seed is not None:
        payload["seed"] = seed
    logger.debug("Image generation: model=%s seed=%s", settings.image_model, seed)
    async with httpx.AsyncClient(timeout=httpx.Timeout(120.0)) as client:
        resp = await client.post(url, headers=_headers(), json=payload)
        if resp.status_code >= 400:
            logger.error("OpenRouter image error %s: %s", resp.status_code, resp.text[:500])
        resp.raise_for_status()
        data = resp.json()
        message = data["choices"][0]["message"]

        # grok-imagine returns images in message["images"], not message["content"].
        images = message.get("images") or []
        if not images:
            raise ValueError(f"No images in response: {message!r}")

        img_url: str = images[0]["image_url"]["url"]
        # The URL is a base64 data URI: "data:image/png;base64,<data>"
        if "base64," in img_url:
            return base64.b64decode(img_url.split("base64,", 1)[1])
        # Fallback: plain URL
        img_resp = await client.get(img_url)
        img_resp.raise_for_status()
        return img_resp.content


async def embed(texts: list[str]) -> list[list[float]]:
    """Return one embedding vector per input text (OpenAI-compatible API).

    Uses the embedding-specific base URL / key, which default to the OpenRouter
    ones. Raises on failure so callers can fall back gracefully."""
    if not texts:
        return []
    url = f"{settings.embedding_base}/embeddings"
    headers = {
        "Authorization": f"Bearer {settings.embedding_key}",
        "Content-Type": "application/json",
    }
    payload = {"model": settings.embedding_model, "input": texts}
    async with httpx.AsyncClient(timeout=httpx.Timeout(60.0)) as client:
        resp = await client.post(url, headers=headers, json=payload)
        if resp.status_code >= 400:
            logger.error("Embedding error %s: %s", resp.status_code, resp.text[:500])
        resp.raise_for_status()
        data = resp.json()
        items = sorted(data.get("data") or [], key=lambda d: d.get("index", 0))
        return [item["embedding"] for item in items]


async def complete_json(messages: list[dict], *, tag: str = "", **kwargs) -> dict:
    """Run a completion and parse the result as a JSON object."""
    kwargs.setdefault("response_format", {"type": "json_object"})
    try:
        text = await complete(messages, tag=tag, **kwargs)
    except httpx.HTTPStatusError:
        # Some models reject response_format; retry without it.
        kwargs.pop("response_format", None)
        text = await complete(messages, tag=tag, **kwargs)
    return _extract_json(text)
