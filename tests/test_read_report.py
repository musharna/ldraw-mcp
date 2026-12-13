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
