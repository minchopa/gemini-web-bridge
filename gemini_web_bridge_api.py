"""Official Gemini API backend (`--source api`). Standard library only, no browser.

The key comes from GEMINI_API_KEY and is sent only in a header to generativelanguage.googleapis.com.
It is never written to a result, a log or an error message.
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import threading
import time
import urllib.error
import urllib.request

__version__ = "1.3.0b2"  # of the whole package; read by pyproject.toml

API_BASE = "https://generativelanguage.googleapis.com/v1beta/models"
API_KEY_ENV = "GEMINI_API_KEY"
DEFAULT_API_MODEL = "gemini-3.8-flash"
API_WAIT = 300.0
MAX_RESPONSE_BYTES = 20 * 1024 * 1024
RETRY_STATUS = (429, 500, 503)  # the request was refused or failed; no answer was produced
RETRY_DELAYS = (2.0, 5.0)
THINKING_LEVELS = ("minimal", "low", "medium", "high", "xhigh")
_MODEL_RE = re.compile(r"[a-z0-9][a-z0-9.-]{0,99}")


class ApiModelError(ValueError):
    pass


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """urllib repeats custom headers on a redirect, which would hand the key to another host."""

    def redirect_request(self, *args, **kwargs):
        return None


def _urlopen(request, timeout: float):
    return urllib.request.build_opener(_NoRedirect()).open(request, timeout=timeout)


def parse_model(requested: str | None) -> tuple[str, str | None]:
    """'gemini-3.8-flash high' -> ('gemini-3.8-flash', 'high'). None -> the default model."""
    words = (requested or DEFAULT_API_MODEL).casefold().split()
    level = words.pop() if len(words) > 1 and words[-1] in THINKING_LEVELS else None
    if len(words) != 1 or not _MODEL_RE.fullmatch(words[0]):
        raise ApiModelError(
            f"--source api needs an API model ID such as {DEFAULT_API_MODEL}, optionally followed by a "
            f"thinking level ({', '.join(THINKING_LEVELS)})")
    return words[0], level


def build_body(prompt: str, system_instruction: str | None, level: str | None, files=()) -> dict:
    parts = [{"text": f"--- FILE: {name} ---\n{text}"} for name, text in files]
    body: dict = {"contents": [{"role": "user", "parts": [*parts, {"text": prompt}]}]}
    if system_instruction:
        body["systemInstruction"] = {"parts": [{"text": system_instruction}]}
    if level:
        body["generationConfig"] = {"thinkingConfig": {"thinkingLevel": level.upper()}}
    return body


def _failure(error: str, detail: str, **extra) -> dict:
    return {"ok": False, "error": error, "source": "api", "detail": detail[:300], **extra}


def _http_failure(status: int, raw: bytes, key: str) -> dict:
    message = ""
    try:
        error = json.loads(raw)["error"]
        message = str(error.get("message") or "") if isinstance(error, dict) else str(error)
    except (ValueError, KeyError, TypeError):
        pass
    message = message.replace(key, "[REDACTED:API_KEY]")
    code = {401: "api_auth_failed", 403: "api_auth_failed", 402: "api_payment_required",
            404: "api_model_not_found", 429: "api_rate_limited"}.get(status, "api_request_failed")
    if status == 400 and "api key" in message.casefold():
        code = "api_auth_failed"
    return _failure(code, f"HTTP {status}: {message or 'no message'}", http_status=status)


def parse_response(data, model: str, level: str | None) -> dict:
    data = data if isinstance(data, dict) else {}
    extra: dict = {"selected_model": data.get("modelVersion") or model, "thinking_level": level}
    usage = data.get("usageMetadata")
    if isinstance(usage, dict):
        extra["usage"] = {name: usage[field] for name, field in (
            ("prompt_tokens", "promptTokenCount"), ("reply_tokens", "candidatesTokenCount"),
            ("thinking_tokens", "thoughtsTokenCount"), ("total_tokens", "totalTokenCount"))
            if isinstance(usage.get(field), int)}
    blocked = (data.get("promptFeedback") or {}).get("blockReason")
    if blocked:
        return _failure("api_blocked", f"the prompt was blocked: {blocked}", sent=True, **extra)
    candidate = (data.get("candidates") or [{}])[0]
    finish = candidate.get("finishReason")
    parts = (candidate.get("content") or {}).get("parts") or []
    reply = "".join(p["text"] for p in parts if isinstance(p.get("text"), str) and not p.get("thought"))
    extra["finish_reason"] = finish
    if finish not in ("STOP", "MAX_TOKENS"):
        if reply:
            extra["partial_reply"] = reply
        return _failure("api_blocked" if finish else "empty_reply",
                        f"the answer did not finish normally: {finish}", sent=True, **extra)
    if not reply.strip():
        return _failure("empty_reply", "the model returned no text", sent=True, **extra)
    return {"ok": True, "source": "api", "reply": reply, "reply_format": "markdown",
            "complete": finish == "STOP", **extra}


def call_api(prompt: str, model: str | None = None, system_instruction: str | None = None,
             files=(), wait: float = API_WAIT, environ=None) -> dict:
    """One generateContent request. A refused request (429, 500, 503) is retried twice; one that may
    have been answered (timeout, dropped connection) is not, because that could be billed twice."""
    key = ((os.environ if environ is None else environ).get(API_KEY_ENV) or "").strip()
    if not key:
        return _failure("api_key_missing", f"set {API_KEY_ENV} (create a key at https://aistudio.google.com/apikey)")
    if not key.isascii() or not key.isprintable() or " " in key:
        return _failure("api_auth_failed", f"{API_KEY_ENV} contains characters an API key cannot have")
    try:
        name, level = parse_model(model)
    except ApiModelError as exc:
        return _failure("invalid_model", str(exc))
    body = json.dumps(build_body(prompt, system_instruction, level, files)).encode()
    started = time.monotonic()
    deadline = started + wait
    result: dict = {}
    for attempt in range(len(RETRY_DELAYS) + 1):
        request = urllib.request.Request(
            f"{API_BASE}/{name}:generateContent", data=body, method="POST",
            headers={"Content-Type": "application/json", "x-goog-api-key": key})
        try:
            with _urlopen(request, max(0.1, deadline - time.monotonic())) as response:
                raw = response.read(MAX_RESPONSE_BYTES + 1)
            if len(raw) > MAX_RESPONSE_BYTES:
                result = _failure("api_request_failed", "the response is too large", sent=True)
            else:
                result = parse_response(json.loads(raw), name, level)
            break
        except urllib.error.HTTPError as exc:
            with exc:
                try:
                    message = exc.read(65536)
                except Exception:  # the connection dropped or stalled; the status code still counts
                    message = b""
                result = _http_failure(exc.code, message, key)
            delay = RETRY_DELAYS[attempt] if attempt < len(RETRY_DELAYS) else None
            if exc.code not in RETRY_STATUS or delay is None or time.monotonic() + delay >= deadline:
                break
            time.sleep(delay)
        except TimeoutError:
            result = _failure("timeout", f"no answer within {wait:g} seconds", sent=True)
            break
        except urllib.error.URLError as exc:
            timed_out = isinstance(exc.reason, TimeoutError)
            result = _failure("timeout" if timed_out else "api_unreachable",
                              f"could not reach the Gemini API: {exc.reason}")
            break
        except ValueError:
            result = _failure("api_request_failed", "the response is not JSON", sent=True)
            break
        except Exception as exc:  # http.client errors: the connection dropped while reading
            result = _failure("api_request_failed", f"connection failed: {type(exc).__name__}", sent=True)
            break
    result["timings"] = {"total": round(time.monotonic() - started, 1)}
    return result


async def run_api(*args, **kwargs) -> dict:
    """call_api without blocking the event loop. A daemon thread, so Ctrl+C ends the process at once
    instead of waiting for the network."""
    loop = asyncio.get_running_loop()
    future = loop.create_future()

    def finish(result, error) -> None:
        if not future.done():
            future.set_exception(error) if error else future.set_result(result)

    def work() -> None:
        result = error = None
        try:
            result = call_api(*args, **kwargs)
        except Exception as exc:
            error = exc
        try:
            loop.call_soon_threadsafe(finish, result, error)
        except RuntimeError:  # the loop closed after a cancellation
            pass

    threading.Thread(target=work, daemon=True).start()
    return await future
