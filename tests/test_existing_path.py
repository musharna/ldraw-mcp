"""server._existing_path: the caller's model path, expanded, or a refusal naming it.

Mutation sweep of ``ldraw_mcp.server`` (issue #40): 5 of 15 mutants survived.
The only test that reached the refusal matched a fragment of it (``"too long"
in``, ``"~nonexistentuser123" in``) with a path shorter than the 200-character
cut, so the cut could move, ``strerror`` could be read off ``None`` or under a
misspelt name (both fall back to ``str(exc)``, which still contains "too
long"), and ``or`` could become ``and``. Every refusal here is compared whole,
beside a path that is accepted.

``Path.exists`` raises ``OSError`` for a name the filesystem rejects on Python
3.11-3.13 and returns False on 3.14, so the ``strerror`` branch is driven twice:
by the real filesystem where it raises, and by an ``exists`` that raises a
chosen ``OSError`` for one path only, which holds on every Python.
"""

import errno
import os
from pathlib import Path

import pytest

from ldraw_mcp import server


def _model(home: Path) -> Path:
    model = home / "model.ldr"
    model.write_text("0 model\n")
    return model


def test_an_existing_model_comes_back_expanded_and_a_missing_one_is_refused_by_its_expanded_name(
    monkeypatch, tmp_path
):
    monkeypatch.setenv("HOME", str(tmp_path))
    model = _model(tmp_path)

    assert server._existing_path("~/model.ldr") == model
    assert server._existing_path(str(model)) == model

    with pytest.raises(FileNotFoundError) as refused:
        server._existing_path("~/gone.ldr")
    assert str(refused.value) == f"no such LDraw file: {tmp_path / 'gone.ldr'}"


def test_an_unknown_user_is_refused_with_the_first_200_characters_of_the_path(
    monkeypatch, tmp_path
):
    monkeypatch.setenv("HOME", str(tmp_path))
    model = _model(tmp_path)
    assert server._existing_path("~/model.ldr") == model

    path = "~nosuchuser" + "x" * 300 + "/model.ldr"
    with pytest.raises(ValueError) as refused:
        server._existing_path(path)

    cause = refused.value.__cause__
    assert type(cause) is RuntimeError  # expanduser's own refusal, chained
    assert str(cause)  # the reason that follows the colon is not empty
    assert getattr(cause, "strerror", None) is None
    assert str(refused.value) == f"unusable LDraw path {path[:200]!r}: {cause}"
    # The cut is exactly 200 characters: one more is a different message.
    assert repr(path[:200]) != repr(path[:201])


def test_an_oserror_from_exists_is_refused_with_its_strerror(monkeypatch, tmp_path):
    model = _model(tmp_path)
    rejected = tmp_path / ("b" * 250 + ".ldr")
    no_strerror = tmp_path / "plain.ldr"
    real_exists = Path.exists

    def exists(self, *args, **kwargs):
        if self == rejected:
            raise OSError(errno.EACCES, "Permission denied", str(self))
        if self == no_strerror:
            raise OSError("the disk went away")
        return real_exists(self, *args, **kwargs)

    monkeypatch.setattr(Path, "exists", exists)

    assert server._existing_path(str(model)) == model

    with pytest.raises(ValueError) as refused:
        server._existing_path(str(rejected))
    assert type(refused.value.__cause__) is PermissionError  # OSError(EACCES, ...)
    assert len(str(rejected)) > 200
    # strerror alone, not "[Errno 13] Permission denied: '<path>'"
    assert str(refused.value) == (
        f"unusable LDraw path {str(rejected)[:200]!r}: Permission denied"
    )

    with pytest.raises(ValueError) as refused:
        server._existing_path(str(no_strerror))
    assert str(refused.value) == (
        f"unusable LDraw path {str(no_strerror)!r}: the disk went away"
    )


def test_a_name_the_real_filesystem_rejects_is_refused(tmp_path):
    model = _model(tmp_path)
    assert server._existing_path(str(model)) == model

    path = str(tmp_path / ("A" * 5000))
    try:
        os.stat(path)
    except OSError as exc:
        reason = exc
    assert reason.errno == errno.ENAMETOOLONG

    try:
        Path(path).exists()
        raises = False
    except OSError:
        raises = True

    if raises:  # Python 3.11-3.13
        with pytest.raises(ValueError) as refused:
            server._existing_path(path)
        assert str(refused.value) == (
            f"unusable LDraw path {path[:200]!r}: {reason.strerror}"
        )
    else:  # Python 3.14: exists() answers False for a name it cannot stat
        with pytest.raises(FileNotFoundError) as refused:
            server._existing_path(path)
        assert str(refused.value) == f"no such LDraw file: {path}"
