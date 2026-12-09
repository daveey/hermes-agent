"""Bounded, incremental terminal rendering for interactive process logs.

Import pyte only when a real PTY starts so lean upgrade/parser paths still work.
The caller serializes feed/snapshot with the process session's output lock.
"""


class _ScreenBuffers:
    """Dispatch parsed events to the active DEC screen, even across split CSI."""

    def __init__(self, primary, alternate):
        self.primary = primary
        self.alternate = alternate
        self.active = primary

    def __getattr__(self, name):
        # Stream caches handlers; resolve the active buffer at event time.
        return lambda *args, **kwargs: getattr(self.active, name)(*args, **kwargs)

    def set_mode(self, *modes, **kwargs):
        if kwargs.get("private") and any(mode in (47, 1047, 1049) for mode in modes):
            if self.active is self.primary:
                if 1049 in modes:
                    self.alternate.reset()
                self.alternate.title = self.primary.title
                self.active = self.alternate
        self.active.set_mode(*modes, **kwargs)

    def reset_mode(self, *modes, **kwargs):
        self.active.reset_mode(*modes, **kwargs)
        if kwargs.get("private") and any(mode in (47, 1047, 1049) for mode in modes):
            self.primary.title = self.active.title
            self.active = self.primary
            if 1047 in modes:
                self.alternate.reset()


class PtyScreen:
    """Keep the current 120x30 display, not an ever-growing scrollback."""

    def __init__(self, columns: int = 120, lines: int = 30):
        import pyte  # health: allow PLC0415 -- lean upgrade/parser paths must boot before the new PTY dependency is installed

        self._buffers = _ScreenBuffers(pyte.Screen(columns, lines), pyte.Screen(columns, lines))
        self.stream = pyte.Stream(self._buffers)

    @property
    def screen(self):
        return self._buffers.active

    def feed(self, text: str) -> None:
        self.stream.feed(text)

    def snapshot(self) -> str:
        return "\n".join(line.rstrip() for line in self.screen.display).rstrip("\n")
