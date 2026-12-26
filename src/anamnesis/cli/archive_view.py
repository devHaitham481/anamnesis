"""The archive summary: `anam status`, and the end of `anam setup`.

`load()` reads the numbers; `render_*()` returns Rich renderables in the shared look, so the
README screenshot is drawn by exactly the code users run.
"""

from __future__ import annotations

import asyncio
import contextlib
import sqlite3
import time
from dataclasses import dataclass, field
from datetime import datetime

from rich.console import Group, RenderableType
from rich.table import Table
from rich.text import Text

from anamnesis.cli.look import (
    AMBER,
    FAINT,
    FG,
    GREEN,
    MUTED,
    PEACH,
    RUST,
    dot,
    frame,
    heading,
    hints,
    indent,
    section,
    wordmark,
)
from anamnesis.config import Settings
from anamnesis.core.memory import MIN_INDEX_CHARS
from anamnesis.core.models import SOURCE_LABELS
from anamnesis.core.vector import DB_FILE
from anamnesis.retention import deletes_history, kept_after_deletion

WEEK = 7 * 86400

# Web chats live on the provider's servers; their data export is the way in.
WEB_EXPORTS = [
    (
        "claude-web",
        "claude.ai",
        "Settings → Privacy → Export data  (incl. Desktop & app)",
        "https://claude.ai/settings/data-privacy-controls",
    ),
    (
        "chatgpt",
        "ChatGPT",
        "Settings → Data controls → Export data",
        "https://chatgpt.com/#settings/DataControls",
    ),
    (
        "gemini-web",
        "Gemini",
        "Takeout → only “My Activity” → “Gemini Apps”, JSON",
        "https://takeout.google.com",
    ),
]


@dataclass
class Archive:
    sources: dict[str, tuple[int, int]] = field(default_factory=dict)  # source -> (total, week)
    first: float | None = None
    messages: int = 0
    kept: dict[str, int] = field(default_factory=dict)  # tool label -> sessions it deleted
    lookups: int = 0
    embedded: int | None = None  # messages in the semantic index; None = semantic search off
    indexable: int = 0  # messages semantic search embeds

    @property
    def conversations(self) -> int:
        return sum(n for n, _ in self.sources.values())


def load(settings: Settings) -> Archive:
    from anamnesis.core.db import Database

    async def run() -> Archive:
        since = time.time() - WEEK
        async with Database(settings.db_path) as db:
            summary = await db.archive_summary(since)
            ingested = await db.ingested_paths()
            lookups = await db.lookup_count(since)
            indexable = await db.indexable_count(MIN_INDEX_CHARS)
        return Archive(
            sources=summary["sources"],
            first=summary["first"],
            messages=summary["messages"],
            kept=kept_after_deletion(ingested),
            lookups=lookups,
            embedded=_embedded_count(settings) if settings.semantic_search else None,
            indexable=indexable,
        )

    return asyncio.run(run())


def _embedded_count(settings: Settings) -> int:
    """Rows in the vector index, read directly: no embedding model needed."""
    path = settings.vector_path / DB_FILE
    if not path.is_file():
        return 0
    try:
        with contextlib.closing(sqlite3.connect(f"file:{path}?mode=ro", uri=True)) as conn:
            return int(conn.execute("SELECT COUNT(*) FROM vectors").fetchone()[0])
    except sqlite3.Error:
        return 0


def semantic_state(archive: Archive) -> str | None:
    """How far semantic search is: 'ready', 'preparing 42%', or None when it's off."""
    if archive.embedded is None or not archive.indexable:
        return None
    if archive.embedded >= archive.indexable:
        return "ready"
    return f"preparing {archive.embedded * 100 // archive.indexable}%"


def _date(ts: float) -> str:
    d = datetime.fromtimestamp(ts)
    return f"{d:%b} {d.day}, {d.year}"


def _plural(n: int, word: str) -> str:
    return f"{n:,} {word}{'' if n == 1 else 's'}"


def version() -> str:
    from importlib.metadata import PackageNotFoundError
    from importlib.metadata import version as dist_version

    try:
        return dist_version("anamnesis-cli")
    except PackageNotFoundError:
        return "dev"


def render_archive(
    archive: Archive, *, retention_days: int | None = None, connected: int | None = None
) -> RenderableType:
    """The headline: the wordmark, then what's archived per tool and the memory's vitals."""
    subtitle = None
    if connected is not None:
        mark = GREEN if connected else FAINT
        subtitle = Text.assemble(("● ", mark), (f"{_plural(connected, 'tool')} connected", MUTED))
    if not archive.conversations:
        body: RenderableType = Group(
            section("ARCHIVE"),
            Text("nothing archived yet", style=FG),
            Text("Run `anam sync`, or `anam import` an export.", style=MUTED),
        )
        return frame(wordmark(), body, title=f"anamnesis {version()}", subtitle=subtitle)

    tools = Table.grid(padding=(0, 1))
    for justify in ("left", "right", "left"):
        tools.add_column(justify=justify, no_wrap=True)
    ranked = sorted(archive.sources.items(), key=lambda kv: -kv[1][0])
    for source, (n, week) in ranked:
        tools.add_row(
            Text.assemble(dot(source), (SOURCE_LABELS.get(source, source), FG)),
            Text(f"{n:,}", style=f"bold {PEACH}"),
            Text(f"+{week}", style=GREEN) if week else Text(""),
        )

    vitals = Table.grid(padding=(0, 2))
    vitals.add_column(style=MUTED, no_wrap=True)
    vitals.add_column(style=PEACH, no_wrap=True)
    vitals.add_row("conversations", f"{archive.conversations:,}")
    vitals.add_row("messages", f"{archive.messages:,}")
    if archive.first:
        vitals.add_row("since", _date(archive.first))
    kept = sum(archive.kept.values())
    if kept:
        vitals.add_row("kept", f"{_plural(kept, 'deleted session')}")
    vitals.add_row("agents", f"{_plural(archive.lookups, 'lookup')} this week")
    semantic = semantic_state(archive)
    if semantic is not None:
        vitals.add_row("semantic", semantic)

    columns = Table.grid(padding=(0, 4))
    columns.add_column()
    columns.add_column()
    columns.add_row(section("ARCHIVE"), section("MEMORY"))
    columns.add_row(tools, vitals)

    rows: list[RenderableType] = [
        frame(wordmark(), columns, title=f"anamnesis {version()}", subtitle=subtitle)
    ]
    if deletes_history(retention_days):
        rows.append(
            indent(
                Text.assemble(
                    ("! ", AMBER),
                    (f"Claude Code deletes sessions unused for {retention_days} days. ", MUTED),
                    ("anam keep", f"bold {RUST}"),
                    (" stops that.", MUTED),
                )
            )
        )
    rows.append(Text(""))
    rows.append(
        indent(
            hints(
                ("anam <words>", "search"),
                ("anam", "browse"),
                ("anam import", "add exports"),
            )
        )
    )
    return Group(*rows)


def render_lookups(archive: Archive) -> Text:
    n = archive.lookups
    if n == 0:
        note = "no lookups in the last 7 days yet"
    else:
        note = f"looked things up {'once' if n == 1 else f'{n} times'} in the last 7 days"
    return heading("AGENTS", note, color=GREEN if n else FAINT)


TOOL_STATES = {
    "connected": ("●", GREEN, ""),
    "outdated": ("●", AMBER, "anam connect all"),
    "not connected": ("○", MUTED, "anam connect all"),
    "not installed": ("·", FAINT, ""),
}


def render_tools(tools: list[tuple[str, str]]) -> RenderableType:
    """(label, state) per AI tool: connected / outdated / not connected / not installed."""
    table = Table.grid(padding=(0, 2))
    for _ in range(3):
        table.add_column()
    for label, state in tools:
        mark, color, hint = TOOL_STATES.get(state, ("·", MUTED, ""))
        table.add_row(
            Text.assemble((f"{mark} ", color), (label, FAINT if state == "not installed" else FG)),
            Text(state, style=color),
            Text(hint, style=f"bold {RUST}"),
        )
    return Group(heading("TOOLS", "connected over MCP"), Text(""), indent(table))


def missing_exports(archive: Archive) -> list[tuple[str, str, str, str]]:
    return [e for e in WEB_EXPORTS if e[0] not in archive.sources]


def render_exports(exports: list[tuple[str, str, str, str]]) -> RenderableType:
    table = Table.grid(padding=(0, 2))
    table.add_column(no_wrap=True)
    table.add_column()
    for source, name, steps, url in exports:
        table.add_row(
            Text.assemble(dot(source), (name, f"bold {FG}")),
            Text.assemble((steps, MUTED), "\n", (url, f"underline {MUTED}")),
        )
    tail = Text.assemble(
        ("The link arrives by email. Then ", MUTED),
        ("anam import ~/Downloads/<file>.zip", f"bold {RUST}"),
    )
    return Group(
        heading("WEB CHATS", "not imported yet: they live on the providers' servers"),
        Text(""),
        indent(table),
        Text(""),
        indent(tail),
    )
