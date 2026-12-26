"""`anam` command line.

anam setup                guided first run: import history, connect your AI tools
anam                      open the terminal memory browser
anam sync [--watch]       import new history from Claude Code, Codex, Gemini CLI, Cursor
anam import FILE...       import a ChatGPT / claude.ai / Gemini (Takeout) data export
anam search QUERY         search all memory from the shell (or just: anam QUERY)
anam connect [TOOL|all]   give AI tools access to the memory (MCP); no TOOL = show status
anam disconnect TOOL|all
anam status               your archive: what is kept, per tool, and what's missing
anam keep                 stop Claude Code deleting its own sessions after 30 days
anam mcp                  run the MCP server (started for you by connected tools)
anam node …               your self-hosted node: deploy, link, status, activity, revoke, wipe
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import logging
import os
import sys
from pathlib import Path

from anamnesis.config import Settings, load_settings


def _log_to_file(settings: Settings, name: str = "anamnesis.log") -> None:
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(
        filename=settings.data_dir / name,
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )


async def _with_service(settings: Settings, fn, quiet: bool = False):  # type: ignore[no-untyped-def]
    from anamnesis.core.memory import MemoryService

    if not quiet:
        print("Opening memory…", file=sys.stderr, flush=True)
    service = await MemoryService.create(settings)
    try:
        return await fn(service)
    finally:
        await service.close()


def _print_report(report) -> None:  # type: ignore[no-untyped-def]
    from anamnesis.core.models import SOURCE_LABELS

    if report.messages_added:

        def label(k: str) -> str:
            if k.startswith("device:"):
                return f"from {k.removeprefix('device:')}"
            return SOURCE_LABELS.get(k, k)

        per = ", ".join(f"{label(k)}: {v}" for k, v in report.by_source.items())
        print(f"Imported {report.messages_added} new messages ({per}).")
    elif not report.shared:
        print("Memory is up to date.")
    if report.shared:
        print(f"Shared {report.shared} messages with your other computers.")
    for err in report.errors:
        print(f"  warning: {err}", file=sys.stderr)


def _progress(done: int, total: int) -> None:
    if sys.stdout.isatty():
        end = "\n" if done >= total else ""
        print(f"\rEmbedding for semantic search: {done}/{total}", end=end, flush=True)
    elif done >= total or done == min(64, total):  # a log or a pipe: the start and the end only
        state = "done" if done >= total else "started"
        print(f"Embedding for semantic search: {state} ({total} messages)", flush=True)


_EXPORT_HELP = """where to get an export:
  claude.ai   Settings → Privacy → Export data   (also covers Claude Desktop and the app)
              https://claude.ai/settings/data-privacy-controls
  ChatGPT     Settings → Data controls → Export data
              https://chatgpt.com/#settings/DataControls
  Gemini      Google Takeout → only "My Activity" → "Gemini Apps", format JSON
              https://takeout.google.com

The download link arrives by email. Importing a newer export later only adds what's new."""


def cmd_sync(settings: Settings, args: argparse.Namespace) -> int:
    from anamnesis.ingest.runner import exchange_with_devices, scan, sync_lock, watch

    async def run(service):  # type: ignore[no-untyped-def]
        with sync_lock(settings.data_dir) as acquired:
            if not acquired:
                print("Another Anamnesis process is syncing right now; try again shortly.")
                return 1
            report = await scan(service, force=args.force, index=False)
            await exchange_with_devices(service, report)
            _print_report(report)
            if not getattr(args, "no_embed", False):
                await service.backfill_index(progress=_progress)
        if args.watch:
            print(f"Watching for new conversations every {args.interval:.0f}s (Ctrl+C to stop)…")
            await watch(service, interval=args.interval)
        return 0

    if getattr(args, "no_embed", False):  # don't load (or download) the embedding model
        settings = settings.model_copy(update={"semantic_search": False})
    try:
        return int(asyncio.run(_with_service(settings, run)))
    except KeyboardInterrupt:
        return 0


def cmd_import(settings: Settings, args: argparse.Namespace) -> int:
    from anamnesis.ingest.exports import ExportFormatError
    from anamnesis.ingest.runner import import_file

    paths = [Path(f).expanduser() for f in args.files]
    missing = [p for p in paths if not p.is_file()]
    for path in missing:
        print(f"{path}: file not found", file=sys.stderr)
    paths = [p for p in paths if p not in missing]

    async def run(service):  # type: ignore[no-untyped-def]
        code = 1 if missing else 0
        for path in paths:
            try:
                report = await import_file(service, path, index=False)
            except ExportFormatError as e:
                print(str(e), file=sys.stderr)
                code = 1
                continue
            print(
                f"{path.name}: {report.conversations} conversations, "
                f"{report.messages_added} new messages."
            )
        return code

    return int(asyncio.run(_with_service(settings, run)))


def cmd_search(settings: Settings, args: argparse.Namespace) -> int:
    from rich.padding import Padding
    from rich.text import Text

    from anamnesis.cli import look
    from anamnesis.core.models import SOURCE_LABELS, SearchHit

    query = " ".join(args.query)

    async def run(service):  # type: ignore[no-untyped-def]
        return await service.search(query, k=args.limit * 3, source=args.source)

    best: dict[str, SearchHit] = {}  # one result per conversation: its best message
    for h in asyncio.run(_with_service(settings, run, quiet=True)):
        best.setdefault(h.thread_id, h)
    hits = list(best.values())[: args.limit]
    con = look.console()
    if not hits:
        con.print(Text(f"No matches for “{query}”.", style=look.MUTED))
        return 0
    terms = look.query_terms(query)
    con.print()
    for i, h in enumerate(hits, 1):
        where = " · ".join(
            p
            for p in (
                look.project_name(h.project),
                look.relative_time(h.created_at) if h.created_at else "",
            )
            if p
        )
        con.print(Text.assemble((f"{i:>2}  ", look.MUTED), (h.thread_title or "Untitled", "bold")))
        tool = SOURCE_LABELS.get(h.source or "", h.source or "")
        con.print(
            Text.assemble(
                "    ",
                look.pill(tool, look.source_color(h.source)),
                (f"  {where}", look.MUTED),
                ("  · some of the words" if h.match == "partial" else "", look.MUTED),
            )
        )
        body = Text(look.snippet(h.content, terms))
        body.highlight_words(terms, style=f"bold {look.RUST}", case_sensitive=False)
        con.print(Padding(body, (0, 2, 1, 4)), soft_wrap=False)
    return 0


def _tilde(path: Path) -> str:
    """~/… for paths in your home folder (shorter, and doesn't print your username)."""
    try:
        return "~/" + str(path.resolve().relative_to(Path.home().resolve()))
    except ValueError:
        return str(path)


def tool_states() -> list[tuple[str, str]]:
    from anamnesis.connect import targets

    out = []
    for t in targets().values():
        if t.connected():
            state = "connected" if t.current() else "outdated"
        else:
            state = "not connected" if t.installed() else "not installed"
        out.append((t.label, state))
    return out


def cmd_status(settings: Settings, _: argparse.Namespace) -> int:
    from rich.text import Text

    from anamnesis.cli import archive_view
    from anamnesis.cli.look import MUTED, console, heading
    from anamnesis.core.devices import load_config
    from anamnesis.retention import claude_code_cleanup_days

    archive = archive_view.load(settings)
    con = console()
    con.print()
    states = tool_states()
    connected = sum(state == "connected" for _, state in states)
    con.print(
        archive_view.render_archive(
            archive, retention_days=claude_code_cleanup_days(), connected=connected
        )
    )
    con.print()
    con.print(archive_view.render_tools(states))
    missing = archive_view.missing_exports(archive)
    if missing:
        con.print()
        con.print(archive_view.render_exports(missing))
    con.print()
    cfg = load_config(settings.data_dir)
    if cfg is None:
        con.print(heading("SYNC", "off: `anam node link <url>` or `anam share`", color="#4a443d"))
    else:
        con.print(heading("SYNC", f"through {'your node ' if cfg.node else ''}{cfg.where}"))
        cmd_devices(settings, argparse.Namespace())
    con.print()
    con.print(Text(f"memory in {_tilde(settings.data_dir)}", style=MUTED))
    con.print()
    return 0


def cmd_keep(_: Settings, __: argparse.Namespace) -> int:
    from anamnesis.retention import claude_code_cleanup_days, keep_claude_code_history

    if claude_code_cleanup_days() is None:
        print("Claude Code isn't used on this computer (or its settings can't be read).")
        return 1
    try:
        print(f"Claude Code: {keep_claude_code_history()}")
    except ValueError as e:
        print(str(e), file=sys.stderr)
        return 1
    print("Old sessions now stay resumable in Claude Code (they use disk space in ~/.claude).")
    return 0


def cmd_connect(settings: Settings, args: argparse.Namespace) -> int:
    from anamnesis.cli.node_cmd import WEB_CONNECTORS, connect_web
    from anamnesis.connect import targets

    if args.tool in WEB_CONNECTORS:
        return connect_web(settings, args.tool)
    all_targets = targets()
    args.tool = _tool_name(args.tool)
    if not args.tool:
        from anamnesis.cli.archive_view import render_tools
        from anamnesis.cli.look import console

        console().print(render_tools(tool_states()))
        names = ", ".join(all_targets)
        print(f"\nConnect with: anam connect <tool>   or   anam connect all  ({names})")
        print("Web apps (through your node): anam connect claude-web | chatgpt-web")
        return 0
    if args.tool == "all":
        chosen = [t for t in all_targets.values() if t.installed()]
    elif args.tool in all_targets:
        chosen = [all_targets[args.tool]]
    else:
        print(
            f"Unknown tool {args.tool!r}. Choose from: {', '.join(all_targets)}, all, "
            + ", ".join(WEB_CONNECTORS),
            file=sys.stderr,
        )
        return 2
    code = 0
    for t in chosen:
        try:
            print(f"{t.label}: {t.connect()}")
        except Exception as e:
            print(f"{t.label}: failed: {e}", file=sys.stderr)
            code = 1
    return code


# Names people type for the tools (status shows "Gemini CLI", "Claude Code", ...).
_TOOL_ALIASES = {
    "gemini": "gemini-cli",
    "claude": "claude-code",
    "claudecode": "claude-code",
    "desktop": "claude-desktop",
    "codex-cli": "codex",
}


def _tool_name(name: str | None) -> str | None:
    if not name:
        return name
    key = name.strip().lower().replace("_", "-").replace(" ", "-")
    return _TOOL_ALIASES.get(key, key)


def cmd_disconnect(_: Settings, args: argparse.Namespace) -> int:
    from anamnesis.connect import targets

    all_targets = targets()
    args.tool = _tool_name(args.tool)
    if args.tool == "all":
        chosen = [t for t in all_targets.values() if t.connected()]
        if not chosen:
            print("No AI tool is connected.")
    elif args.tool in all_targets:
        chosen = [all_targets[args.tool]]
    else:
        print(
            f"Unknown tool {args.tool!r}. Choose from: {', '.join(all_targets)}, all",
            file=sys.stderr,
        )
        return 2
    for t in chosen:
        print(f"{t.label}: {t.disconnect()}")
    return 0


def _folder(value: str | None) -> Path:
    from anamnesis.core.devices import default_folder

    return Path(value).expanduser().resolve() if value else default_folder()


def cmd_share(settings: Settings, args: argparse.Namespace) -> int:
    from anamnesis.core.devices import SyncSetupError, share

    folder = _folder(args.folder)
    try:
        code = share(settings.data_dir, folder)
    except SyncSetupError as e:
        print(str(e), file=sys.stderr)
        return 1
    print(f"Memory sync is on. Folder: {folder}")
    print("\nPairing code (keep it private, it is the encryption key):\n")
    print(f"    {code}\n")
    print("On your other computer, once this folder has synced there:")
    print(f"    anam join {code}" + (f" {folder}" if args.folder else ""))
    print("\nRun `anam sync` (or just keep using your tools) to publish this computer's memory.")
    return 0


def cmd_join(settings: Settings, args: argparse.Namespace) -> int:
    from anamnesis.core.devices import SyncSetupError, join

    folder = _folder(args.folder)
    try:
        join(settings.data_dir, folder, args.code)
    except SyncSetupError as e:
        print(str(e), file=sys.stderr)
        return 1
    print(f"Joined. Pulling memory from your other computers ({folder})…")
    code = cmd_sync(settings, argparse.Namespace(force=False, watch=False, interval=30.0))
    print("\nNext: `anam connect all` so this computer's AI tools can use the memory.")
    return code


def cmd_devices(settings: Settings, _: argparse.Namespace) -> int:
    import datetime as dt

    from anamnesis.core.devices import list_devices, load_config, this_device

    cfg = load_config(settings.data_dir)
    if cfg is None:
        print(
            "Memory sync is off. Link a node with `anam node link <url>`, or sync through a "
            "folder with `anam share`."
        )
        return 0
    me = this_device(settings.data_dir)
    print(f"Synced via {'your node ' if cfg.node else ''}{cfg.where}")
    try:
        found = list_devices(cfg)
    except OSError as e:
        print(f"  (can't reach it right now: {e})")
        return 0
    names = [d["name"] for d in found]
    for d in found:
        # Two Macs both called "MacBook-Pro" would look the same: add the short id then.
        name = d["name"] if names.count(d["name"]) == 1 else f"{d['name']} ({d['id'][:6]})"
        when = (
            dt.datetime.fromtimestamp(d["last_write"]).strftime("%Y-%m-%d %H:%M")
            if d["last_write"]
            else "never"
        )
        mark = "  (this computer)" if d["id"] == me.id else ""
        print(f"  {name:<24} last update {when}{mark}")
    return 0


def cmd_unshare(settings: Settings, _: argparse.Namespace) -> int:
    from anamnesis.core.devices import disable

    print(
        "Memory sync turned off for this computer."
        if disable(settings.data_dir)
        else "Memory sync was not on."
    )
    return 0


def cmd_mcp(_: Settings, __: argparse.Namespace) -> int:
    from anamnesis.memory_mcp.server import main as mcp_main

    mcp_main()
    return 0


def cmd_tui(settings: Settings, _: argparse.Namespace) -> int:
    _log_to_file(settings)  # never log to the terminal while the TUI owns it
    from anamnesis.cli.app import AnamnesisApp

    AnamnesisApp(settings).run()
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="anam", description="Shared local memory for all your AI tools."
    )
    from importlib.metadata import PackageNotFoundError, version

    try:
        ver = version("anamnesis-cli")
    except PackageNotFoundError:
        ver = "unknown"
    parser.add_argument("--version", action="version", version=f"anam {ver}")
    sub = parser.add_subparsers(dest="command")
    p = sub.add_parser("setup", help="guided first run: import history and connect your AI tools")
    p.add_argument("-y", "--yes", action="store_true", help="connect without asking")
    p.add_argument("--skip-import", action="store_true", help="don't import history now")
    p = sub.add_parser("sync", help="import new history from local AI tools")
    p.add_argument("--watch", action="store_true", help="keep running and import continuously")
    p.add_argument("--interval", type=float, default=30.0)
    p.add_argument("--force", action="store_true", help="re-read every file")
    p.add_argument(
        "--no-embed",
        action="store_true",
        help="import text only (keyword search); embedding for semantic search happens later",
    )
    p = sub.add_parser(
        "import",
        help="import ChatGPT / claude.ai / Gemini Takeout exports",
        description="Import web chats from a data export (the .zip, or the JSON inside it).",
        epilog=_EXPORT_HELP,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument("files", nargs="+")
    p = sub.add_parser("search", help="search memory")
    p.add_argument("query", nargs="+")
    p.add_argument("--source")
    p.add_argument("--limit", type=int, default=8)
    p = sub.add_parser("connect", help="give AI tools access to memory via MCP")
    p.add_argument("tool", nargs="?")
    p = sub.add_parser("disconnect", help="remove Anamnesis from an AI tool")
    p.add_argument("tool")
    p = sub.add_parser("share", help="sync memory across computers through a synced folder")
    p.add_argument("folder", nargs="?", help="default: iCloud Drive/Anamnesis")
    p = sub.add_parser("join", help="add this computer to memory shared from another one")
    p.add_argument("code")
    p.add_argument("folder", nargs="?", help="default: iCloud Drive/Anamnesis")
    sub.add_parser("devices", help="computers sharing this memory")
    sub.add_parser("unshare", help="stop syncing memory on this computer")
    sub.add_parser("status", help="what is stored, and which tools are connected")
    sub.add_parser("keep", help="stop Claude Code deleting its sessions after 30 days")
    sub.add_parser("mcp", help="run the MCP server on stdio")
    sub.add_parser("tui", help="open the terminal UI (default)")
    from anamnesis.cli import node_cmd

    node_cmd.add_parser(sub)
    return parser


def cmd_setup(settings: Settings, args: argparse.Namespace) -> int:
    from anamnesis.cli import setup_cmd

    return setup_cmd.run(settings, args)


COMMANDS = {
    "setup": cmd_setup,
    "sync": cmd_sync,
    "import": cmd_import,
    "search": cmd_search,
    "connect": cmd_connect,
    "disconnect": cmd_disconnect,
    "status": cmd_status,
    "keep": cmd_keep,
    "share": cmd_share,
    "join": cmd_join,
    "devices": cmd_devices,
    "unshare": cmd_unshare,
    "mcp": cmd_mcp,
    "tui": cmd_tui,
    None: cmd_tui,
}


def cmd_node(settings: Settings, args: argparse.Namespace) -> int:
    from anamnesis.cli import node_cmd

    return node_cmd.run(settings, args)


COMMANDS["node"] = cmd_node


def _search_shorthand(argv: list[str]) -> list[str]:
    """`anam <words>` searches: anything that isn't a command or an option is a query.

    Also splits a quoted command line, e.g. `anam "search preview environments"`.
    """
    if not argv or argv[0].startswith("-"):
        return argv
    first, *rest = argv[0].split(maxsplit=1)
    if first in COMMANDS:
        return [first, *rest, *argv[1:]] if rest else argv
    return ["search", *" ".join(argv).split()]


def main(argv: list[str] | None = None) -> int:
    """Run a command. Ctrl+C and unexpected errors end in one plain line, never a traceback
    (it goes to the log; ANAMNESIS_DEBUG=1 shows it here)."""
    try:
        return _run(argv)
    except KeyboardInterrupt:
        print("\nCancelled.", file=sys.stderr)
        return 130
    except BrokenPipeError:  # output piped into `head` and the like
        with contextlib.suppress(Exception):
            sys.stdout = open(os.devnull, "w")  # noqa: SIM115  (silence the flush at exit)
        return 0
    except Exception as e:
        if os.environ.get("ANAMNESIS_DEBUG"):
            raise
        log_file = _log_crash()
        where = f" Details: {log_file}" if log_file else ""
        print(f"anam: {type(e).__name__}: {e}.{where}", file=sys.stderr)
        print(f"Please report it: {ISSUES}", file=sys.stderr)
        return 1


ISSUES = "https://github.com/devHaitham481/anamnesis/issues"


def _log_crash() -> Path | None:
    import traceback

    try:
        settings = load_settings()
        settings.data_dir.mkdir(parents=True, exist_ok=True)
        path = settings.data_dir / "anamnesis.log"
        with path.open("a", encoding="utf-8") as f:
            f.write(f"\n--- anam {' '.join(sys.argv[1:])}\n{traceback.format_exc()}")
        return path
    except Exception:
        return None


def _run(argv: list[str] | None) -> int:
    argv = _search_shorthand(list(sys.argv[1:] if argv is None else argv))
    args = build_parser().parse_args(argv)
    settings = load_settings()
    serving = args.command == "node" and args.node_command == "serve"
    if args.command not in ("tui", None, "mcp") and not serving:
        logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(name)s: %(message)s")
    return int(COMMANDS[args.command](settings, args))


if __name__ == "__main__":
    sys.exit(main())
