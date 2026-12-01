from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import load_dotenv

load_dotenv()


def _env(name: str, default: str = "") -> str:
    return os.environ.get(name, default).strip()


@dataclass
class Settings:
    providers: list[str] = field(
        default_factory=lambda: [p.strip() for p in _env("PRC_PROVIDERS", "groq,cerebras,gemini,ollama").split(",") if p.strip()]
    )
    github_token: str = field(default_factory=lambda: _env("GITHUB_TOKEN"))
    webhook_secret: str = field(default_factory=lambda: _env("GITHUB_WEBHOOK_SECRET"))
    bot_handle: str = field(default_factory=lambda: _env("PRC_BOT_HANDLE", "@prcopilot"))
    sandbox: str = field(default_factory=lambda: _env("PRC_SANDBOX", "local"))
    sandbox_image: str = field(default_factory=lambda: _env("PRC_SANDBOX_IMAGE", "prcopilot-sandbox:latest"))
    parallel: bool = field(default_factory=lambda: _env("PRC_PARALLEL", "0") == "1")
    prompt_guard: bool = field(default_factory=lambda: _env("PRC_PROMPT_GUARD", "1") == "1")
    data_dir: Path = field(default_factory=lambda: Path(_env("PRC_DATA_DIR", ".prcopilot")))

    @property
    def db_path(self) -> Path:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        return self.data_dir / "state.db"


def get_settings() -> Settings:
    return Settings()
