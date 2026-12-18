"""`bom._read_model` decides on the file it reads, not on the one it stat()ed.

It used to call `check_model_file(path)` (an `os.stat` by name) and then
`path.read_text()` (an open by name, read to the end). Whatever is at the path
can change in between: a file that grows past the limit was read whole, and a
FIFO or a link to `/dev/zero` put in its place was opened and read without
bound. Each test here makes the change at exactly that moment, by running the
real `check_model_file` and then changing the file before `_read_model` goes on.
"""

import os

import pytest

from ldraw_mcp import bom

LINE = "1 4 0 0 0 1 0 0 0 1 0 0 0 1 3001.dat\n"


def _after_the_check(monkeypatch, change):
    """Run the real check, then `change(path)`, as another process could."""
    real = bom.check_model_file

    def check_then_change(path):
        real(path)
        change(path)

    monkeypatch.setattr(bom, "check_model_file", check_then_change)


def test_a_model_that_grows_past_the_limit_after_its_check_is_refused(
    tmp_path, monkeypatch
):
    model = tmp_path / "model.ldr"
    model.write_text(LINE)

    def grow(path):
        with open(path, "r+b") as fh:
            fh.truncate(bom.MAX_MODEL_BYTES + 1)  # sparse: no real disk used

    _after_the_check(monkeypatch, grow)

    with pytest.raises(bom.LDrawModelError) as caught:
        bom._read_model(model)
    assert str(caught.value) == (
        f"{model} is {bom.MAX_MODEL_BYTES + 1} bytes; "
        f"the limit for a model is {bom.MAX_MODEL_BYTES}"
    )


def test_a_model_that_grows_between_the_fstat_and_the_read_is_refused(
    tmp_path, monkeypatch
):
    """The later window: the opened file passed its fstat, then grew. The read
    stops one byte past the limit instead of following it."""
    model = tmp_path / "model.ldr"
    model.write_text(LINE)
    real = bom._check_model_stat
    seen = []

    def check_then_grow(info, path):
        real(info, path)
        seen.append(info.st_size)
        if len(seen) == 2:  # the second check is the fstat of the opened file
            with open(path, "r+b") as fh:
                fh.truncate(bom.MAX_MODEL_BYTES + 1)

    monkeypatch.setattr(bom, "_check_model_stat", check_then_grow)

    with pytest.raises(bom.LDrawModelError) as caught:
        bom._read_model(model)
    assert str(caught.value) == (
        f"{model} is over {bom.MAX_MODEL_BYTES} bytes; "
        f"the limit for a model is {bom.MAX_MODEL_BYTES}"
    )
    assert seen == [len(LINE), len(LINE)]


def test_a_model_unchanged_after_its_check_is_read(tmp_path, monkeypatch):
    """Positive control, through the same patched check: nothing changes, so
    the text comes back whole, byte order mark dropped, CRLF intact for the
    line splitter."""
    model = tmp_path / "model.ldr"
    model.write_bytes(b"\xef\xbb\xbf0 Name: model.ldr\r\n" + LINE.encode())
    _after_the_check(monkeypatch, lambda path: None)

    assert bom._read_model(model) == "0 Name: model.ldr\n" + LINE


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="no FIFOs on this platform")
def test_a_fifo_swapped_in_after_the_check_is_refused_without_blocking(
    tmp_path, monkeypatch
):
    """Before the fix this blocked forever in open(): a FIFO with no writer.
    Now the open does not wait, and the opened file is refused by its type."""
    model = tmp_path / "model.ldr"
    model.write_text(LINE)

    def swap_for_fifo(path):
        os.unlink(path)
        os.mkfifo(path)

    _after_the_check(monkeypatch, swap_for_fifo)

    with pytest.raises(bom.LDrawModelError) as caught:
        bom._read_model(model)
    assert str(caught.value) == f"{model} is not a regular file; refusing to read it"


@pytest.mark.skipif(not os.path.exists("/dev/zero"), reason="no /dev/zero here")
def test_a_device_linked_in_after_the_check_is_refused(tmp_path, monkeypatch):
    """Before the fix this read /dev/zero until memory ran out."""
    model = tmp_path / "model.ldr"
    model.write_text(LINE)

    def swap_for_device(path):
        os.unlink(path)
        os.symlink("/dev/zero", path)

    _after_the_check(monkeypatch, swap_for_device)

    with pytest.raises(bom.LDrawModelError) as caught:
        bom._read_model(model)
    assert str(caught.value) == f"{model} is not a regular file; refusing to read it"


def test_bill_of_materials_refuses_a_sibling_swapped_for_a_fifo(tmp_path, monkeypatch):
    """The sibling read goes through the same function, so the same swap is
    refused there, with the model's other parts never half-counted."""
    if not hasattr(os, "mkfifo"):
        pytest.skip("no FIFOs on this platform")
    (tmp_path / "main.ldr").write_text(LINE + "1 4 0 0 0 1 0 0 0 1 0 0 0 1 sub.ldr\n")
    sub = tmp_path / "sub.ldr"
    sub.write_text(LINE)
    real = bom.check_model_file

    def check_then_swap(path):
        real(path)
        if path.name == "sub.ldr":
            os.unlink(path)
            os.mkfifo(path)

    monkeypatch.setattr(bom, "check_model_file", check_then_swap)

    with pytest.raises(bom.LDrawModelError) as caught:
        bom.bill_of_materials(path=tmp_path / "main.ldr")
    assert str(caught.value) == f"{sub} is not a regular file; refusing to read it"
