"""The PATH watcher: one call per burst of filesystem events, on its own
thread, with no timer (ACC-PROV-267-INSTALL-WATCH).

The event tests run against a temp directory handed to ``watch`` explicitly,
so no test depends on where the suite's PATH points. The route test drives
the callback ``setup_route_handlers`` arms and proves the push carries a
freshly probed roster rather than one cached before the change.
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
import threading
import time

import pytest

from jupyterlab_ai_code_assistants_extension.core import path_watch, routes

from .test_routes import URL

LINUX_ONLY = pytest.mark.skipif(
    not sys.platform.startswith("linux"), reason="inotify is Linux only"
)

#: Long enough for a burst to close and for a second, unwanted call to arrive
#: if the debounce were missing.
QUIET = path_watch.DEBOUNCE_S * 3


def recorder():
    calls: list[float] = []
    fired = threading.Event()

    def callback() -> None:
        calls.append(time.monotonic())
        fired.set()

    return calls, fired, callback


@LINUX_ONLY
def test_a_create_fires_the_callback_once(tmp_path):
    calls, fired, callback = recorder()
    path_watch.watch([str(tmp_path)], callback)
    (tmp_path / "claude").write_text("#!/bin/sh\n")
    assert fired.wait(5.0), "a created binary did not reach the callback"
    time.sleep(QUIET)
    assert len(calls) == 1


@LINUX_ONLY
def test_a_burst_of_creates_fires_the_callback_once(tmp_path):
    calls, fired, callback = recorder()
    path_watch.watch([str(tmp_path)], callback)
    for index in range(5):
        (tmp_path / f"assistant-{index}").write_text("x")
    assert fired.wait(5.0), "the burst did not reach the callback"
    time.sleep(QUIET)
    assert len(calls) == 1, "the debounce reported a burst more than once"


@LINUX_ONLY
def test_a_delete_fires_the_callback(tmp_path):
    binary = tmp_path / "kimi"
    binary.write_text("x")
    _calls, fired, callback = recorder()
    path_watch.watch([str(tmp_path)], callback)
    binary.unlink()
    assert fired.wait(5.0), "a removed binary did not reach the callback"


@LINUX_ONLY
def test_the_callback_runs_on_the_watcher_thread(tmp_path):
    names: list[str] = []
    fired = threading.Event()

    def callback() -> None:
        names.append(threading.current_thread().name)
        fired.set()

    path_watch.watch([str(tmp_path)], callback)
    (tmp_path / "codex").write_text("x")
    assert fired.wait(5.0)
    assert set(names) == {path_watch.THREAD_NAME}
    assert path_watch.THREAD_NAME != threading.main_thread().name


@LINUX_ONLY
def test_a_missing_directory_is_skipped_silently(tmp_path):
    _calls, fired, callback = recorder()
    before = set(threading.enumerate())
    path_watch.watch([str(tmp_path / "missing"), str(tmp_path)], callback)
    assert [t.name for t in threading.enumerate() if t not in before] == [
        path_watch.THREAD_NAME
    ]
    (tmp_path / "dsh").write_text("x")
    assert fired.wait(5.0), "the existing directory was not watched"


@LINUX_ONLY
def test_a_directory_created_later_is_watched_through_its_ancestor(tmp_path):
    """A missing PATH entry is watched through its nearest existing ancestor;
    once created, the new directory is watched directly."""
    calls, fired, callback = recorder()
    late = tmp_path / "late"
    path_watch.watch([str(late)], callback)
    late.mkdir()
    assert fired.wait(5.0), "a directory created later did not reach the callback"
    fired.clear()
    (late / "claude").write_text("x")
    assert fired.wait(5.0), "the new directory was not watched directly"
    time.sleep(QUIET)
    assert len(calls) == 2


@LINUX_ONLY
def test_the_watcher_starts_one_thread_and_no_timer(tmp_path, monkeypatch):
    started: list[str | None] = []
    real_thread = threading.Thread

    class _Thread(real_thread):
        def __init__(self, *args, **kwargs):
            started.append(kwargs.get("name"))
            super().__init__(*args, **kwargs)

    class _Threading:
        Thread = _Thread

        def Timer(self, *args, **kwargs):
            raise AssertionError("the module started a timer")

    monkeypatch.setattr(path_watch, "threading", _Threading)
    fired = threading.Event()
    path_watch.watch([str(tmp_path)], fired.set)
    assert started == [path_watch.THREAD_NAME]
    # Between events the thread sleeps on select, not a clock: no call.
    assert not fired.wait(QUIET)
    (tmp_path / "copilot").write_text("x")
    assert fired.wait(5.0)


# ------------------------------------------------------------- the route push


class _FakeContents:
    delete_to_trash = False


class _FakeApp:
    """The pieces ``setup_route_handlers`` reaches for, and nothing else."""

    def __init__(self, root) -> None:
        self.settings = {
            "base_url": "/",
            "server_root_dir": str(root),
            "contents_manager": _FakeContents(),
        }
        self.handlers: list = []

    def add_handlers(self, _host, handlers) -> None:
        self.handlers.extend(handlers)


@pytest.fixture
def captured_watch(monkeypatch):
    """Replace the OS watcher so a test can fire its callback by hand."""
    captured: dict = {}

    def fake_watch(directories, callback):
        captured["directories"] = list(directories)
        captured["callback"] = callback
        return object()

    monkeypatch.setattr(routes.path_watch, "watch", fake_watch)
    return captured


async def test_a_path_change_pushes_a_forced_reprobe_to_every_window(
    monkeypatch, jp_ws_fetch, tmp_path, captured_watch
):
    """One change reaches the open window as ``refresh``, carrying the roster
    probed after the change - not the one cached inside the reuse window."""
    monkeypatch.setattr(routes, "_path_watcher", None)
    monkeypatch.setattr(routes, "_web_app", None)
    routes.setup_route_handlers(_FakeApp(tmp_path))
    assert captured_watch["directories"] == os.environ["PATH"].split(os.pathsep)

    available = {"gemini": False}
    probes: list[float] = []

    def roster() -> list[dict]:
        probes.append(time.monotonic())
        return [{
            "id": "gemini",
            "label": "Gemini",
            "enabled": True,
            "cli_path": "/stub/bin/gemini" if available["gemini"] else None,
            "available": available["gemini"],
        }]

    monkeypatch.setattr(routes, "_roster", roster)
    # A roster from before the install, still inside the reuse window: a push
    # that did not force a probe would answer with this one.
    pool = routes._RosterPool()
    pool.roster = [{
        "id": "gemini",
        "label": "Gemini",
        "enabled": True,
        "cli_path": None,
        "available": False,
    }]
    pool.at = time.monotonic()
    monkeypatch.setattr(routes, "_roster_pool", pool)

    ws = await jp_ws_fetch(URL, "events")
    try:
        available["gemini"] = True
        captured_watch["callback"]()
        message = json.loads(await asyncio.wait_for(ws.read_message(), 5.0))
        assert message["type"] == "refresh"
        status = message["status"]
        assert status["root_dir"] == str(tmp_path)
        assert status["delete_to_trash"] is False
        assert status["providers"][0]["available"] is True
        assert probes, "the push reused a roster probed before the change"
    finally:
        ws.close()


async def test_an_unchanged_roster_pushes_nothing(
    monkeypatch, jp_ws_fetch, tmp_path, captured_watch
):
    """A burst that leaves the roster unchanged reaches no window: the push
    compares the fresh probe with the watcher's own last push."""
    monkeypatch.setattr(routes, "_path_watcher", None)
    monkeypatch.setattr(routes, "_web_app", None)
    routes.setup_route_handlers(_FakeApp(tmp_path))

    available = {"gemini": False}

    def roster() -> list[dict]:
        return [{
            "id": "gemini",
            "label": "Gemini",
            "enabled": True,
            "cli_path": "/stub/bin/gemini" if available["gemini"] else None,
            "available": available["gemini"],
        }]

    monkeypatch.setattr(routes, "_roster", roster)

    ws = await jp_ws_fetch(URL, "events")
    try:
        captured_watch["callback"]()
        message = json.loads(await asyncio.wait_for(ws.read_message(), 5.0))
        assert message["type"] == "refresh"
        assert message["status"]["providers"][0]["available"] is False

        captured_watch["callback"]()
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(ws.read_message(), 0.5)

        available["gemini"] = True
        captured_watch["callback"]()
        message = json.loads(await asyncio.wait_for(ws.read_message(), 5.0))
        assert message["type"] == "refresh"
        assert message["status"]["providers"][0]["available"] is True
    finally:
        ws.close()


def test_a_second_setup_does_not_start_a_second_watcher(
    monkeypatch, tmp_path
):
    monkeypatch.setattr(routes, "_path_watcher", None)
    monkeypatch.setattr(routes, "_web_app", None)

    calls: list[list[str]] = []

    def counting_watch(directories, callback):
        calls.append(list(directories))
        return object()

    monkeypatch.setattr(routes.path_watch, "watch", counting_watch)
    routes.setup_route_handlers(_FakeApp(tmp_path))
    routes.setup_route_handlers(_FakeApp(tmp_path))
    assert len(calls) == 1
