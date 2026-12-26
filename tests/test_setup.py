"""`anam setup`: the guided first run, against a fake home (never touches real tool configs)."""

from __future__ import annotations

import io
import json
from pathlib import Path

import pytest

from anamnesis.cli.__main__ import main


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("CODEX_HOME", str(home / ".codex"))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    monkeypatch.setenv("ANAMNESIS_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("ANAMNESIS_SEMANTIC_SEARCH", "false")
    monkeypatch.setattr("anamnesis.ingest.runner.default_sources", lambda: [])
    monkeypatch.setattr("anamnesis.connect._claude_bin", lambda: None)  # no real `claude`
    monkeypatch.setattr("shutil.which", lambda name: None)
    return home


def gemini_entry(home: Path) -> dict[str, object] | None:
    path = home / ".gemini" / "settings.json"
    if not path.is_file():
        return None
    servers: dict[str, dict[str, object]] = json.loads(path.read_text()).get("mcpServers", {})
    return servers.get("anamnesis")


def test_setup_with_no_tools(home: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["setup", "--yes"]) == 0
    out = capsys.readouterr().out
    assert "None of the supported tools were found" in out
    assert "Nothing to connect" in out and "DONE" in out


def test_setup_connects_found_tools_and_is_rerunnable(
    home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (home / ".gemini").mkdir()
    assert main(["setup", "--yes"]) == 0
    out = capsys.readouterr().out
    assert "✓ Gemini CLI" in out and "Restart Gemini CLI" in out
    entry = gemini_entry(home)
    assert entry is not None and entry["args"] == ["-m", "anamnesis.memory_mcp"]

    assert main(["setup", "--yes", "--skip-import"]) == 0  # second run: nothing to change
    assert "already connected" in capsys.readouterr().out


def test_setup_asks_before_connecting(
    home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    (home / ".gemini").mkdir()
    # Piped (curl | sh) with no terminal: never edit configs without asking.
    monkeypatch.setattr("sys.stdin", io.StringIO(""))
    assert main(["setup", "--skip-import"]) == 0
    assert "Run `anam connect all` when ready" in capsys.readouterr().out
    assert gemini_entry(home) is None

    class Tty(io.StringIO):
        def isatty(self) -> bool:
            return True

    monkeypatch.setattr("sys.stdin", Tty("n\n"))
    assert main(["setup", "--skip-import"]) == 0
    assert gemini_entry(home) is None
    monkeypatch.setattr("sys.stdin", Tty("\n"))  # Enter = yes
    assert main(["setup", "--skip-import"]) == 0
    assert gemini_entry(home) is not None


def test_disconnect_all(home: Path, capsys: pytest.CaptureFixture[str]) -> None:
    (home / ".gemini").mkdir()
    main(["connect", "all"])
    assert gemini_entry(home) is not None
    assert main(["disconnect", "all"]) == 0
    assert gemini_entry(home) is None
    assert main(["disconnect", "all"]) == 0
    assert "No AI tool is connected" in capsys.readouterr().out


def test_setup_offers_to_keep_claude_code_history(
    home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    (home / ".claude" / "projects").mkdir(parents=True)
    monkeypatch.setattr("sys.stdin", io.StringIO(""))  # no terminal: never changed unasked
    assert main(["setup", "--skip-import"]) == 0
    out = capsys.readouterr().out
    assert "Claude Code deletes conversations after 30 days" in out
    assert "anam keep" in out and not (home / ".claude" / "settings.json").exists()
    assert "Add your web chats" in out and "anam import" in out

    assert main(["setup", "--yes", "--skip-import"]) == 0
    assert json.loads((home / ".claude" / "settings.json").read_text())["cleanupPeriodDays"] > 30
    assert main(["setup", "--yes", "--skip-import"]) == 0
    assert "Nothing to change" in capsys.readouterr().out


def test_ctrl_c_and_crashes_end_in_one_line(
    home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    (home / ".gemini").mkdir()

    class Tty(io.StringIO):
        def isatty(self) -> bool:
            return True

    def interrupted(_: str = "") -> str:
        raise KeyboardInterrupt

    monkeypatch.setattr("sys.stdin", Tty(""))
    monkeypatch.setattr("builtins.input", interrupted)
    assert main(["setup", "--skip-import"]) == 130
    err = capsys.readouterr().err
    assert "Cancelled." in err and "Traceback" not in err

    def boom(*_: object) -> int:
        raise RuntimeError("disk on fire")

    monkeypatch.delenv("ANAMNESIS_DEBUG", raising=False)
    monkeypatch.setitem(__import__("anamnesis.cli.__main__").cli.__main__.COMMANDS, "status", boom)
    assert main(["status"]) == 1
    err = capsys.readouterr().err
    assert "RuntimeError: disk on fire" in err and "Traceback" not in err
    assert "Details:" in err and "issues" in err
    log = Path(err.split("Details: ")[1].split(".log")[0] + ".log")
    assert "disk on fire" in log.read_text() and "Traceback" in log.read_text()


def test_setup_embeds_in_the_background(
    home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("ANAMNESIS_SEMANTIC_SEARCH", "true")
    monkeypatch.setattr(
        "anamnesis.core.memory.OnnxEmbedder",
        lambda *a, **k: pytest.fail("setup must not embed in the foreground"),
    )
    started: list[list[str]] = []
    monkeypatch.setattr("subprocess.Popen", lambda cmd, **kwargs: started.append(cmd) or None)
    assert main(["setup", "--yes"]) == 0
    assert started and started[0][1:] == ["-m", "anamnesis.cli", "sync"]
    assert "Semantic search is being prepared in the background" in capsys.readouterr().out
