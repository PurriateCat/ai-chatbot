"""Agent tools the character can call: web search and page fetch.

Exposed to the model as OpenAI-style function tools. Implemented with DuckDuckGo
(no API key needed) + BeautifulSoup, with an SSRF guard on fetched URLs.
"""

import asyncio
import ipaddress
import json
import logging
import re
import socket
from urllib.parse import parse_qs, urlparse

import httpx
from bs4 import BeautifulSoup

from ..config import settings

logger = logging.getLogger(__name__)

_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)

# Tool schemas advertised to the model.
TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "web_search",
            "description": (
                "Search the web for current, real-world information you don't "
                "already know: local events, places, opening hours, weather, "
                "news, prices, etc. Returns the top results with titles, short "
                "snippets and URLs."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "Search query, e.g. 'live music Berlin this weekend'",
                    }
                },
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "web_fetch",
            "description": (
                "Fetch and read the main text of a specific web page (e.g. an "
                "event or venue page found via web_search) to get details."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "url": {
                        "type": "string",
                        "description": "Full http(s) URL to fetch",
                    }
                },
                "required": ["url"],
            },
        },
    },
]

# A voice-note tool the model can call to send spoken audio. Its execution is
# handled specially in chat_service (it needs DB + conversation context), so it
# is NOT dispatched through execute_tool below — only its schema lives here.
VOICE_NOTE_TOOL = {
    "type": "function",
    "function": {
        "name": "send_voice_note",
        "description": (
            "Send the user a voice note (spoken audio) instead of typing. Use it "
            "occasionally, when speaking fits the moment better than text — being "
            "warm or playful, when you're walking/busy, humming a tune, telling a "
            "quick story. Keep it natural and fairly short, like a real voice "
            "message."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "text": {
                    "type": "string",
                    "description": (
                        "What you say in the voice note, in your own voice and "
                        "language. This is spoken aloud, so write it the way you'd "
                        "actually talk."
                    ),
                }
            },
            "required": ["text"],
        },
    },
}


# A picture tool the model can call to send a generated image. Like the voice
# tool, its execution needs DB + conversation context, so it is handled in
# chat_service and NOT dispatched through execute_tool — only its schema is here.
IMAGE_TOOL = {
    "type": "function",
    "function": {
        "name": "send_image",
        "description": (
            "Send the user a picture — a selfie, what you're looking at, "
            "something you made or are doing. Use it occasionally, when showing "
            "something visually fits the moment better than describing it. The "
            "image is generated from your description and sent as a photo "
            "message. Your own appearance is added automatically, so just "
            "describe the scene, pose or setting."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "description": {
                    "type": "string",
                    "description": (
                        "What the picture shows — scene, pose, setting, "
                        "expression. E.g. 'selfie smiling at a cozy cafe holding "
                        "a latte' or 'the sunset from my balcony'. Don't re-describe "
                        "your face/hair; that's added for you."
                    ),
                },
                "caption": {
                    "type": "string",
                    "description": (
                        "Optional short text to send along with the picture, in "
                        "your own voice and language (like a caption)."
                    ),
                },
            },
            "required": ["description"],
        },
    },
}


# Visit tools let the character shift the chat into an in-person "visit": the
# user comes over (or they meet up) and the conversation is played out as if
# they're physically together. Like the media tools, these need DB +
# conversation context, so they are handled inline in chat_service and NOT
# dispatched through execute_tool — only their schemas live here.
START_VISIT_TOOL = {
    "type": "function",
    "function": {
        "name": "start_visit",
        "description": (
            "Switch into an in-person visit: use this the moment the two of you "
            "are actually together — they've come over, you've met up, you open "
            "the door to them. From then on you're physically in the same place, "
            "not texting. Only call this when it genuinely happens in the "
            "conversation (they agree to come / arrive), never out of nowhere. "
            "After calling it, talk and act as if you're together in person."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "scene": {
                    "type": "string",
                    "description": (
                        "A short description of the setting you're now sharing, "
                        "e.g. 'they just arrived at my apartment, we're in the "
                        "kitchen' or 'we met at the café on the corner'."
                    ),
                }
            },
            "required": ["scene"],
        },
    },
}

END_VISIT_TOOL = {
    "type": "function",
    "function": {
        "name": "end_visit",
        "description": (
            "End the in-person visit and go back to texting apart. Call this when "
            "the visit naturally winds down — they head home, you say goodbye, the "
            "moment is clearly over. After this you're messaging from different "
            "places again."
        ),
        "parameters": {"type": "object", "properties": {}},
    },
}


def chat_tools() -> list[dict]:
    """Tool schemas exposed for a chat turn, honoring feature flags."""
    schemas = list(TOOLS) if settings.tools_enabled else []
    if settings.tts_enabled:
        schemas.append(VOICE_NOTE_TOOL)
    if settings.image_tool_enabled:
        schemas.append(IMAGE_TOOL)
    # Visit mode rides on the world state, so it needs that enabled too.
    if settings.visit_mode_enabled and settings.world_state_enabled:
        schemas.append(START_VISIT_TOOL)
        schemas.append(END_VISIT_TOOL)
    return schemas or None


def _decode_ddg_url(href: str) -> str:
    if href.startswith("//"):
        href = "https:" + href
    parsed = urlparse(href)
    if "uddg" in (parsed.query or ""):
        qs = parse_qs(parsed.query)
        if qs.get("uddg"):
            return qs["uddg"][0]
    return href


async def web_search(query: str) -> str:
    if not query:
        return "Error: empty query."
    try:
        async with httpx.AsyncClient(
            timeout=settings.tool_http_timeout, headers={"User-Agent": _UA}
        ) as client:
            resp = await client.get(
                "https://html.duckduckgo.com/html/", params={"q": query}
            )
            resp.raise_for_status()
    except Exception as exc:  # noqa: BLE001
        logger.warning("web_search request failed: %s", exc)
        return f"Search failed: {exc}"

    soup = BeautifulSoup(resp.text, "html.parser")
    results = []
    for res in soup.select(".result")[: settings.web_search_max_results]:
        a = res.select_one(".result__a")
        if not a:
            continue
        title = a.get_text(strip=True)
        url = _decode_ddg_url(a.get("href", ""))
        snippet_el = res.select_one(".result__snippet")
        snippet = snippet_el.get_text(" ", strip=True) if snippet_el else ""
        results.append((title, url, snippet))

    if not results:
        return f"No results found for '{query}'."
    return "\n\n".join(
        f"{i + 1}. {title}\n{snippet}\n{url}"
        for i, (title, url, snippet) in enumerate(results)
    )


def _is_safe_host(host: str | None) -> bool:
    if not host:
        return False
    try:
        infos = socket.getaddrinfo(host, None)
    except socket.gaierror:
        return False
    for info in infos:
        try:
            ip = ipaddress.ip_address(info[4][0])
        except ValueError:
            return False
        if (
            ip.is_private
            or ip.is_loopback
            or ip.is_link_local
            or ip.is_reserved
            or ip.is_multicast
            or ip.is_unspecified
        ):
            return False
    return True


async def web_fetch(url: str) -> str:
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https"):
        return "Refused: only http(s) URLs are allowed."
    if not await asyncio.to_thread(_is_safe_host, parsed.hostname):
        return "Refused: URL is unreachable or points to a private address."
    try:
        async with httpx.AsyncClient(
            timeout=settings.tool_http_timeout,
            headers={"User-Agent": _UA},
            follow_redirects=True,
        ) as client:
            resp = await client.get(url)
            resp.raise_for_status()
    except Exception as exc:  # noqa: BLE001
        logger.warning("web_fetch failed: %s", exc)
        return f"Could not fetch the page: {exc}"

    ctype = resp.headers.get("content-type", "")
    if "html" not in ctype and "text" not in ctype:
        return f"(Unsupported content type: {ctype or 'unknown'})"

    soup = BeautifulSoup(resp.text, "html.parser")
    for tag in soup(["script", "style", "noscript", "header", "footer", "nav", "svg"]):
        tag.decompose()
    text = soup.get_text("\n", strip=True)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text[: settings.web_fetch_max_chars] or "(empty page)"


async def execute_tool(name: str, arguments: str) -> str:
    """Dispatch a tool call. Always returns a string (errors included) so the
    model can recover gracefully."""
    try:
        args = json.loads(arguments) if arguments and arguments.strip() else {}
    except json.JSONDecodeError:
        return "Error: could not parse tool arguments."
    if not isinstance(args, dict):
        return "Error: tool arguments must be an object."

    try:
        if name == "web_search":
            return await web_search(str(args.get("query", "")).strip())
        if name == "web_fetch":
            return await web_fetch(str(args.get("url", "")).strip())
        return f"Error: unknown tool '{name}'."
    except Exception as exc:  # noqa: BLE001
        logger.warning("tool %s crashed: %s", name, exc)
        return f"Error running {name}: {exc}"
