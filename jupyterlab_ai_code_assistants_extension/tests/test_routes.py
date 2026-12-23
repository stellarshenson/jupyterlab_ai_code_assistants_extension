"""Route gating, over a live jupyter_server.

The three gates run before any handler body and in a fixed order - unknown id,
turned off in settings, binary missing from PATH - so each is asserted through
the HTTP layer rather than against the helper, and the order is asserted too:
a provider that is both disabled and uninstalled must answer with the setting,
which is the one the user can act on.
"""
from __future__ import annotations

import asyncio
import dataclasses
import os
import json
from pathlib import Path
import re
import threading
import time

import ptyprocess
import pytest
import tornado

from jupyterlab_ai_code_assistants_extension.core import registry, routes, state
from jupyterlab_ai_code_assistants_extension.providers import claude as claude_provider

from .conftest import (
    CLAUDE_ENCODED,
    PROJECT_PATH,
    new_uuid,
    write_claude_tree,
    write_kimi_tree,
)


URL = "jupyterlab-ai-code-assistants-extension"


@pytest.fixture
def disable(monkeypatch):
    """Turn providers off the way saved settings do.

    Flat dotted keys, exactly as ``schema/plugin.json`` declares them and
    ``src/index.ts`` writes them - a nested ``{"providers": {...}}`` fixture is
    what let the gate pass while never firing (docs/defects.md DEF-5).
    """

    def _disable(*provider_ids: str) -> None:
        monkeypatch.setattr(
            routes,
            "_user_settings",
            lambda: {
                routes.enabled_setting_key(pid): False for pid in provider_ids
            },
        )

    return _disable


@pytest.fixture
def uninstall(monkeypatch):
    """Take providers' binaries off PATH."""

    def _uninstall(*provider_ids: str) -> None:
        original = registry.Provider.cli_path
        monkeypatch.setattr(
            registry.Provider,
            "cli_path",
            lambda self: None if self.id in provider_ids else original(self),
        )

    return _uninstall


@pytest.fixture
def present(monkeypatch):
    """Put every provider's binary on PATH, so a machine missing one still runs
    the tests that are about routing rather than about installation."""
    monkeypatch.setattr(
        registry.Provider, "cli_path", lambda self: f"/usr/bin/{self.id}"
    )


async def error_of(jp_fetch, *path, **kwargs) -> tuple[int, str]:
    """The status and ``error`` token of a refused request."""
    with pytest.raises(tornado.httpclient.HTTPClientError) as excinfo:
        await jp_fetch(*path, **kwargs)
    body = json.loads(excinfo.value.response.body)
    return excinfo.value.code, body.get("error")


async def test_status_lists_every_provider(jp_fetch):
    response = await jp_fetch(URL, "status")
    payload = json.loads(response.body)
    assert "root_dir" in payload
    listed = {entry["id"]: entry for entry in payload["providers"]}
    assert set(listed) == set(registry.providers())
    for entry in listed.values():
        # Availability is two-dimensional and both halves are reported, so the
        # panel can show a provider that is on but unusable.
        assert set(entry) >= {"id", "label", "enabled", "cli_path", "available"}
        assert entry["available"] is (entry["cli_path"] is not None)


async def test_unknown_provider_is_404(jp_fetch):
    assert await error_of(jp_fetch, URL, "providers", "nosuch", "sessions") == (
        404,
        "provider_unknown",
    )


async def test_disabled_provider_is_404(jp_fetch, disable, present):
    disable("claude")
    assert await error_of(jp_fetch, URL, "providers", "claude", "sessions") == (
        404,
        "provider_disabled",
    )


async def test_absent_cli_is_503(jp_fetch, uninstall):
    uninstall("claude")
    assert await error_of(jp_fetch, URL, "providers", "claude", "sessions") == (
        503,
        "cli_not_found",
    )


async def test_the_setting_is_reported_before_the_missing_binary(
    jp_fetch, disable, uninstall
):
    disable("claude")
    uninstall("claude")
    assert await error_of(jp_fetch, URL, "providers", "claude", "sessions") == (
        404,
        "provider_disabled",
    )


async def test_gating_is_per_provider(jp_fetch, disable, present):
    """Turning one assistant off never touches another's routes."""
    disable("claude")
    assert await error_of(jp_fetch, URL, "providers", "claude", "sessions") == (
        404,
        "provider_disabled",
    )
    response = await jp_fetch(URL, "providers", "kimi", "sessions")
    assert response.code == 200
    assert json.loads(response.body)["sessions"] == []


async def test_absent_key_reads_as_enabled(jp_fetch, monkeypatch, present):
    """Only an explicit ``false`` disables - a fresh install runs everything."""
    monkeypatch.setattr(routes, "_user_settings", lambda: {})
    response = await jp_fetch(URL, "providers", "claude", "sessions")
    assert response.code == 200


async def test_the_gate_reads_the_key_the_schema_declares(jp_fetch, present):
    """The settings key the server reads is the one the schema ships.

    The gate and the settings schema are written in two languages and were
    disagreeing silently: the schema declares ``providers.<id>.enabled`` as one
    flat key with dots in its name, and a server reading it as a nested dict
    answers "enabled" for everything (docs/defects.md DEF-5). Read the schema
    rather than restating it, so a rename of either side fails here.
    """
    schema = json.loads(
        (Path(__file__).resolve().parents[2] / "schema" / "plugin.json").read_text(
            encoding="utf-8"
        )
    )
    declared = set(schema["properties"])
    for provider_id in registry.providers():
        assert routes.enabled_setting_key(provider_id) in declared


async def test_a_flat_disable_key_gates_the_route(jp_fetch, monkeypatch, present):
    """A settings file in JupyterLab's own shape turns the provider off."""
    monkeypatch.setattr(
        routes,
        "_user_settings",
        lambda: {"providers.claude.enabled": False, "recentLimit": 10},
    )
    assert await error_of(jp_fetch, URL, "providers", "claude", "sessions") == (
        404,
        "provider_disabled",
    )
    assert (await jp_fetch(URL, "providers", "kimi", "sessions")).code == 200


#: One request per provider route, as ``(verb, path segments, body)``. The
#: segments are what follows ``providers/<id>/`` in the registered pattern.
PROVIDER_ROUTES = [
    ("GET", ("sessions",), None),
    ("GET", ("branches",), None),
    ("GET", ("colours",), None),
    ("POST", ("switch",), {"encoded_path": "x", "session_id": "y"}),
    ("POST", ("favourite",), {"project_path": "/tmp", "favourite": True}),
    ("POST", ("branch",), {"encoded_path": "x", "session_id": "y"}),
    ("POST", ("rename",), {"session_id": "y", "name": "n"}),
    ("POST", ("move",), {"encoded_path": "x", "session_id": "y", "target_path": "/tmp"}),
    ("POST", ("launch",), {"project_path": "/tmp"}),
    ("POST", ("launch-argv",), {"project_path": "/tmp"}),
    ("GET", ("terminal", "some-terminal"), None),
    ("DELETE", ("sessions",), {"encoded_path": "x"}),
]


def registered_provider_routes() -> set[str]:
    """The first segment of every provider route the server registers.

    Read off ``setup_route_handlers`` rather than typed out, because the list
    above is the whole value of the gate test and a hand-kept copy ages out
    silently: ``rename``, ``launch-argv`` and ``terminal`` were all registered
    while this test still claimed "no route can skip it" over seven of ten.
    """
    captured: list[tuple[str, object]] = []

    class _WebApp:
        settings = {"base_url": "/"}

        def add_handlers(self, _host, handlers):
            captured.extend(handlers)

    routes.setup_route_handlers(_WebApp())
    segments = set()
    for pattern, _handler in captured:
        match = re.search(r"/providers/\(\[a-z0-9-\]\+\)/([^/]+)", pattern)
        if match:
            segments.add(match.group(1))
    return segments


def test_the_gate_list_covers_every_registered_route():
    """A route added to the server without a row above fails here, not in the field."""
    assert registered_provider_routes() == {path[0] for _, path, _ in PROVIDER_ROUTES}


@pytest.mark.parametrize("verb,path,body", PROVIDER_ROUTES)
async def test_every_provider_route_is_gated(jp_fetch, disable, verb, path, body):
    """The gate lives on the shared handler, so no route can skip it."""
    disable("claude")
    kwargs = {"method": verb}
    if body is not None:
        kwargs["body"] = json.dumps(body)
    if verb == "DELETE":
        # tornado's client refuses a DELETE body unless told the verb takes one.
        kwargs["allow_nonstandard_methods"] = True
    assert await error_of(jp_fetch, URL, "providers", "claude", *path, **kwargs) == (
        404,
        "provider_disabled",
    )


@pytest.mark.parametrize("verb,path,body", PROVIDER_ROUTES)
async def test_every_provider_route_refuses_an_unknown_id(jp_fetch, verb, path, body):
    """Deleting a provider module leaves no route behind that still answers.

    The id is a wildcard in the registered pattern, so a removed assistant's
    URL still MATCHES; what must not survive is an answer. Every route resolves
    the id through the registry first, so every route answers 404
    ``provider_unknown`` (acc-crit "Remove a provider").
    """
    kwargs = {"method": verb}
    if body is not None:
        kwargs["body"] = json.dumps(body)
    if verb == "DELETE":
        kwargs["allow_nonstandard_methods"] = True
    assert await error_of(jp_fetch, URL, "providers", "nosuch", *path, **kwargs) == (
        404,
        "provider_unknown",
    )


async def test_unsupported_launch_mode_is_refused(jp_fetch, tmp_path, present):
    """A mode the descriptor does not declare never reaches the store."""
    status, error = await error_of(
        jp_fetch,
        URL,
        "providers",
        "claude",
        "launch",
        method="POST",
        body=json.dumps({"project_path": str(tmp_path), "mode": "notAMode"}),
    )
    assert (status, error) == (400, "mode_unsupported")


async def test_branch_is_refused_when_the_provider_cannot_fork(
    jp_fetch, tmp_path, present, monkeypatch
):
    """``fork_strategy: none`` answers 400 ``fork_unsupported``, not a 500."""
    provider = registry.get("claude")
    capabilities = dataclasses.replace(
        provider.descriptor.capabilities, fork_strategy="none"
    )
    monkeypatch.setattr(
        provider,
        "descriptor",
        dataclasses.replace(provider.descriptor, capabilities=capabilities),
    )
    status, error = await error_of(
        jp_fetch,
        URL,
        "providers",
        "claude",
        "branch",
        method="POST",
        body=json.dumps({"encoded_path": "x", "session_id": "y"}),
    )
    assert (status, error) == (400, "fork_unsupported")


async def test_rename_is_refused_when_the_assistant_has_no_writable_name(
    jp_fetch, present, monkeypatch
):
    """A ``can_rename: false`` descriptor refuses 400 ``rename_unsupported``
    before the store is asked - the same shape as ``fork_unsupported``.

    Staged on a monkeypatched descriptor, because no provider refuses rename
    any more: Codex, the last one without a writable name, now writes thread
    names through its own app-server (docs/defects.md DEF-PROV-301)."""
    provider = registry.get("codex")
    capabilities = dataclasses.replace(
        provider.descriptor.capabilities, can_rename=False
    )
    monkeypatch.setattr(
        provider,
        "descriptor",
        dataclasses.replace(provider.descriptor, capabilities=capabilities),
    )
    status, error = await error_of(
        jp_fetch,
        URL,
        "providers",
        "codex",
        "rename",
        method="POST",
        body=json.dumps({"encoded_path": "x", "session_id": "y", "name": "New"}),
    )
    assert (status, error) == (400, "rename_unsupported")


@pytest.mark.parametrize(
    "name",
    [
        pytest.param("", id="empty"),
        pytest.param("   ", id="whitespace"),
        pytest.param("x" * 201, id="over-long"),
        pytest.param(None, id="missing"),
        pytest.param(7, id="not-a-string"),
    ],
)
async def test_rename_refuses_a_name_it_will_not_write(jp_fetch, present, name):
    """Checked BEFORE the capability, because a malformed body is malformed
    whichever provider it was aimed at."""
    status, error = await error_of(
        jp_fetch,
        URL,
        "providers",
        "claude",
        "rename",
        method="POST",
        body=json.dumps({"encoded_path": "x", "session_id": "y", "name": name}),
    )
    assert (status, error) == (400, "name_invalid")


async def test_rename_refuses_a_conversation_the_project_does_not_hold(
    jp_fetch, present, monkeypatch
):
    """The launch route's own pre-flight, applied here: a stale panel naming a
    deleted conversation gets 404 rather than a store-level failure."""
    provider = registry.get("claude")
    monkeypatch.setattr(
        provider.store, "project_session_ids", lambda encoded_path: ["kept"]
    )
    status, error = await error_of(
        jp_fetch,
        URL,
        "providers",
        "claude",
        "rename",
        method="POST",
        body=json.dumps({"encoded_path": "x", "session_id": "gone", "name": "New"}),
    )
    assert (status, error) == (404, "session_not_found")


async def test_rename_answers_the_stored_name_not_the_requested_one(
    jp_fetch, present, monkeypatch
):
    """The name is trimmed on the way in, and what comes back is whatever the
    store actually wrote - a provider may normalise it, and echoing the request
    would report a name that is not on disk."""
    provider = registry.get("claude")
    seen: dict = {}

    def _rename(encoded_path: str, session_id: str, name: str) -> str:
        seen.update(encoded_path=encoded_path, session_id=session_id, name=name)
        return f"{name} (stored)"

    monkeypatch.setattr(provider.store, "project_session_ids", lambda _p: ["s1"])
    monkeypatch.setattr(provider.store, "rename", _rename)
    response = await jp_fetch(
        URL,
        "providers",
        "claude",
        "rename",
        method="POST",
        body=json.dumps(
            {"encoded_path": "p1", "session_id": "s1", "name": "  New  "}
        ),
    )
    assert json.loads(response.body) == {
        "session_id": "s1",
        "name": "New (stored)",
    }
    assert seen == {"encoded_path": "p1", "session_id": "s1", "name": "New"}


async def test_rename_reports_a_store_that_would_not_write(
    jp_fetch, present, monkeypatch
):
    """A DeepSeek conversation the harness never titled has no title event to
    rewrite; the store answers None and the route says so."""
    provider = registry.get("claude")
    monkeypatch.setattr(provider.store, "project_session_ids", lambda _p: ["s1"])
    monkeypatch.setattr(provider.store, "rename", lambda *_a: None)
    status, error = await error_of(
        jp_fetch,
        URL,
        "providers",
        "claude",
        "rename",
        method="POST",
        body=json.dumps({"encoded_path": "p1", "session_id": "s1", "name": "New"}),
    )
    assert (status, error) == (400, "rename_failed")


async def test_switching_to_the_conversation_already_current_is_a_success(
    jp_fetch, tmp_path, present, monkeypatch
):
    """Re-picking the conversation a row already points at is a no-op, not an
    error: the switcher submenu excludes it, but a stale menu or a second
    client can still ask (acc-crit "Edge: switch to already-current")."""
    calls: list[tuple[str, str]] = []

    class _Store:
        provider_id = "claude"

        def switch(self, encoded_path, session_id):
            calls.append((encoded_path, session_id))
            return {"requested": session_id}

        def project_session_ids(self, encoded_path):
            return ["sid-current"]

        def resolve_current(self, encoded_path):
            # The route re-resolves after it writes the pin (DEF-102), and the
            # pin it just wrote names the conversation that was already current.
            return "sid-current"

    provider = registry.get("claude")
    monkeypatch.setattr(provider, "store", _Store())

    response = await jp_fetch(
        URL,
        "providers",
        "claude",
        "switch",
        method="POST",
        body=json.dumps({"encoded_path": "enc", "session_id": "sid-current"}),
    )
    assert response.code == 200
    payload = json.loads(response.body)
    # Success, and the row still points where it did - the panel reads
    # `current != requested` as a failed switch.
    assert payload["requested"] == "sid-current"
    assert payload["current"] == "sid-current"
    assert calls == [("enc", "sid-current")]


async def test_a_switch_to_a_conversation_that_is_gone_is_refused(
    jp_fetch, tmp_path, present, monkeypatch
):
    """The other half of the same edge: a conversation another panel deleted
    answers branch_not_found rather than pinning a row to nothing."""

    class _Store:
        provider_id = "claude"

        def switch(self, encoded_path, session_id):
            return {"error": "branch_not_found"}

    provider = registry.get("claude")
    monkeypatch.setattr(provider, "store", _Store())

    assert await error_of(
        jp_fetch,
        URL,
        "providers",
        "claude",
        "switch",
        method="POST",
        body=json.dumps({"encoded_path": "enc", "session_id": "sid-gone"}),
    ) == (404, "branch_not_found")


async def test_a_delete_answers_the_ids_that_actually_went(
    jp_fetch, tmp_path, present, monkeypatch
):
    """A conversation another panel removed first is simply absent from
    removed_ids, which is what lets the panel drop the colours of the ones
    that went and keep the rest (acc-crit "Edge: concurrent delete")."""

    class _Store:
        provider_id = "claude"

        def delete_branches(self, encoded_path, session_ids, to_trash=True):
            # One of the two is already gone by the time the request lands.
            return [sid for sid in session_ids if sid != "sid-gone"]

    provider = registry.get("claude")
    monkeypatch.setattr(provider, "store", _Store())

    response = await jp_fetch(
        URL,
        "providers",
        "claude",
        "sessions",
        method="DELETE",
        allow_nonstandard_methods=True,
        body=json.dumps(
            {"encoded_path": "enc", "session_ids": ["sid-here", "sid-gone"]}
        ),
    )
    payload = json.loads(response.body)
    assert payload["removed_ids"] == ["sid-here"]
    assert payload["removed_count"] == 1


async def test_a_delete_the_store_refuses_outright_is_a_failure(
    jp_fetch, tmp_path, present, monkeypatch
):
    class _Store:
        provider_id = "claude"

        def delete_branches(self, encoded_path, session_ids, to_trash=True):
            return None

    provider = registry.get("claude")
    monkeypatch.setattr(provider, "store", _Store())

    assert await error_of(
        jp_fetch,
        URL,
        "providers",
        "claude",
        "sessions",
        method="DELETE",
        allow_nonstandard_methods=True,
        body=json.dumps({"encoded_path": "enc", "session_ids": ["sid-here"]}),
    ) == (400, "remove_failed")


async def test_migrate_is_reachable_and_idempotent(jp_fetch, monkeypatch, tmp_path):
    """The endpoint answers a list, and a second call migrates nothing."""
    monkeypatch.setattr(
        routes.migrate, "jupyter_config_dir", lambda: str(tmp_path / "config")
    )
    first = json.loads((await jp_fetch(URL, "migrate", method="POST", body="")).body)
    second = json.loads((await jp_fetch(URL, "migrate", method="POST", body="")).body)
    assert isinstance(first["migrated"], list)
    assert second["migrated"] == []


async def test_status_reports_the_move_to_trash_preference(jp_fetch):
    """The panel has no handle on the contents manager, so the server sends it.

    Without it a delete dialog can only recite both outcomes instead of naming
    the one the click will actually have (docs/defects.md DEF-3).
    """
    payload = json.loads((await jp_fetch(URL, "status")).body)
    assert isinstance(payload["delete_to_trash"], bool)


async def test_the_colour_store_serves_all_three_verbs(jp_fetch, present):
    """``GET``/``POST``/``DELETE providers/<id>/colours``, each answering the store.

    The panel's ``ColourStore`` calls all three against this path and each of
    them reconciles its cache from the payload, so all three answer the whole
    store. The server used to register one POST ``colour`` instead, which made
    every user-set tab colour a 404 (docs/defects.md DEF-3).
    """
    session_id = "11111111-2222-3333-4444-555555555555"
    empty = json.loads((await jp_fetch(URL, "providers", "codex", "colours")).body)
    assert empty["colours"] == {}

    written = json.loads(
        (
            await jp_fetch(
                URL,
                "providers",
                "codex",
                "colours",
                method="POST",
                body=json.dumps({"session_id": session_id, "colour": "mint"}),
            )
        ).body
    )
    assert written["colours"] == {session_id: "mint"}
    reloaded = json.loads((await jp_fetch(URL, "providers", "codex", "colours")).body)
    assert reloaded["colours"] == {session_id: "mint"}

    dropped = json.loads(
        (
            await jp_fetch(
                URL,
                "providers",
                "codex",
                "colours",
                method="DELETE",
                body=json.dumps({"session_ids": [session_id]}),
                allow_nonstandard_methods=True,
            )
        ).body
    )
    assert dropped["colours"] == {}


async def test_a_native_colour_provider_accepts_a_write(jp_fetch, present):
    """The assistant supplies the default; the user's tab colour overrides it."""
    stored = json.loads(
        (
            await jp_fetch(
                URL,
                "providers",
                "claude",
                "colours",
                method="POST",
                body=json.dumps({"session_id": "abc", "colour": "mint"}),
            )
        ).body
    )
    assert stored["colours"]["abc"] == "mint"


async def test_colours_are_per_provider(jp_fetch, present):
    """A colour set against one assistant never surfaces on another's."""
    session_id = "99999999-8888-7777-6666-555555555555"
    await jp_fetch(
        URL,
        "providers",
        "codex",
        "colours",
        method="POST",
        body=json.dumps({"session_id": session_id, "colour": "sky"}),
    )
    other = json.loads((await jp_fetch(URL, "providers", "kimi", "colours")).body)
    assert other["colours"] == {}


class _FakeTerminalManager:
    """Records what a launch asked for instead of spawning a pty.

    ``get_terminal`` is get-OR-CREATE here because it is get-or-create in both
    real managers - a fake that answered None for an unknown name would hide
    DEF-32 rather than reproduce it, and ``terminals`` is the registry the
    route is required to read instead.
    """

    def __init__(self) -> None:
        self.created: list[dict] = []
        self.terminals: dict[str, "_FakePty"] = {}

    def create(self, shell_command=None, cwd=None):
        # Deliberately NO ``dimensions`` parameter: terminado accepts one and
        # drops it before the pty, so a fake that recorded it would certify a
        # resize that never happens.
        self.created.append({"shell_command": shell_command, "cwd": cwd})
        self.terminals["term-1"] = _FakePty()
        return {"name": "term-1"}

    def get_terminal(self, name):
        return self.terminals.setdefault(name, _FakePty())


class _FakePty:
    """Just enough terminal to stand in for one the manager holds.

    The pid is settable because the probe route walks ``/proc`` from it: a
    probe of a pid that is live on this machine would enumerate the real
    process tree of whatever is running as pid 1 in the container.
    """

    def __init__(self, pid: int = 1) -> None:
        self.ptyproc = self
        self.pid = pid
        self.calls: list[tuple] = []

    def setwinsize(self, rows: int, cols: int) -> None:
        self.calls.append(("setwinsize", rows, cols))

    def getwinsize(self) -> tuple[int, int]:
        sizes = [call[1:] for call in self.calls if call[0] == "setwinsize"]
        return sizes[-1] if sizes else (24, 80)

    def write(self, text: str) -> None:
        self.calls.append(("write", text))


# Above ``/proc/sys/kernel/pid_max`` on every Linux this server runs on, so
# every ``/proc/<pid>`` read the probe makes answers "gone" rather than
# reaching a process the test does not own.
UNUSED_PID = 0x40000000


async def test_a_launch_marks_the_pty_before_the_waiters_newline(
    jp_fetch, jp_serverapp, tmp_path, present, monkeypatch
):
    """The route marks the new pty 1x1, then writes the line the waiter reads.

    ``create`` returns only after every resize terminado makes at the spawn -
    0.18.1's ptyprocess sets the size once more from the parent after the
    exec (DEF-SERV-416) - and the route makes no await between ``create``, the
    mark and the line, so the mark lands after those resizes and before any
    browser resize (DEF-SERV-417). The waiter reads the line before its first
    poll read, so the mark lands before that read as well (DEF-33). The route,
    not the waiter, gives a still-marked pty its size back at the timeout, on
    the loop that applies every browser resize (DEF-SERV-418).
    """
    manager = _FakeTerminalManager()
    monkeypatch.setitem(jp_serverapp.web_app.settings, "terminal_manager", manager)
    monkeypatch.setattr(registry.Provider, "cli_path", lambda self: "/usr/bin/x")
    loop = asyncio.get_running_loop()
    call_later = loop.call_later
    scheduled: list[tuple] = []

    def recording_call_later(delay, callback, *args, **kwargs):
        scheduled.append((delay, callback, args))
        return call_later(delay, callback, *args, **kwargs)

    monkeypatch.setattr(loop, "call_later", recording_call_later)
    await jp_fetch(
        URL,
        "providers",
        "claude",
        "launch",
        method="POST",
        body=json.dumps({"project_path": str(tmp_path)}),
    )
    script = manager.created[0]["shell_command"][2]
    # No SIGWINCH trap: a trap fires on the route's own mark as well as on
    # the browser's resize, which is the race DEF-33 measured.
    assert "WINCH" not in script
    assert manager.terminals["term-1"].calls == [
        ("setwinsize", 1, 1),
        ("write", "\n"),
    ]
    [delay] = [
        delay
        for delay, callback, args in scheduled
        if callback is routes._unmark and args == (manager.terminals["term-1"],)
    ]
    # The child only reads the size, and its poll's sleeps alone outlast the
    # route's restore, so the poll is still running when the restore lands.
    assert "stty rows" not in script
    iterations = int(re.search(r"seq 1 (\d+)", script).group(1))
    pause = float(re.search(r"sleep ([\d.]+)", script).group(1))
    assert iterations * pause > delay


def test_unmark_restores_only_a_pty_nothing_resized():
    """The timeout restore gives a still-1x1 pty 24x80 (DEF-47) and leaves a
    browser's size alone (DEF-SERV-418); a terminal closed before it raises
    nothing."""
    marked, sized = _FakePty(), _FakePty()
    marked.setwinsize(1, 1)
    sized.setwinsize(30, 120)
    routes._unmark(marked)
    routes._unmark(sized)
    assert marked.getwinsize() == (24, 80)
    assert sized.getwinsize() == (30, 120)
    closed = ptyprocess.PtyProcess.spawn(["true"])
    closed.close()
    routes._unmark(closed)


async def test_probing_an_unknown_terminal_creates_nothing(
    jp_fetch, jp_serverapp, present, monkeypatch
):
    """A probe must never spawn the terminal it fails to find (DEF-32).

    ``get_terminal`` creates on a miss, and a terminal born that way has no
    ``last_activity``, so ``TerminalManager.list()`` then raises for EVERY
    terminal and ``GET /api/terminals`` 500s for every client of the server.
    """
    manager = _FakeTerminalManager()
    monkeypatch.setitem(jp_serverapp.web_app.settings, "terminal_manager", manager)
    with pytest.raises(tornado.httpclient.HTTPClientError) as excinfo:
        await jp_fetch(URL, "providers", "claude", "terminal", "never-seen")
    assert excinfo.value.code == 404
    assert manager.terminals == {}


async def test_probing_a_known_terminal_answers_its_conversation_and_colour(
    jp_fetch, jp_serverapp, present, monkeypatch
):
    """The whole point of the route, which had no test at all.

    DEF-32 covered only the miss - the 404 - so every line past the registry
    lookup was unexercised: resolving the assistant out of the pty's process
    tree, reading the conversation off it, and resolving that conversation's
    tint through the colour store. The identity half is stubbed at the store,
    since a real answer needs a live assistant in a real pty; everything the
    ROUTE does with that answer is the assertion.
    """
    session_id = "77777777-6666-5555-4444-333333333333"
    manager = _FakeTerminalManager()
    # Registered directly, never through ``create``: this is the terminal a
    # browser tab already holds, which is the only case the route answers for.
    manager.terminals["term-known"] = _FakePty(pid=UNUSED_PID)
    monkeypatch.setitem(jp_serverapp.web_app.settings, "terminal_manager", manager)
    monkeypatch.setattr(
        claude_provider.ClaudeStore, "owns_pid", lambda self, pid: pid == UNUSED_PID
    )
    monkeypatch.setattr(
        claude_provider.ClaudeStore,
        "session_id_for_pid",
        lambda self, pid: session_id,
    )
    # A hand-set tab colour, so the answer's ``colour`` is a value the store
    # actually holds rather than the None a bare scratch tree would give.
    await jp_fetch(
        URL,
        "providers",
        "claude",
        "colours",
        method="POST",
        body=json.dumps({"session_id": session_id, "colour": "lemon"}),
    )

    answer = json.loads(
        (await jp_fetch(URL, "providers", "claude", "terminal", "term-known")).body
    )
    assert answer == {
        "terminal_name": "term-known",
        "running": True,
        "cwds": [],
        "session_id": session_id,
        "colour": "lemon",
    }
    # The probe read the registry and left it alone - a get-or-create lookup
    # here is DEF-32 in the shape that does not 404.
    assert list(manager.terminals) == ["term-known"]


async def test_probing_a_terminal_running_another_assistant_says_nothing(
    jp_fetch, jp_serverapp, present, monkeypatch
):
    """One provider's panel never reads another's conversation ids.

    Same terminal, same running assistant, asked through the codex routes:
    ``running`` false, and - the part that matters - no session id and no
    colour, so a shared terminal cannot leak one assistant's conversation into
    another's panel.
    """
    manager = _FakeTerminalManager()
    manager.terminals["term-known"] = _FakePty(pid=UNUSED_PID)
    monkeypatch.setitem(jp_serverapp.web_app.settings, "terminal_manager", manager)
    monkeypatch.setattr(
        claude_provider.ClaudeStore, "owns_pid", lambda self, pid: pid == UNUSED_PID
    )
    monkeypatch.setattr(
        claude_provider.ClaudeStore,
        "session_id_for_pid",
        lambda self, pid: "77777777-6666-5555-4444-333333333333",
    )
    answer = json.loads(
        (await jp_fetch(URL, "providers", "codex", "terminal", "term-known")).body
    )
    assert answer["running"] is False
    assert answer["session_id"] is None
    assert answer["colour"] is None


async def test_a_new_session_launch_clears_a_pin_without_minting_an_id(
    jp_fetch, jp_serverapp, tmp_path, present, monkeypatch
):
    """A new conversation supersedes the one the user switched to.

    Keying the clear on ``new_session_id`` never fired for an assistant whose
    CLI mints its own id (kimi, codex declare ``mintsNewSessionId: false``), so
    the row stayed pinned to the switch target: the freshly started
    conversation was shadowed, and clicking the row resumed the old one.
    """
    monkeypatch.setitem(
        jp_serverapp.web_app.settings, "terminal_manager", _FakeTerminalManager()
    )
    encoded = "wd-demo"
    pinned = "session_11111111-2222-3333-4444-555555555555"
    state.write_pin("kimi", encoded, pinned)
    assert state.read_pin("kimi", encoded) == pinned

    response = await jp_fetch(
        URL,
        "providers",
        "kimi",
        "launch",
        method="POST",
        body=json.dumps({"project_path": str(tmp_path), "encoded_path": encoded}),
    )
    assert response.code == 200
    assert state.read_pin("kimi", encoded) is None


async def test_a_new_session_launch_also_releases_the_switch(
    jp_fetch, jp_serverapp, tmp_path, present, monkeypatch
):
    """Clearing the pin is half of it; the store's own mark has to go too.

    A store may steer the assistant's CLI by leaving something outside its
    state - Claude stamps a transcript's mtime - and that mark is justified
    only by the pin. Asserting the pin alone let the panel move to the new
    conversation while a terminal kept resuming the abandoned one for the
    length of the lead (docs/defects.md DEF-PANE-184).
    """
    monkeypatch.setitem(
        jp_serverapp.web_app.settings, "terminal_manager", _FakeTerminalManager()
    )
    released: list[str] = []
    monkeypatch.setattr(
        type(registry.get("kimi").store),
        "release_switch",
        lambda self, encoded_path: released.append(encoded_path),
        raising=False,
    )
    await jp_fetch(
        URL,
        "providers",
        "kimi",
        "launch",
        method="POST",
        body=json.dumps({"project_path": str(tmp_path), "encoded_path": "wd-demo"}),
    )
    assert released == ["wd-demo"]


async def test_resuming_a_conversation_leaves_the_switch_alone(
    jp_fetch, jp_serverapp, tmp_path, present, monkeypatch
):
    """A resume IS the switch, so its mark must survive the launch."""
    monkeypatch.setitem(
        jp_serverapp.web_app.settings, "terminal_manager", _FakeTerminalManager()
    )
    released: list[str] = []
    monkeypatch.setattr(
        type(registry.get("kimi").store),
        "release_switch",
        lambda self, encoded_path: released.append(encoded_path),
        raising=False,
    )
    pinned = "session_11111111-2222-3333-4444-555555555555"
    await jp_fetch(
        URL,
        "providers",
        "kimi",
        "launch",
        method="POST",
        body=json.dumps(
            {
                "project_path": str(tmp_path),
                "encoded_path": "wd-demo",
                "session_id": pinned,
            }
        ),
    )
    assert released == []


async def test_resuming_a_conversation_leaves_the_pin_alone(
    jp_fetch, jp_serverapp, tmp_path, present, monkeypatch
):
    """Only a NEW conversation supersedes the switch - a resume is the switch."""
    monkeypatch.setitem(
        jp_serverapp.web_app.settings, "terminal_manager", _FakeTerminalManager()
    )
    encoded = "wd-demo"
    pinned = "session_11111111-2222-3333-4444-555555555555"
    state.write_pin("kimi", encoded, pinned)
    await jp_fetch(
        URL,
        "providers",
        "kimi",
        "launch",
        method="POST",
        body=json.dumps(
            {
                "project_path": str(tmp_path),
                "encoded_path": encoded,
                "session_id": pinned,
            }
        ),
    )
    assert state.read_pin("kimi", encoded) == pinned


@pytest.mark.parametrize("inside", [True, False])
async def test_a_resume_answers_the_terminal_already_on_the_conversation(
    jp_fetch, jp_serverapp, tmp_path, present, monkeypatch, inside
):
    """A terminal whose tab was closed keeps its process and the browser cannot
    see it: the launch answers that terminal and starts no second process on
    the conversation (ACC-LNCH-152). The same conversation running outside the
    project is not this project's terminal (DEF-PANE-319), so a launch follows.
    """
    session = "session_11111111-2222-3333-4444-555555555555"
    manager = _FakeTerminalManager()
    manager.terminals["term-held"] = _FakePty(pid=UNUSED_PID)
    monkeypatch.setitem(jp_serverapp.web_app.settings, "terminal_manager", manager)
    monkeypatch.setattr(
        routes, "_tree_assistant", lambda pid: (registry.get("kimi"), session)
    )
    cwd = tmp_path / "sub" if inside else tmp_path.parent
    monkeypatch.setattr(routes, "_terminal_cwds", lambda pid: [os.path.realpath(cwd)])
    response = await jp_fetch(
        URL,
        "providers",
        "kimi",
        "launch",
        method="POST",
        body=json.dumps({"project_path": str(tmp_path), "session_id": session}),
    )
    name = json.loads(response.body)["terminal_name"]
    if inside:
        assert name == "term-held"
        assert manager.created == []
    else:
        assert name == "term-1"
        assert len(manager.created) == 1


async def test_the_argv_route_answers_the_store_argv_and_clears_the_pin(
    jp_fetch, tmp_path, present
):
    """The Launcher tile's launch is the panel's, minus the pty (ACC-LNCH-154).

    ``basic-terminal:launch`` in the sibling extension owns the spawn, so this
    route hands back the store's argv BARE - wrapping it in the terminal-init
    waiter here would run that waiter twice - and still does the pin
    bookkeeping, because a tile click starts a real conversation.
    """
    encoded = "wd-demo"
    pinned = "session_11111111-2222-3333-4444-555555555555"
    state.write_pin("kimi", encoded, pinned)

    response = await jp_fetch(
        URL,
        "providers",
        "kimi",
        "launch-argv",
        method="POST",
        body=json.dumps({"project_path": str(tmp_path), "encoded_path": encoded}),
    )
    assert response.code == 200
    argv = json.loads(response.body)["argv"]
    assert argv == registry.providers()["kimi"].store.launch_argv("/usr/bin/kimi")
    assert state.read_pin("kimi", encoded) is None


async def test_a_new_session_during_a_fork_clears_the_fork_pin(
    jp_fetch, tmp_path, present, monkeypatch, scratch_stores
):
    """New Session (+) while a Branch fork runs: the fork's pin is written
    first and the + launch clears it, so the project ranks by recency
    (DEF-SERV-356)."""
    wd = "wd-demo"
    parent = "session_11111111-2222-3333-4444-555555555555"
    write_kimi_tree(scratch_stores / "kimi", wd, [{"id": parent}])
    store = registry.get("kimi").store
    started, release = threading.Event(), threading.Event()
    fork = store.fork

    def held_fork(*args):
        started.set()
        release.wait(10)
        return fork(*args)

    monkeypatch.setattr(store, "fork", held_fork)
    loop = asyncio.get_running_loop()
    branch = asyncio.ensure_future(
        _post(
            jp_fetch,
            "kimi",
            "branch",
            {"encoded_path": wd, "session_id": parent, "name": "analysis_1"},
        )
    )
    await loop.run_in_executor(None, started.wait, 10)
    plus = asyncio.ensure_future(
        _post(
            jp_fetch,
            "kimi",
            "launch-argv",
            {"project_path": str(tmp_path), "encoded_path": wd},
        )
    )
    # Long enough for an unordered + launch to finish while the fork is held.
    await asyncio.wait({plus}, timeout=1)
    release.set()
    await asyncio.gather(branch, plus)
    assert state.read_pin("kimi", wd) is None


async def test_the_argv_route_resumes_without_touching_the_pin(
    jp_fetch, tmp_path, present
):
    """A resume carries the store's own resume verb and is not a new session."""
    encoded = "wd-demo"
    pinned = "session_11111111-2222-3333-4444-555555555555"
    state.write_pin("kimi", encoded, pinned)

    response = await jp_fetch(
        URL,
        "providers",
        "kimi",
        "launch-argv",
        method="POST",
        body=json.dumps(
            {
                "project_path": str(tmp_path),
                "encoded_path": encoded,
                "session_id": pinned,
            }
        ),
    )
    argv = json.loads(response.body)["argv"]
    assert argv == ["/usr/bin/kimi", "-S", pinned]
    assert state.read_pin("kimi", encoded) == pinned


async def test_the_argv_route_refuses_an_undeclared_mode(jp_fetch, tmp_path, present):
    """Same descriptor gate as the launch route - the store is never reached."""
    status, error = await error_of(
        jp_fetch,
        URL,
        "providers",
        "claude",
        "launch-argv",
        method="POST",
        body=json.dumps({"project_path": str(tmp_path), "mode": "notAMode"}),
    )
    assert (status, error) == (400, "mode_unsupported")


async def test_the_argv_route_refuses_a_project_path_that_is_not_a_directory(
    jp_fetch, tmp_path, present
):
    """A folder that does not exist yields no argv - the cwd has to be real."""
    status, error = await error_of(
        jp_fetch,
        URL,
        "providers",
        "claude",
        "launch-argv",
        method="POST",
        body=json.dumps({"project_path": str(tmp_path / "missing")}),
    )
    assert (status, error) == (400, "invalid_project_path")


async def test_the_argv_route_refuses_a_new_id_beside_a_resume(
    jp_fetch, tmp_path, present
):
    """The two ids name opposite intents, so one body may carry only one."""
    status, error = await error_of(
        jp_fetch,
        URL,
        "providers",
        "claude",
        "launch-argv",
        method="POST",
        body=json.dumps(
            {
                "project_path": str(tmp_path),
                "session_id": "11111111-2222-3333-4444-555555555555",
                "new_session_id": "22222222-3333-4444-5555-666666666666",
            }
        ),
    )
    assert (status, error) == (400, "invalid_new_session_id")


async def test_the_argv_route_answers_503_when_the_binary_is_gone(
    jp_fetch, tmp_path, uninstall
):
    """A tile can outlive the binary, and the click must say which one went."""
    uninstall("claude")
    status, error = await error_of(
        jp_fetch,
        URL,
        "providers",
        "claude",
        "launch-argv",
        method="POST",
        body=json.dumps({"project_path": str(tmp_path)}),
    )
    assert (status, error) == (503, "cli_not_found")


async def test_a_switch_writes_the_pin_on_the_route_side(
    jp_fetch, present, monkeypatch
):
    """The stores only touch mtimes on switch - the ROUTE owns the pin.

    Since DEF-101 no store writes a pin (state writes are loop-serialised,
    DEF-99), so the causal link "a switch pins its target" lives on exactly
    one route line - and this test is the only thing that reddens if that
    line is dropped, which would silently snap every switch back to recency
    on the rival's next append.
    """
    encoded = "wd-demo"
    target = "session_11111111-2222-3333-4444-555555555555"
    assert state.read_pin("kimi", encoded) is None
    store = registry.providers()["kimi"].store
    monkeypatch.setattr(
        store,
        "switch",
        # The store answers `current` from the pin as it stood BEFORE the
        # route pins - the steady state of an already-switched project - which
        # is exactly the answer the route must not repeat (DEF-102); and since
        # DEF-103 the stores return no `current` at all, so this deliberately
        # nonconforming key proves the route overwrites whatever it is handed.
        lambda encoded_path, session_id: {
            "requested": session_id,
            "current": "the-stale-pre-pin-answer",
        },
    )
    monkeypatch.setattr(
        store,
        "resolve_current",
        lambda encoded_path: state.read_pin("kimi", encoded_path),
    )
    response = await jp_fetch(
        URL,
        "providers",
        "kimi",
        "switch",
        method="POST",
        body=json.dumps({"encoded_path": encoded, "session_id": target}),
    )
    assert response.code == 200
    assert state.read_pin("kimi", encoded) == target
    # The response's `current` is re-resolved AFTER the pin lands, so a
    # pinned project's second switch no longer answers the old pin and the
    # panel no longer toasts a failure for a switch that succeeded (DEF-102).
    assert json.loads(response.body)["current"] == target


def test_the_shallowest_assistant_in_the_tree_wins(monkeypatch):
    """A terminal running one assistant that spawned another is the FIRST's.

    ``_tree_assistant`` asks every enabled provider about every pid, breadth
    first, and the shallowest match is the answer. That is the whole reason
    the candidate list is not narrowed to the provider that called: a claude
    terminal that spawned ``codex`` as a tool must answer "not yours" to the
    codex panel, or that panel reuses a terminal it does not own - which then
    resumes someone else's conversation on the next click.
    """
    tree = {10: [20], 20: []}
    monkeypatch.setattr(routes, "process_children", lambda pid: tree.get(pid, []))

    claude = registry.get("claude")
    codex = registry.get("codex")
    monkeypatch.setattr(
        type(claude.store), "owns_pid", lambda self, pid: pid == 10
    )
    monkeypatch.setattr(type(codex.store), "owns_pid", lambda self, pid: pid == 20)
    monkeypatch.setattr(
        type(claude.store), "session_id_for_pid", lambda self, pid: "outer"
    )
    monkeypatch.setattr(registry.Provider, "cli_path", lambda self: "/usr/bin/x")

    found, session_id = routes._tree_assistant(10)
    assert found is not None and found.id == "claude"
    assert session_id == "outer"


# ---------------------------- a conversation created after the pin supersedes it


async def _post(jp_fetch, provider_id, verb, body):
    return await jp_fetch(
        URL, "providers", provider_id, verb, method="POST", body=json.dumps(body)
    )


def _newest(project_dir) -> str:
    """What `claude -c` resumes: the newest transcript by file mtime."""
    return max(project_dir.glob("*.jsonl"), key=lambda p: p.stat().st_mtime).stem


async def test_a_conversation_started_after_a_late_switch_takes_the_row(
    jp_fetch, tmp_path, present, scratch_stores
):
    """New Session (+), then a row click whose switch lands after it, then the
    new conversation's first turn: the row and `claude -c` follow the new
    conversation (owner ruling 2026-10-24)."""
    old, new = new_uuid(), new_uuid()
    project_dir = write_claude_tree(scratch_stores / "claude", [{"id": old}])
    await _post(
        jp_fetch,
        "claude",
        "launch-argv",
        {"project_path": str(tmp_path), "encoded_path": CLAUDE_ENCODED},
    )
    await _post(
        jp_fetch, "claude", "switch", {"encoded_path": CLAUDE_ENCODED, "session_id": old}
    )
    assert state.read_pin("claude", CLAUDE_ENCODED) == old
    write_claude_tree(scratch_stores / "claude", [{"id": new}])

    response = await jp_fetch(URL, "providers", "claude", "sessions")
    assert json.loads(response.body)["sessions"][0]["session_id"] == new
    assert _newest(project_dir) == new


async def test_a_click_back_keeps_the_stamp_its_switch_wrote(
    jp_fetch, present, scratch_stores
):
    """Clicking the first conversation again after /clear pins it, and the
    switch's own read of the project, made under the superseded pin, leaves
    the new stamp in place for `claude -c`."""
    clicked, replacement = new_uuid(), new_uuid()
    root = scratch_stores / "claude"
    project_dir = write_claude_tree(root, [{"id": clicked}])
    switch = {"encoded_path": CLAUDE_ENCODED, "session_id": clicked}
    await _post(jp_fetch, "claude", "switch", switch)
    write_claude_tree(root, [{"id": replacement}])
    response = await _post(jp_fetch, "claude", "switch", switch)
    assert json.loads(response.body)["current"] == clicked
    # The replacement is still being written to.
    later = project_dir / f"{replacement}.jsonl"
    stamp = later.stat().st_mtime + 5
    os.utime(later, (stamp, stamp))
    assert _newest(project_dir) == clicked


def _live_terminal(root, session_id, pid, age_ms=0):
    """``sessions/<pid>.json`` as an interactive Claude terminal writes it."""
    sessions = root / claude_provider.SESSIONS_DIRNAME
    sessions.mkdir(parents=True, exist_ok=True)
    (sessions / f"{pid}.json").write_text(
        json.dumps(
            {
                "pid": pid,
                "sessionId": session_id,
                "cwd": PROJECT_PATH,
                "entrypoint": "cli",
                "updatedAt": int(time.time() * 1000) - age_ms,
            }
        ),
        encoding="utf-8",
    )


async def test_a_switch_to_a_branch_holds_while_the_source_runs_in_a_terminal(
    jp_fetch, present, scratch_stores, monkeypatch
):
    """DEF-PANE-402-BRANCH-CURRENT. Branch Session while the source runs in a
    terminal: the branch route pins the fork, the panel's switch follows, and
    the route answered `current` = source - the live terminal outranked the pin
    and released the switch's stamp - so the panel toasted a failed switch. The
    fork stays current, and keeps `claude -c`, while the busy source's terminal
    and then the fork's own terminal update their records."""
    # The live-terminal identity guard (DEF-SERV-359) asks for Claude at the pid.
    monkeypatch.setattr(claude_provider, "process_comm", lambda _pid: "claude")
    root = scratch_stores / "claude"
    source, fork = new_uuid(), new_uuid()
    project_dir = write_claude_tree(
        root, [{"id": source, "turns": 1}, {"id": fork, "turns": 1}]
    )
    _live_terminal(root, source, os.getpid())
    store = registry.get("claude").store
    # The branch route's own pin write (core/routes.py BranchHandler).
    state.write_pin(
        "claude", CLAUDE_ENCODED, fork, store.project_session_ids(CLAUDE_ENCODED)
    )

    response = await _post(
        jp_fetch, "claude", "switch", {"encoded_path": CLAUDE_ENCODED, "session_id": fork}
    )
    body = json.loads(response.body)
    assert body["current"] == body["requested"] == fork
    # The source terminal keeps appending; the switch's stamp keeps `claude -c`.
    busy = project_dir / f"{source}.jsonl"
    os.utime(busy, (time.time() + 5, time.time() + 5))
    assert _newest(project_dir) == fork
    # The fork's terminal starts; the busy source's record is the newer one.
    _live_terminal(root, fork, os.getppid(), age_ms=5000)
    response = await jp_fetch(URL, "providers", "claude", "sessions")
    assert json.loads(response.body)["sessions"][0]["session_id"] == fork


@pytest.mark.parametrize(
    "pin", ["none", "snapshot-less", "snapshot-without-live"]
)
async def test_a_switch_keeps_its_stamp_while_another_conversation_runs(
    jp_fetch, present, scratch_stores, monkeypatch, pin
):
    """DEF-SERV-403-SWITCH-STAMP. A switch to B while A runs in a terminal,
    on a row with no pin, a pin without a snapshot, or a pin whose snapshot
    lacks A: the route's own read of the project, under the old pin, released
    B's stamp, so the panel showed B while `claude -c` resumed A after its
    next turn (ACC-CLAU-100)."""
    monkeypatch.setattr(claude_provider, "process_comm", lambda _pid: "claude")
    root = scratch_stores / "claude"
    live, chosen, old = new_uuid(), new_uuid(), new_uuid()
    project_dir = write_claude_tree(
        root, [{"id": sid, "turns": 1} for sid in (live, chosen, old)]
    )
    _live_terminal(root, live, os.getpid())
    if pin == "snapshot-less":
        state.write_pin("claude", CLAUDE_ENCODED, old)
    elif pin == "snapshot-without-live":
        state.write_pin("claude", CLAUDE_ENCODED, old, [chosen, old])

    response = await _post(
        jp_fetch, "claude", "switch", {"encoded_path": CLAUDE_ENCODED, "session_id": chosen}
    )
    body = json.loads(response.body)
    assert body["current"] == body["requested"] == chosen
    lead = (project_dir / f"{chosen}.jsonl").stat().st_mtime - time.time()
    assert lead > claude_provider.SWITCH_MTIME_LEAD_S - 60
    # A's terminal writes its next turn; `claude -c` stays on B.
    busy = project_dir / f"{live}.jsonl"
    os.utime(busy, (time.time() + 5, time.time() + 5))
    assert _newest(project_dir) == chosen


async def test_a_branch_pin_yields_only_to_a_conversation_created_after_it(
    jp_fetch, present, scratch_stores
):
    wd = "wd-branch"
    root = scratch_stores / "kimi"
    parent = "session_11111111-2222-3333-4444-555555555555"
    sibling = "session_66666666-7777-8888-9999-000000000000"
    write_kimi_tree(root, wd, [{"id": parent}, {"id": sibling}])
    response = await _post(
        jp_fetch,
        "kimi",
        "branch",
        {"encoded_path": wd, "session_id": parent, "name": "analysis_1"},
    )
    child = json.loads(response.body)["session_id"]
    store = registry.get("kimi").store
    # The sibling existed at the branch, so its next turn does not take the row.
    sibling_state = root / "sessions" / wd / sibling / "state.json"
    stamp = sibling_state.stat().st_mtime + 60
    os.utime(sibling_state, (stamp, stamp))
    assert store.resolve_current(wd) == child

    new = "session_aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
    write_kimi_tree(root, wd, [{"id": parent}, {"id": sibling}, {"id": new}])
    assert store.resolve_current(wd) == new
