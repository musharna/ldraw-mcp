"""Controls inside a strict-xfail test.

A strict xfail with `raises=` counts a test as the documented bug only when
the test fails with that exception. A positive control, or a step that sets
up the bug's path, is not the bug: when one breaks, the run must fail, not
xfail. `pytest.fail` raises `Failed`, which no `raises=` names, so a control
that fails through these helpers always fails the run (test_audit_leaks.py
does the same with its own `_require`).
"""

import contextlib

import pytest


def require(condition: bool, what: str) -> None:
    """A control inside a strict-xfail test: fails the run, never the xfail."""
    if not condition:
        pytest.fail(f"control failed: {what}")


@contextlib.contextmanager
def control(what: str):
    """Runs a control's calls. Anything they raise, the xfail's own exception
    type included, fails the run instead of passing for the bug."""
    try:
        yield
    except Exception as exc:  # noqa: BLE001 - every escape is a failed control
        pytest.fail(f"control failed: {what}: {exc!r}")
