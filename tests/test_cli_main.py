"""The `anam` / `anam-web` entry points: names people type, help, and quiet logs."""

from __future__ import annotations

import pytest

from anamnesis.cli import __main__ as cli
from anamnesis.web import __main__ as web


@pytest.mark.parametrize(
    ("typed", "tool"),
    [
        ("gemini", "gemini-cli"),
        ("Gemini", "gemini-cli"),
        ("claude", "claude-code"),
        ("desktop", "claude-desktop"),
        ("codex-cli", "codex"),
        ("cursor", "cursor"),
        ("all", "all"),
    ],
)
def test_tool_names_people_type(typed: str, tool: str) -> None:
    assert cli._tool_name(typed) == tool


def test_anam_web_has_real_arguments(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as done:
        web.main(["--help"])  # used to start the server instead
    assert done.value.code == 0 and "--port" in capsys.readouterr().out


def test_progress_is_quiet_in_logs(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("sys.stdout.isatty", lambda: False)
    for done in range(0, 1001, 64):
        cli._progress(min(done, 1000), 1000)
    cli._progress(1000, 1000)
    lines = capsys.readouterr().out.splitlines()
    assert lines[0] == "Embedding for semantic search: started (1000 messages)"
    assert lines[-1] == "Embedding for semantic search: done (1000 messages)"
    assert len(lines) <= 3 and not any("\r" in ln for ln in lines)
