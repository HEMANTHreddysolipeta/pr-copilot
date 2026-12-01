"""Provider-agnostic LLM client with free-tier fallback.

Every provider here exposes an OpenAI-compatible Chat Completions endpoint with tool
calling, so one client covers all of them. Calls go down the configured chain
(e.g. Groq -> Cerebras -> Gemini -> local Ollama): on a rate limit, outage or
malformed tool call, the next candidate takes over. Token usage is tracked per
provider/model so reviews can report cost and latency.
"""
from __future__ import annotations

import json
import os
import re
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Protocol

import openai
from openai import OpenAI

from . import config  # noqa: F401  (loads .env)


@dataclass(frozen=True)
class Candidate:
    provider: str
    base_url: str
    key_env: str | None
    model: str
    extra: dict = field(default_factory=dict)

    @property
    def label(self) -> str:
        return f"{self.provider}:{self.model}"

    def api_key(self) -> str | None:
        if self.key_env is None:
            return "ollama"
        return os.environ.get(self.key_env, "").strip() or None


def _catalog() -> dict[str, list[Candidate]]:
    ollama_model = os.environ.get("OLLAMA_MODEL", "qwen3:4b")
    return {
        "groq": [
            Candidate("groq", "https://api.groq.com/openai/v1", "GROQ_API_KEY", "openai/gpt-oss-120b", {"reasoning_effort": "medium"}),
            Candidate("groq", "https://api.groq.com/openai/v1", "GROQ_API_KEY", "openai/gpt-oss-20b", {"reasoning_effort": "medium"}),
        ],
        "cerebras": [
            Candidate("cerebras", "https://api.cerebras.ai/v1", "CEREBRAS_API_KEY", "gpt-oss-120b", {"reasoning_effort": "medium"}),
        ],
        "gemini": [
            Candidate("gemini", "https://generativelanguage.googleapis.com/v1beta/openai/", "GEMINI_API_KEY", "gemini-2.5-flash"),
        ],
        "ollama": [
            Candidate("ollama", os.environ.get("OLLAMA_BASE_URL", "http://localhost:11434/v1"), None, ollama_model),
        ],
    }


@dataclass
class ToolCall:
    id: str
    name: str
    arguments: dict[str, Any]
    raw_arguments: str = ""


@dataclass
class LLMResponse:
    content: str
    tool_calls: list[ToolCall]
    provider: str
    model: str
    prompt_tokens: int = 0
    completion_tokens: int = 0
    latency_s: float = 0.0


class LLMError(RuntimeError):
    pass


@dataclass
class UsageTracker:
    calls: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    latency_s: float = 0.0
    by_model: dict[str, dict[str, int]] = field(default_factory=dict)
    fallbacks: int = 0
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def record(self, r: LLMResponse) -> None:
        with self._lock:
            self.calls += 1
            self.prompt_tokens += r.prompt_tokens
            self.completion_tokens += r.completion_tokens
            self.latency_s += r.latency_s
            key = f"{r.provider}:{r.model}"
            m = self.by_model.setdefault(key, {"calls": 0, "prompt_tokens": 0, "completion_tokens": 0})
            m["calls"] += 1
            m["prompt_tokens"] += r.prompt_tokens
            m["completion_tokens"] += r.completion_tokens

    def snapshot(self) -> dict:
        return {
            "calls": self.calls,
            "prompt_tokens": self.prompt_tokens,
            "completion_tokens": self.completion_tokens,
            "total_tokens": self.prompt_tokens + self.completion_tokens,
            "llm_latency_s": round(self.latency_s, 2),
            "fallbacks": self.fallbacks,
            "by_model": self.by_model,
            "cost_usd": 0.0,  # free tiers
        }


class ChatModel(Protocol):
    usage: UsageTracker

    def chat(self, messages: list[dict], tools: list[dict] | None = None, *, json_mode: bool = False,
             max_tokens: int = 4096, temperature: float = 0.2) -> LLMResponse: ...


def _parse_args(raw: str) -> dict[str, Any]:
    if not raw:
        return {}
    try:
        val = json.loads(raw)
        return val if isinstance(val, dict) else {"value": val}
    except json.JSONDecodeError:
        # Some models wrap JSON in prose or code fences; take the first object.
        m = re.search(r"\{.*\}", raw, re.S)
        if m:
            try:
                return json.loads(m.group(0))
            except json.JSONDecodeError:
                pass
    return {"_unparsed": raw}


def _recover_failed_generation(err: openai.BadRequestError, cand: "Candidate", tools) -> "LLMResponse | None":
    """gpt-oss sometimes wraps its final answer in a call to a non-existent tool such as `json`.
    Groq rejects it but returns the text as `failed_generation`; treat that as the final answer."""
    body = err.body if isinstance(err.body, dict) else {}
    inner = body.get("error", body) if isinstance(body.get("error", body), dict) else body
    text = inner.get("failed_generation")
    if not text or "attempted to call tool" not in str(err):
        return None
    names = {t["function"]["name"] for t in tools or []}
    m = re.search(r"attempted to call tool '([^']+)'", str(err))
    if m and m.group(1) in names:
        return None  # a real tool with bad arguments: resample instead
    m2 = re.search(r'"arguments"\s*:\s*(\{.*\})\s*\}?\s*$', text, re.S)
    content = m2.group(1) if m2 else text
    return LLMResponse(content=content, tool_calls=[], provider=cand.provider, model=cand.model)


def _retry_after(err: openai.APIStatusError) -> float:
    try:
        return float(err.response.headers.get("retry-after", "0"))
    except (TypeError, ValueError, AttributeError):
        return 0.0


class LLMClient:
    """Chat client that walks a chain of free-tier candidates."""

    def __init__(self, providers: list[str] | None = None, *, max_wait_s: float = 30.0, timeout_s: float = 120.0,
                 patience_s: float = 180.0):
        catalog = _catalog()
        names = providers or [p.strip() for p in os.environ.get("PRC_PROVIDERS", "groq,cerebras,gemini,ollama").split(",")]
        self.candidates: list[Candidate] = []
        # Optional pin, e.g. PRC_ONLY_MODELS=openai/gpt-oss-120b so eval runs never mix models.
        only = {m.strip() for m in os.environ.get("PRC_ONLY_MODELS", "").split(",") if m.strip()}
        for name in names:
            for cand in catalog.get(name, []):
                if cand.api_key() and (not only or cand.model in only):
                    self.candidates.append(cand)
        self.max_wait_s = max_wait_s
        self.patience_s = patience_s
        self.timeout_s = timeout_s
        self.usage = UsageTracker()
        self._clients: dict[str, OpenAI] = {}
        # Candidates that hit a long rate limit are parked until this time.
        self._cooldown: dict[str, float] = {}

    def _client(self, c: Candidate) -> OpenAI:
        key = f"{c.base_url}|{c.key_env}"
        if key not in self._clients:
            self._clients[key] = OpenAI(api_key=c.api_key(), base_url=c.base_url, timeout=self.timeout_s, max_retries=0)
        return self._clients[key]

    def describe(self) -> list[str]:
        return [f"{c.provider}:{c.model}" for c in self.candidates]

    def chat(self, messages: list[dict], tools: list[dict] | None = None, *, json_mode: bool = False,
             max_tokens: int = 4096, temperature: float = 0.2) -> LLMResponse:
        if not self.candidates:
            raise LLMError("No LLM provider configured. Set GROQ_API_KEY (free) or another key in .env, or run Ollama locally.")
        errors: list[str] = []
        for rnd in range(2):
            now = time.time()
            ordered = [c for c in self.candidates if self._cooldown.get(c.label, 0) <= now]
            if not ordered:
                # Everything is parked. If the soonest one frees up within a minute, wait for it once.
                soonest = min(self._cooldown.get(c.label, 0) for c in self.candidates)
                if rnd == 0 and soonest - now <= 60:
                    time.sleep(max(0.0, soonest - now))
                    continue
                break
            for idx, cand in enumerate(ordered):
                resp = self._try_candidate(cand, messages, tools, json_mode, max_tokens, temperature, errors)
                if resp is not None:
                    if idx > 0 or rnd > 0:
                        self.usage.fallbacks += 1
                    self.usage.record(resp)
                    return resp
        raise LLMError("All LLM providers failed: " + " | ".join(errors[-8:]))

    def _try_candidate(self, cand: Candidate, messages, tools, json_mode, max_tokens, temperature,
                       errors: list[str]) -> LLMResponse | None:
        bad_tool_calls = 0
        waited = 0.0
        for _ in range(40):
            try:
                return self._call(cand, messages, tools, json_mode, max_tokens, temperature)
            except openai.RateLimitError as e:
                wait = _retry_after(e) or 5.0
                errors.append(f"{cand.label} rate-limited (retry-after {wait:.0f}s)")
                # Per-minute limits clear quickly: pace ourselves instead of failing over.
                # Several agents (or several PR jobs) can share one free key, so keep pacing for up to
                # `patience_s` in total before giving up on this model.
                if wait <= self.max_wait_s and waited + wait <= self.patience_s:
                    time.sleep(wait + 0.5)
                    waited += wait + 0.5
                    continue
                # Daily limit or long wait: park this model and move on.
                self._cooldown[cand.label] = time.time() + wait
                return None
            except openai.BadRequestError as e:
                msg = str(e)
                errors.append(f"{cand.label} bad request: {msg[:300]}")
                recovered = _recover_failed_generation(e, cand, tools)
                if recovered is not None:
                    return recovered
                # gpt-oss sometimes emits a tool call that fails server-side schema validation; resample.
                if ("tool" in msg.lower() or "failed_generation" in msg) and bad_tool_calls < 2:
                    bad_tool_calls += 1
                    continue
                return None
            except (openai.APIConnectionError, openai.APITimeoutError, openai.InternalServerError) as e:
                errors.append(f"{cand.label} unavailable: {type(e).__name__}")
                self._cooldown[cand.label] = time.time() + 60
                return None
            except openai.APIStatusError as e:
                errors.append(f"{cand.label} HTTP {e.status_code}: {str(e)[:200]}")
                return None
        return None

    def _call(self, c: Candidate, messages, tools, json_mode, max_tokens, temperature) -> LLMResponse:
        kwargs: dict[str, Any] = {
            "model": c.model,
            "messages": messages,
            "max_tokens": max_tokens,
            "temperature": temperature,
        }
        if tools:
            kwargs["tools"] = tools
            kwargs["tool_choice"] = "auto"
        if json_mode and not tools:
            kwargs["response_format"] = {"type": "json_object"}
        if c.extra:
            kwargs["extra_body"] = dict(c.extra)
        t0 = time.time()
        r = self._client(c).chat.completions.create(**kwargs)
        dt = time.time() - t0
        msg = r.choices[0].message
        calls = []
        for tc in msg.tool_calls or []:
            raw = tc.function.arguments or ""
            calls.append(ToolCall(id=tc.id, name=tc.function.name, arguments=_parse_args(raw), raw_arguments=raw))
        usage = r.usage
        return LLMResponse(
            content=msg.content or "",
            tool_calls=calls,
            provider=c.provider,
            model=c.model,
            prompt_tokens=getattr(usage, "prompt_tokens", 0) or 0,
            completion_tokens=getattr(usage, "completion_tokens", 0) or 0,
            latency_s=dt,
        )


class FakeLLM:
    """Scripted model for tests and offline demos.

    `script` is a list of responses; each item is either a string (final answer) or a
    dict {"tool_calls": [{"name": ..., "arguments": {...}}], "content": ""}. A callable
    item receives the messages and returns one of those shapes.
    """

    def __init__(self, script: list[Any]):
        self.script = list(script)
        self.usage = UsageTracker()
        self.calls: list[list[dict]] = []

    def chat(self, messages, tools=None, *, json_mode=False, max_tokens=4096, temperature=0.2) -> LLMResponse:
        self.calls.append(list(messages))
        if not self.script:
            item: Any = "{}" if json_mode else "done"
        else:
            item = self.script.pop(0)
        if callable(item):
            item = item(messages)
        if isinstance(item, str):
            resp = LLMResponse(content=item, tool_calls=[], provider="fake", model="fake")
        else:
            calls = [ToolCall(id=f"call_{i}_{len(self.calls)}", name=t["name"], arguments=t.get("arguments", {}))
                     for i, t in enumerate(item.get("tool_calls", []))]
            resp = LLMResponse(content=item.get("content", ""), tool_calls=calls, provider="fake", model="fake")
        resp.prompt_tokens = sum(len(str(m.get("content", ""))) for m in messages) // 4
        resp.completion_tokens = len(resp.content) // 4
        self.usage.record(resp)
        return resp


def parse_json_loose(text: str) -> Any:
    """Parse JSON from model output that may include code fences or surrounding prose."""
    text = text.strip()
    fence = re.search(r"```(?:json)?\s*(.*?)```", text, re.S)
    if fence:
        text = fence.group(1).strip()
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        pass
    for open_c, close_c in (("{", "}"), ("[", "]")):
        start = text.find(open_c)
        end = text.rfind(close_c)
        if start != -1 and end > start:
            try:
                return json.loads(text[start:end + 1])
            except json.JSONDecodeError:
                continue
    raise ValueError(f"Model did not return valid JSON: {text[:300]}")
