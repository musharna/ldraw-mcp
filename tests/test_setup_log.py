"""`setup_cli._log` flushes each line as it is printed.

Three mutants survived the nightly run (#40): `flush=True` became `None`,
`False` or was dropped. pytest's `capsys` reads what was written, and a written
line reads the same whether it was flushed or not, so no test could see it.
It matters because each line announces a step that may then block for minutes
(a 120 s download): through a pipe, stdout is block-buffered, and an unflushed
"downloading ..." would only appear after the download it announces.

The double below records every call the print makes on it, in order.
"""

import sys

from ldraw_mcp import setup_cli


class _Stdout:
    def __init__(self):
        self.events = []

    def write(self, s):
        self.events.append(("write", s))
        return len(s)

    def flush(self):
        self.events.append(("flush",))


def test_each_line_is_written_then_flushed_before_the_next(monkeypatch):
    out = _Stdout()
    monkeypatch.setattr(sys, "stdout", out)

    setup_cli._log("[ldraw] downloading x ...")
    setup_cli._log("")

    assert out.events == [
        ("write", "[ldraw] downloading x ..."),
        ("write", "\n"),
        ("flush",),
        ("write", ""),
        ("write", "\n"),
        ("flush",),
    ]
