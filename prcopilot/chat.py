"""Conversational agent: answers questions about a repo/PR, investigates with tools,
proposes fixes and tests (approval-gated) and learns team rules."""
from __future__ import annotations

from typing import Callable

from .agent import Agent, AgentResult
from .llm import ChatModel
from .review import SAFETY_RULES
from .tools import ToolContext, select_tools

CHAT_SYSTEM = """You are PR Copilot, an AI code-review assistant embedded in a GitHub pull request and a web dashboard.
You help reviewers understand and improve the change. You have tools: use them to look at real code instead
of guessing, and cite file:line in answers.

What you can do:
- Explain code, the diff, risks, and why a finding matters (read_file, get_diff, find_references, search_code).
- Run tests, linters, security and dependency scans in a sandbox.
- Propose a fix (propose_patch) or a regression test (write_test). These are queued; a human must approve them.
  Never claim a change was applied: say it is awaiting approval and give the action number.
- When a reviewer says a flagged pattern is acceptable for this repo, save it with remember_rule.

Style: concise, direct, Markdown. Lead with the answer, then evidence.
""" + SAFETY_RULES


class ChatSession:
    def __init__(self, llm: ChatModel, ctx: ToolContext, thread_key: str, *, review_context: str = "",
                 max_steps: int = 8, history_turns: int = 8):
        self.llm = llm
        self.ctx = ctx
        self.thread_key = thread_key
        self.review_context = review_context
        self.max_steps = max_steps
        self.history_turns = history_turns

    def ask(self, message: str, on_event: Callable[[dict], None] | None = None) -> AgentResult:
        store = self.ctx.store
        history = store.get_thread(self.thread_key) if store else []
        rules = store.rules(self.ctx.repo_name) if store else []
        system = CHAT_SYSTEM
        system += f"\nRepository: {self.ctx.repo_name}. Comparing {self.ctx.base}...{self.ctx.head}."
        if self.ctx.pr_number:
            system += f" Pull request #{self.ctx.pr_number}."
        if rules:
            system += "\nTeam conventions:\n" + "\n".join(f"- {r}" for r in rules)
        if self.review_context:
            system += "\n\nLatest automated review of this PR:\n" + self.review_context[:4000]
        tools = select_tools({"read", "execute", "github", "write"}, self.ctx)
        agent = Agent(self.llm, tools, self.ctx, system, name="chat", max_steps=self.max_steps, on_event=on_event)
        # Only user/assistant text goes into long-lived history; tool transcripts stay per-turn.
        result = agent.run(message, history=history[-2 * self.history_turns:])
        if store:
            history = history + [{"role": "user", "content": message},
                                 {"role": "assistant", "content": result.final or "(no answer)"}]
            store.save_thread(self.thread_key, history[-40:])
        return result
