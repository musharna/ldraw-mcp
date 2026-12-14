"""`render._read_report`: the one report line blender_script.py prints, parsed.

Two mutants survived the nightly run (#40): the "more than one report" check
became "more than two", and its message became `None`. No test gave it exactly
two report lines, and none read what the refusal says.

Two reports mean the script ran its import twice or two scripts wrote to one
pipe: either way, which one describes the picture is unknown.
"""

import pytest

from ldraw_mcp import render

LINE = 'LDRAW_MCP_REPORT {"missing": ["3001.dat"], "refused": []}'


def test_one_report_among_other_output_is_parsed_whole():
    out = f"Blender 4.5\nRead prefs\n{LINE}\nRENDERED /tmp/view_0.png\n"
    assert render._read_report(out) == {"missing": ["3001.dat"], "refused": []}


def test_no_report_is_none_and_the_prefix_must_start_the_line():
    assert render._read_report("") is None
    assert render._read_report("Blender 4.5\nRENDERED /tmp/view_0.png\n") is None
    assert render._read_report("  " + LINE + "\n") is None
    # Control: the same line at the start of a line is read.
    assert render._read_report(LINE + "\n") == {"missing": ["3001.dat"], "refused": []}


@pytest.mark.parametrize("n", [2, 3])
def test_more_than_one_report_is_refused_by_count_and_one_is_not(n):
    with pytest.raises(render.LDrawRenderError) as info:
        render._read_report("\n".join([LINE] * n))
    assert str(info.value) == f"blender reported {n} times; expected once"
    # Positive control in the same test: one report is read.
    assert render._read_report(LINE) == {"missing": ["3001.dat"], "refused": []}


OUT_OF_STEP = "blender_script.py and render.py are out of step"


@pytest.mark.parametrize(
    "body",
    [
        "[]",  # not an object: was a masked TypeError
        '{"missing": []}',  # no "refused": was read as "nothing refused"
        '{"refused": []}',  # no "missing": was a masked KeyError
        '{"missing": [], "refused": [], "extra": []}',  # a key render.py ignores
        '{"missing": "3001.dat", "refused": []}',  # was listed letter by letter
        '{"missing": [], "refused": null}',  # was read as "nothing refused"
        '{"missing": [3001], "refused": []}',  # a name that is not a string
        '{"missing": [], "refused": [{"why": "x"}]}',  # a message that is not one
    ],
)
def test_a_report_of_any_other_shape_is_refused_with_the_line(body):
    """Fail-loud audit 2026-12-14: the report was read with `.get(...) or []`
    and `report["missing"]`, so each of these passed, garbled the warning or
    reached the MCP caller only as `Error executing tool`. Each case breaks
    exactly one part of the shape check."""
    line = "LDRAW_MCP_REPORT " + body
    with pytest.raises(render.LDrawRenderError) as info:
        render._read_report("Blender 4.5\n" + line + "\n")
    assert str(info.value) == (
        'blender\'s report is not {"missing": [names], "refused": [messages]}: '
        f"{line!r}; {OUT_OF_STEP}"
    )
    # Positive control in the same test: the shape the script prints is read.
    assert render._read_report(LINE) == {"missing": ["3001.dat"], "refused": []}


def test_a_report_that_is_not_json_is_refused_with_the_parse_error_and_the_line():
    """It reached the caller as a bare `Expecting value: line 1 column 29
    (char 28)`, naming neither Blender nor the report."""
    line = 'LDRAW_MCP_REPORT {"missing": [], "refused": [}'
    with pytest.raises(render.LDrawRenderError) as info:
        render._read_report(line)
    assert str(info.value) == (
        "blender's report is not JSON (Expecting value: line 1 column 29 "
        f"(char 28)): {line!r}; {OUT_OF_STEP}"
    )
    assert isinstance(info.value.__cause__, ValueError)
    # A report line is model data, so a long one is cut, not echoed whole.
    long_line = "LDRAW_MCP_REPORT " + "x" * 5000
    with pytest.raises(render.LDrawRenderError) as info:
        render._read_report(long_line)
    assert repr(long_line[:300]) in str(info.value)
    assert repr(long_line[:301]) not in str(info.value)
    # Positive control: a well-formed report with names is read whole.
    both = 'LDRAW_MCP_REPORT {"missing": ["a.dat"], "refused": ["no"]}'
    assert render._read_report(both) == {"missing": ["a.dat"], "refused": ["no"]}
