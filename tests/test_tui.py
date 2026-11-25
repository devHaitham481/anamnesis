"""Headless TUI tests via Textual's pilot, against a real MemoryService."""

import asyncio

from textual.widgets import Input, ListView

from anamnesis.cli.app import AnamnesisApp
from anamnesis.cli.widgets import MessageView, ThreadItem
from anamnesis.core.memory import MemoryService
from tests.conftest import conversation


async def wait_until(pilot, cond, limit: float = 5.0) -> None:  # type: ignore[no-untyped-def]
    deadline = asyncio.get_running_loop().time() + limit
    while not cond():
        if asyncio.get_running_loop().time() > deadline:
            raise AssertionError("condition not met in time")
        await pilot.pause(0.05)


def views(app: AnamnesisApp) -> list[MessageView]:
    return list(app.query(MessageView))


def ready(app: AnamnesisApp) -> bool:
    return not app.query_one("#prompt", Input).disabled


async def submit(pilot, app: AnamnesisApp, text: str) -> None:  # type: ignore[no-untyped-def]
    prompt = app.query_one("#prompt", Input)
    prompt.value = text
    await pilot.press("enter")


async def test_opens_latest_conversation_read_only(service: MemoryService) -> None:
    await service.import_conversation(conversation("old", "older session", start=1_000))
    t, _ = await service.import_conversation(
        conversation("new", "how do we deploy", "via CI", title="Deploys", project="/w/api")
    )
    app = AnamnesisApp(service.settings, service)
    async with app.run_test(size=(120, 40)) as pilot:
        await wait_until(pilot, lambda: app.thread_id == t.id and len(views(app)) == 2)
        assert [v.content for v in views(app)] == ["how do we deploy", "via CI"]
        assert views(app)[0].header.startswith("You · ")
        assert app.sub_title == "Deploys · Claude Code · /w/api"
        assert [i.has_class("current") for i in app.query(ThreadItem)] == [True, False]
        status = str(app.query_one("#status").render())
        assert all(s in status for s in ("2 conversations", "1 tool", "semantic search"))
        assert not app.query("#model")  # no model picker: this is not a chat client
        await app._refresh_threads()  # a sidebar refresh keeps the full subtitle
        assert app.sub_title == "Deploys · Claude Code · /w/api"


async def test_plain_text_searches_and_open(service: MemoryService) -> None:
    a, _ = await service.import_conversation(
        conversation("a", "kubernetes cluster sizing", title="Alpha", start=1_000)
    )
    await service.import_conversation(conversation("b", "pasta recipe", title="Beta"))
    app = AnamnesisApp(service.settings, service)
    async with app.run_test(size=(120, 40)) as pilot:
        await wait_until(pilot, lambda: ready(app) and app.thread_id is not None)
        await submit(pilot, app, "kubernetes")
        await wait_until(pilot, lambda: "**Search: kubernetes**" in views(app)[-1].content)
        assert "Alpha" in views(app)[-1].content
        assert len(await service.list_threads()) == 2  # searching never creates anything
        await submit(pilot, app, "/open 1")
        await wait_until(pilot, lambda: app.thread_id == a.id)
        assert views(app)[0].content == "kubernetes cluster sizing"


async def test_history_rename_delete(service: MemoryService) -> None:
    a, _ = await service.import_conversation(
        conversation("a", "first", title="Alpha thread", start=1_000)
    )
    b, _ = await service.import_conversation(conversation("b", "second", title="Beta thread"))
    app = AnamnesisApp(service.settings, service)
    async with app.run_test(size=(120, 40)) as pilot:
        await wait_until(pilot, lambda: ready(app) and app.thread_id == b.id)  # most recent opened
        await submit(pilot, app, "/history claude-code")
        await wait_until(pilot, lambda: "Alpha thread" in views(app)[-1].content)
        await submit(pilot, app, "/open 2")
        await wait_until(pilot, lambda: app.thread_id == a.id)
        await submit(pilot, app, "/rename Renamed alpha")
        await wait_until(pilot, lambda: app.sub_title.startswith("Renamed alpha"))
        await submit(pilot, app, "/delete")
        await pilot.pause(0.1)
        assert len(await service.list_threads()) == 2  # needs confirmation
        await submit(pilot, app, "/delete")
        await wait_until(pilot, lambda: app.thread_id == b.id)
        assert [t.id for t in await service.list_threads()] == [b.id]
        for gone in ("/new", "/model gemini", "/bogus"):
            await submit(pilot, app, gone)
            await wait_until(pilot, lambda: "Unknown command" in views(app)[-1].content)


async def test_sidebar_selection(service: MemoryService) -> None:
    a, _ = await service.import_conversation(conversation("a", "one", title="First", start=1_000))
    await service.import_conversation(conversation("b", "two", title="Second"))
    app = AnamnesisApp(service.settings, service)
    async with app.run_test(size=(120, 40)) as pilot:
        await wait_until(pilot, lambda: ready(app) and app.thread_id is not None)
        lv = app.query_one("#threads", ListView)
        lv.focus()
        lv.index = 1
        await pilot.press("enter")
        await wait_until(pilot, lambda: app.thread_id == a.id)


async def test_live_updates_from_background_imports(service: MemoryService) -> None:
    t, _ = await service.import_conversation(conversation("s", "start", title="Shared"))
    app = AnamnesisApp(service.settings, service)
    async with app.run_test(size=(120, 40)) as pilot:
        await wait_until(pilot, lambda: app.thread_id == t.id)
        # A background sync appends to the open session and adds a new one.
        await service.import_conversation(conversation("s", "start", "continued in Claude Code"))
        await wait_until(
            pilot, lambda: any(v.content == "continued in Claude Code" for v in views(app))
        )
        other, _ = await service.import_conversation(conversation("o", "elsewhere"))
        await wait_until(pilot, lambda: len(list(app.query(ThreadItem))) == 2)
        await service.db.delete_thread(t.id)
        await wait_until(pilot, lambda: app.thread_id is None)
        assert other.id in {i.thread_id for i in app.query(ThreadItem)}


async def test_empty_memory_hint(service: MemoryService) -> None:
    app = AnamnesisApp(service.settings, service)
    async with app.run_test(size=(120, 40)) as pilot:
        await wait_until(pilot, lambda: ready(app))
        assert "Nothing in memory yet" in str(app.query_one("#empty").render())


async def test_app_creates_and_closes_its_own_service(settings) -> None:  # type: ignore[no-untyped-def]
    """Production path: AnamnesisApp opens the memory itself (semantic off -> no model DL)."""
    s = settings.model_copy(update={"semantic_search": False})
    app = AnamnesisApp(s)
    async with app.run_test(size=(100, 30)) as pilot:
        await wait_until(pilot, lambda: ready(app))
        assert app.service is not None and app.service.index is None
        assert "keyword search" in str(app.query_one("#status").render())
    assert app.service.db._conn is None  # closed on exit
    assert s.db_path.exists()


async def test_long_conversation_opens_with_latest_page_and_loads_earlier(
    service: MemoryService,
) -> None:
    from anamnesis.cli.app import PAGE

    texts = [f"message number {i}" for i in range(PAGE * 2 + 5)]
    t, _ = await service.import_conversation(conversation("long", *texts, title="Long"))
    app = AnamnesisApp(service.settings, service)
    async with app.run_test(size=(120, 40)) as pilot:
        await wait_until(pilot, lambda: ready(app) and app.thread_id == t.id)
        await wait_until(pilot, lambda: len(views(app)) >= PAGE)
        assert views(app)[-1].content == texts[-1]  # opens at the latest message
        assert app.query("#earlier")  # tells you there is more
        for _ in range(3):  # scrolling to the top loads earlier pages
            app.view.scroll_home(animate=False)
            await pilot.pause(0.2)
        await wait_until(pilot, lambda: len(views(app)) == len(texts))
        assert [v.content for v in views(app)] == texts  # in order, nothing twice
        assert not app.query("#earlier")


async def test_background_updates_keep_the_list_and_your_cursor(service: MemoryService) -> None:
    a, _ = await service.import_conversation(conversation("a", "one", title="A", start=1_000))
    b, _ = await service.import_conversation(conversation("b", "two", title="B", start=2_000))
    c, _ = await service.import_conversation(conversation("c", "three", title="C", start=3_000))
    app = AnamnesisApp(service.settings, service)
    async with app.run_test(size=(120, 40)) as pilot:
        await wait_until(pilot, lambda: ready(app) and app.thread_id == c.id)
        lv = app.query_one("#threads", ListView)
        before = list(app.query(ThreadItem))
        lv.focus()
        lv.index = 2  # browsing: cursor on A
        # The open conversation (already at the top) gets a new message from a background sync.
        await service.import_conversation(conversation("c", "three", "four", start=3_000))
        await wait_until(pilot, lambda: any(v.content == "four" for v in views(app)))
        await app._refresh_threads()
        assert list(app.query(ThreadItem)) == before  # updated in place, not rebuilt
        assert lv.index == 2

        # A conversation moves to the top: the list is rebuilt, the cursor stays on A.
        await service.import_conversation(conversation("b", "two", "newer", start=4_000))
        await app._refresh_threads()
        items = list(app.query(ThreadItem))
        assert [i.thread_id for i in items] == [b.id, c.id, a.id]
        assert items[lv.index or 0].thread_id == a.id


async def test_vim_keys_move_open_and_scroll(service: MemoryService) -> None:
    long = [f"line {i} " + "word " * 40 for i in range(30)]
    t1, _ = await service.import_conversation(conversation("a", *long, title="Long", start=3_000))
    await service.import_conversation(conversation("b", "two", title="Two", start=2_000))
    t3, _ = await service.import_conversation(
        conversation("c", "three", title="Three", start=1_000)
    )
    app = AnamnesisApp(service.settings, service)
    async with app.run_test(size=(120, 30)) as pilot:
        await wait_until(pilot, lambda: ready(app) and app.thread_id == t1.id)
        lv = app.query_one("#threads", ListView)
        lv.focus()
        lv.index = 0
        await pilot.press("j", "j")
        assert lv.index == 2
        await pilot.press("k")
        assert lv.index == 1
        await pilot.press("G")
        assert lv.index == 2
        await pilot.press("l")  # open it and move into the conversation
        await wait_until(pilot, lambda: app.thread_id == t3.id)
        assert app.view.has_focus
        await pilot.press("h")
        assert lv.has_focus
        await pilot.press("g", "l")
        await wait_until(pilot, lambda: app.thread_id == t1.id and len(views(app)) >= 30)
        view = app.view
        await pilot.pause()
        view.scroll_home(animate=False)
        await pilot.pause()
        await pilot.press("ctrl+d")
        await pilot.pause()
        assert view.scroll_y > 0
        down = view.scroll_y
        await pilot.press("j")
        await pilot.pause()
        assert view.scroll_y > down
        await pilot.press("ctrl+u", "ctrl+u")
        await pilot.pause()
        assert view.scroll_y == 0
        await pilot.press("slash")  # vim search: jump to the search box
        assert app.query_one("#prompt", Input).has_focus


async def test_typing_fuzzy_filters_the_list(service: MemoryService) -> None:
    await service.import_conversation(
        conversation("a", "x", title="Add session middleware", project="/w/api", start=3_000)
    )
    await service.import_conversation(conversation("b", "y", title="Pasta recipe", start=2_000))
    await service.import_conversation(
        conversation("c", "z", title="Session timeout bug", source="codex", start=1_000)
    )
    app = AnamnesisApp(service.settings, service)
    async with app.run_test(size=(120, 30)) as pilot:
        await wait_until(pilot, lambda: ready(app) and len(app.query(ThreadItem)) == 3)
        app.query_one("#prompt", Input).focus()
        await pilot.press(*"sess mid")

        def titles() -> list[str]:
            return [i._title for i in app.query(ThreadItem)]

        await wait_until(pilot, lambda: titles() == ["Add session middleware"])
        assert app.query_one("#sidebar").border_subtitle == "1 of 3"
        app.query_one("#prompt", Input).value = "sesion"  # typo-tolerant: letters in order
        await wait_until(pilot, lambda: len(titles()) == 2)
        app.query_one("#prompt", Input).value = "/help"  # commands don't filter
        await wait_until(pilot, lambda: len(titles()) == 3)
        app.query_one("#prompt", Input).value = "codex"  # tool names match too
        await wait_until(pilot, lambda: titles() == ["Session timeout bug"])
        await pilot.press("escape")  # clears the filter
        await wait_until(pilot, lambda: len(titles()) == 3)
        await pilot.press("escape")  # then back to the list
        assert app.query_one("#threads", ListView).has_focus


def test_fuzzy_score_ranks_closer_matches_higher() -> None:
    from anamnesis.cli.look import fuzzy_score

    assert fuzzy_score("xyz", "Add session middleware") is None
    exact = fuzzy_score("session", "Add session middleware")
    scattered = fuzzy_score("session", "Some essential inspection notes")
    assert exact is not None and scattered is not None and exact > scattered
    assert fuzzy_score("sess mid", "Add session middleware") is not None
    assert fuzzy_score("sess xyz", "Add session middleware") is None
