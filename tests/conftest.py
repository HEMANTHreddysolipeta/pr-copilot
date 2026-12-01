import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from evals.cases import CASES  # noqa: E402
from evals.run_eval import build_case  # noqa: E402
from prcopilot.safety import Sandbox  # noqa: E402
from prcopilot.store import Store  # noqa: E402
from prcopilot.tools import ToolContext  # noqa: E402


@pytest.fixture
def make_case(tmp_path):
    def _make(case_id: str):
        case = next(c for c in CASES if c.id == case_id)
        repo, line = build_case(case, tmp_path / case_id)
        ctx = ToolContext(repo_root=repo, base="main", head="pr", repo_name="test-repo",
                          sandbox=Sandbox("local"), store=Store(":memory:"))
        return case, ctx, line
    return _make
