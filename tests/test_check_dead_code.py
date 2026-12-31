"""tools/check_dead_code.py: which names it reports, and its allowlist (4.2.0-DEV10)."""
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
SCRIPT = REPO / "tools/check_dead_code.py"


def _run(repo: Path):
    return subprocess.run([sys.executable, str(SCRIPT), f"--repo={repo}"],
                          capture_output=True, text=True)


def _repo(tmp_path: Path, allow: str = "", **files: str) -> Path:
    """A tree with sysforge/<name>.py per keyword; ``tools_x`` is tools/x.py."""
    for top in ("sysforge", "tools"):
        (tmp_path / top).mkdir()
    for name, text in files.items():
        top, stem = ("tools", name[6:]) if name.startswith("tools_") else ("sysforge", name)
        (tmp_path / top / f"{stem}.py").write_text(text)
    if allow:
        (tmp_path / "tools/dead_code_allow.toml").write_text(allow)
    return tmp_path


def test_the_repo_is_clean():
    r = _run(REPO)
    assert r.returncode == 0, r.stderr


@pytest.mark.parametrize("definition", [
    "def lost(): pass", "async def lost(): pass", "class lost: pass", "lost = 1",
    "lost: int = 1", "if True:\n    lost = 1", "try:\n    lost = 1\nexcept OSError:\n    pass",
    "def lost(): return lost()",
])
def test_a_name_without_a_user_is_reported_with_its_place(tmp_path, definition):
    r = _run(_repo(tmp_path, a=f"import os\n{definition}\nos.sep\n"))
    assert r.returncode == 1
    assert "sysforge/a.py:" in r.stderr and ": lost is used by nothing" in r.stderr


@pytest.mark.parametrize("user", [
    "from sysforge.a import kept\nkept()",
    "from sysforge import a\na.kept()",
    "from sysforge.a import kept as k\nk()",
    "def f():\n    from sysforge.a import kept\n    kept()\nf()",
    'import importlib\ngetattr(importlib.import_module("sysforge.a"), "kept")',
    'print("sysforge.a:kept")',
])
@pytest.mark.parametrize("where", ["b", "tools_b"])
def test_each_way_of_using_a_name_counts(tmp_path, user, where):
    r = _run(_repo(tmp_path, a="def kept(): pass\n", **{where: user + "\n"}))
    assert r.returncode == 0, r.stderr


@pytest.mark.parametrize("mention", [
    "from sysforge.a import lost",
    "from sysforge.a import lost\n__all__ = ['lost']",
    "from sysforge.a import lost as other",
    '"""Prose about lost names."""',
    "# lost()",
])
def test_a_re_export_or_a_mention_is_not_a_use(tmp_path, mention):
    r = _run(_repo(tmp_path, a="def lost(): pass\n", b=mention + "\n"))
    assert r.returncode == 1 and "lost is used by nothing" in r.stderr


def test_dunders_and_tool_only_names_are_not_reported(tmp_path):
    r = _run(_repo(tmp_path, a="__version__ = '1'\n_ = 2\n", tools_x="def lone(): pass\n"))
    assert r.returncode == 0, r.stderr


_ALLOW = '[[allow]]\nreason = "{}"\nnames = ["sysforge/a.py::lost"]\n'


def test_an_allowed_name_passes(tmp_path):
    assert _run(_repo(tmp_path, _ALLOW.format("a hook"), a="lost = 1\n")).returncode == 0


@pytest.mark.parametrize(("reason", "code", "said"), [
    ("", "lost = 1\n", "has no reason"),
    ("a hook", "lost = 1\nprint(lost)\n", "drop the entry"),
    ("a hook", "", "drop the entry"),
])
def test_an_allowlist_entry_needs_a_reason_and_a_dead_name(tmp_path, reason, code, said):
    r = _run(_repo(tmp_path, _ALLOW.format(reason), a=code))
    assert r.returncode == 1 and said in r.stderr
