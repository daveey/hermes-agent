"""Interactive logs describe a terminal display, not accumulated repaint bytes."""

import shlex
import sys

import pytest

from terminal_backends.process_registry import ProcessRegistry, ProcessSession
from terminal_backends.pty_screen import PtyScreen
from tests.waiting import wait_until


# Curses-style: enter alternate screen, clear, position, repaint a shorter row,
# erase to end-of-line, hide cursor and set OSC title; split CSI/OSC across reads.
CURSES_FRAME = "\x1b[?1049h\x1b[2J\x1b[HWorking...\x1b[2;1Hstale row\x1b[1;1HReady\x1b[K\x1b[2;1H\x1b[2K\x1b[?25l\x1b]2;fixture ready\x07"


def test_curses_snapshot_survives_chunks_and_rolling_log_truncation():
    registry = ProcessRegistry()
    session = ProcessSession(id="proc_screen", command="fixture", max_output_chars=12)
    session._screen = PtyScreen()
    registry._running[session.id] = session
    for char in CURSES_FRAME:
        session.append_output(char)
    result = registry.read_log(session.id)
    assert result["output"] == "Ready"
    assert result["title"] == "fixture ready"
    assert result["output_format"] == "screen"
    assert result["screen_size"] == [120, 30]
    assert result["total_lines"] == 1
    assert "\x1b" not in result["output"] and "stale" not in result["output"]


def test_alternate_screen_restores_primary_display_and_cursor():
    screen = PtyScreen()
    screen.feed("main prompt")
    for char in "\x1b[?1049h":
        screen.feed(char)
    assert screen.snapshot() == ""
    screen.feed("alternate app")
    assert screen.snapshot() == "alternate app"
    for char in "\x1b[?1049l":
        screen.feed(char)
    screen.feed("!")
    assert screen.snapshot() == "main prompt!"


def test_legacy_alternate_buffers_and_nonprivate_modes():
    screen = PtyScreen()
    screen.feed("primary\x1b[?47halt\x1b[?47l")
    assert screen.snapshot() == "primary"
    screen.feed("\x1b[?47h")
    assert screen.snapshot() == "alt"
    screen.feed("\x1b[?1047l\x1b[?47h")
    assert screen.snapshot() == ""
    screen.feed("\x1b[?47l\x1b[4h")
    assert screen.snapshot() == "primary"
    screen.feed("\x1b[4l!")
    assert screen.snapshot() == "primary!"


@pytest.mark.platforms("posix")
def test_real_pty_log_renders_curses_fixture(tmp_path, monkeypatch):
    import terminal_backends.process_registry as module

    monkeypatch.setattr(module, "worker_output_log", lambda _: None)
    monkeypatch.setattr(ProcessRegistry, "_scope_argv", lambda self, session, command, *args: ["/bin/sh", "-c", command])
    registry = ProcessRegistry()
    # Keep the interactive fixture alive until its display is observed. PTY
    # capture of a child that exits before its reader starts is a separate boundary.
    script = 'import sys; sys.stdout.write(' + repr(CURSES_FRAME) + '); sys.stdout.flush(); sys.stdin.readline()'
    command = f"{shlex.quote(sys.executable)} -c {shlex.quote(script)}"
    session = registry.spawn_local(command, cwd=str(tmp_path), use_pty=True)
    try:
        wait_until(lambda: registry.read_log(session.id)["output"] == "Ready", what="curses screen")
        assert registry.submit_stdin(session.id)["status"] != "error"
        assert session._completion_event.wait(10)
        result = registry.read_log(session.id)
        assert result["output"] == "Ready"
        assert result["output_format"] == "screen" and result["status"] == "exited"
    finally:
        registry.kill_process(session.id)
        if session._reader_thread:
            session._reader_thread.join(10)


def test_worker_pty_fallback_is_visible_in_status_and_stdin_error(tmp_path, monkeypatch):
    import terminal_backends.process_registry as module
    from tools.process_registry_stdin import stdin_unavailable_error

    monkeypatch.setattr(module, "worker_output_log", lambda _: tmp_path / "worker.log")
    monkeypatch.setattr(ProcessRegistry, "_scope_argv", lambda self, session, command, *args: ["/bin/sh", "-c", command])
    registry = ProcessRegistry()
    session = registry.spawn_local("printf 'pipe-output'", cwd=str(tmp_path), use_pty=True)
    try:
        assert session._completion_event.wait(10)
        result = registry.read_log(session.id)
        assert "fell back to pipe mode" in result["pty_note"]
        assert "worker durability" in result["pty_note"]
        assert result["output"] == "pipe-output" and "output_format" not in result
        assert "worker durability" in stdin_unavailable_error(session)
    finally:
        registry.kill_process(session.id)
        if session._reader_thread:
            session._reader_thread.join(10)
