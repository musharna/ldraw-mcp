"""`bom._Model.__init__`: the 32 MiB cap on model text given inline.

`_read_model` caps a model read from disk (tests/test_read_model.py); inline
text, which an MCP client sends as the `ldr` argument, is capped here instead,
by its UTF-8 size. No test sent inline text near the cap, so the cap refusing
text of exactly the limit, and its message becoming `None`, both survived the
nightly run (#40). The text at and past the limit is one part line and then
one line of spaces, which the splitter reads as blank.
"""

import pytest

from ldraw_mcp import bom

LIMIT = 32 * 1024 * 1024  # 33554432, SECURITY.md: "a model over 32 MiB ... is refused"
HEAD = "1 4 0 0 0 1 0 0 0 1 0 0 0 1 3001.dat\n"
REFUSAL = "model text exceeds the 33554432-byte limit for a model"


def _refused(text):
    with pytest.raises(bom.LDrawModelError) as caught:
        bom.bill_of_materials(text=text)
    return str(caught.value)


def test_inline_text_of_exactly_32_mib_is_counted_and_one_byte_more_is_refused():
    assert bom.MAX_MODEL_BYTES == LIMIT

    at_limit = HEAD + " " * (LIMIT - len(HEAD))
    assert len(at_limit.encode("utf-8")) == LIMIT
    result = bom.bill_of_materials(text=at_limit)
    assert (result["total_parts"], result["model"]) == (1, "inline.ldr")

    assert _refused(at_limit + " ") == REFUSAL


def test_the_cap_counts_utf8_bytes_not_characters():
    # 2 bytes per `é`: half the limit in characters, one byte over it in bytes
    over = HEAD + "0 " + "é" * ((LIMIT - len(HEAD) - 2) // 2) + "  "
    assert len(over) < LIMIT // 2 + 64
    assert len(over.encode("utf-8")) == LIMIT + 1
    assert _refused(over) == REFUSAL

    # the same characters, one byte under: counted
    under = over[:-2]
    assert len(under.encode("utf-8")) == LIMIT - 1
    assert bom.bill_of_materials(text=under)["total_parts"] == 1
