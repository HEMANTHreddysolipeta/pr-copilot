"""A hand-written tool-calling agent loop.

Responsibilities that a framework would normally hide:
  * tool dispatch with JSON-schema arguments and error recovery (errors go back to the
    model as tool results so it can correct itself)
  * human-in-the-loop gating: `write` tools become pending actions instead of running
  * context budgeting: old tool outputs are compacted so long sessions fit small
    free-tier context/rate limits
  * step limits and a forced final answer when the budget runs out
  * an event stream (thinking, tool_call, tool_result, final) for the live UI
"""
from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from typing import Any, Callable

from .llm import ChatModel, LLMResponse
from .tools import Tool, ToolContext, ToolError

Event = dict[str, Any]


@dataclass
class AgentResult:
    final: str
    messages: list[dict]
    steps: int
    tool_calls: list[dict] = field(default_factory=list)
    pending_actions: list[int] = field(default_factory=list)
    elapsed_s: float = 0.0
    stopped: str = "final"  # final | max_steps


class Agent:
    def __init__(self, llm: ChatModel, tools: list[Tool], ctx: ToolContext, system: str, *,
                 name: str = "agent", max_steps: int = 10, context_budget_chars: int = 28000,
                 on_event: Callable[[Event], None] | None = None, max_tokens: int = 4096):
        self.llm = llm
        self.tools = {t.name: t for t in tools}
        self.ctx = ctx
        self.system = system
        self.name = name
        self.max_steps = max_steps
        self.context_budget = context_budget_chars
        self.on_event = on_event or (lambda e: None)
        self.max_tokens = max_tokens

    def _emit(self, kind: str, **data: Any) -> None:
        self.on_event({"agent": self.name, "type": kind, "ts": time.time(), **data})

    def run(self, user: str, history: list[dict] | None = None) -> AgentResult:
        t0 = time.time()
        messages: list[dict] = [{"role": "system", "content": self.system}]
        messages += history or []
        messages.append({"role": "user", "content": user})
        schemas = [t.schema() for t in self.tools.values()]
        calls_log: list[dict] = []
        pending: list[int] = []

        for step in range(1, self.max_steps + 1):
            self._compact(messages)
            last_step = step == self.max_steps
            if last_step:
                # Providers reject tool-call transcripts without tool schemas, so flatten them to plain text.
                messages = _flatten(messages)
                messages.append({"role": "user", "content": "Step budget reached. Do not call tools. Give your final answer now in the required format."})
            resp: LLMResponse = self.llm.chat(messages, None if last_step else schemas, max_tokens=self.max_tokens)
            self._emit("llm", step=step, model=f"{resp.provider}:{resp.model}", tokens=resp.prompt_tokens + resp.completion_tokens)
            if not resp.tool_calls:
                messages.append({"role": "assistant", "content": resp.content})
                self._emit("final", content=resp.content)
                return AgentResult(resp.content, messages, step, calls_log, pending, time.time() - t0,
                                   "max_steps" if last_step else "final")

            if resp.content:
                self._emit("thinking", content=resp.content)
            messages.append({
                "role": "assistant",
                "content": resp.content or "",
                "tool_calls": [{"id": tc.id, "type": "function",
                                "function": {"name": tc.name, "arguments": tc.raw_arguments or json.dumps(tc.arguments)}}
                               for tc in resp.tool_calls],
            })
            for tc in resp.tool_calls:
                self._emit("tool_call", tool=tc.name, arguments=tc.arguments, id=tc.id)
                ts = time.time()
                output, ok, action_id = self._dispatch(tc.name, tc.arguments)
                if action_id is not None:
                    pending.append(action_id)
                calls_log.append({"tool": tc.name, "arguments": tc.arguments, "ok": ok, "duration_s": round(time.time() - ts, 2)})
                self._emit("tool_result", tool=tc.name, ok=ok, output=output[:1500], id=tc.id)
                messages.append({"role": "tool", "tool_call_id": tc.id, "content": output})

        return AgentResult("", messages, self.max_steps, calls_log, pending, time.time() - t0, "max_steps")

    def _dispatch(self, name: str, args: dict) -> tuple[str, bool, int | None]:
        tool = self.tools.get(name)
        if tool is None:
            return f"ERROR: unknown tool '{name}'. Available: {', '.join(self.tools)}", False, None
        if "_unparsed" in args:
            return "ERROR: tool arguments were not valid JSON. Retry with a JSON object.", False, None
        try:
            result = tool.fn(self.ctx, **args)
        except ToolError as e:
            return f"ERROR: {e}", False, None
        except TypeError as e:
            return f"ERROR: bad arguments for {name}: {e}", False, None
        except Exception as e:  # tools must never crash the loop
            return f"ERROR: {name} failed: {type(e).__name__}: {e}", False, None

        if tool.permission == "write":
            # Validation passed; queue for a human instead of executing.
            if self.ctx.store is None:
                return "ERROR: write actions need a store for approvals", False, None
            reason = str(args.get("description", ""))[:500]
            stored = dict(args)
            try:  # remember which commit the change was written against, so approval applies it there
                from .gitutil import head_sha
                stored["_at"] = head_sha(self.ctx.repo_root, self.ctx.head)
            except Exception:
                pass
            action = self.ctx.store.add_action(self.ctx.repo_name, self.ctx.pr_number, name, stored, reason)
            self._emit("approval_required", tool=name, action_id=action["id"], token=action["token"], reason=reason)
            return (f"Queued as action `{action['token']}`. It will only be applied after a human approves it "
                    f"(comment `/approve {action['token']}` or use the dashboard). Tell the user it is awaiting approval."), True, action["id"]
        return result, True, None

    def _compact(self, messages: list[dict]) -> None:
        """Shrink the oldest tool outputs once the transcript exceeds the budget."""
        def size() -> int:
            return sum(len(str(m.get("content") or "")) for m in messages)

        if size() <= self.context_budget:
            return
        tool_idxs = [i for i, m in enumerate(messages) if m["role"] == "tool"]
        for i in tool_idxs[:-2]:  # keep the two most recent results intact
            content = str(messages[i]["content"])
            if len(content) > 400:
                messages[i]["content"] = content[:300] + f"\n[compacted: {len(content)} chars of earlier tool output removed]"
            if size() <= self.context_budget:
                return


def _flatten(messages: list[dict]) -> list[dict]:
    out: list[dict] = []
    for m in messages:
        if m["role"] == "assistant" and m.get("tool_calls"):
            calls = "; ".join(f"{c['function']['name']}({c['function']['arguments']})" for c in m["tool_calls"])
            out.append({"role": "assistant", "content": (m.get("content") or "") + f"\n[called tools: {calls}]"})
        elif m["role"] == "tool":
            out.append({"role": "user", "content": f"[tool result]\n{m['content']}"})
        else:
            out.append(m)
    return out
