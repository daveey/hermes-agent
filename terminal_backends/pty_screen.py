"""Bounded, incremental terminal rendering for interactive process logs.

Import pyte only when a real PTY starts so lean upgrade/parser paths still work.
The caller serializes feed/snapshot with the process session's output lock.
"""


class PtyScreen:
    """Keep the current 120x30 display, not an ever-growing scrollback."""

    def __init__(self, columns: int = 120, lines: int = 30):
        import pyte  # health: allow PLC0415 -- lean upgrade/parser paths must boot before the new PTY dependency is installed

        self.screen = pyte.Screen(columns, lines)
        self.stream = pyte.Stream(self.screen)

    def feed(self, text: str) -> None:
        self.stream.feed(text)

    def snapshot(self) -> str:
        return "\n".join(line.rstrip() for line in self.screen.display).rstrip("\n")
