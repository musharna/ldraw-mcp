"""`setup_cli._find_addon_asset_url`: the request it sends and the URL it returns.

18 of its 48 mutants survived the nightly run (#40). Its one test served each
release through a fake `urlopen` that recorded nothing, and every release it
served had a zip asset or a refused URL. So no test saw the request's `Accept`
header or its `timeout`, a release with no `assets` key, an asset with no
`name`, the fallback to `zipball_url` returning a URL, or the line a refusal
logs.

Every network call here goes to a spy that records the request and serves the
release from memory: nothing leaves the process.
"""

import io
import json

from ldraw_mcp import setup_cli

API = "https://api.github.com/repos/TobyLobster/ImportLDraw/releases/latest"
DOWNLOAD = "https://github.com/TobyLobster/ImportLDraw/releases/download/v1.2.1/"
ASSET = DOWNLOAD + "importldraw1.2.1.zip"
ZIPBALL = "https://api.github.com/repos/TobyLobster/ImportLDraw/zipball/v1.2.1"


def _serve(monkeypatch, release):
    """Serve `release` as the API's JSON body; return the list of calls made."""
    calls = []

    def fake_urlopen(req, *args, **kwargs):
        calls.append((req, args, kwargs))
        return io.BytesIO(json.dumps(release).encode())

    monkeypatch.setattr(setup_cli.urllib.request, "urlopen", fake_urlopen)
    return calls


def _asset(name, url):
    return {"name": name, "browser_download_url": url}


def test_the_query_is_one_get_with_githubs_media_type_and_a_60s_timeout(monkeypatch):
    calls = _serve(monkeypatch, {"assets": [_asset("importldraw1.2.1.zip", ASSET)]})
    assert setup_cli._find_addon_asset_url() == ASSET

    assert len(calls) == 1
    req, args, kwargs = calls[0]
    assert (req.full_url, req.get_method(), req.data) == (API, "GET", None)
    # Every header this code sets, compared whole. urllib adds Host,
    # User-Agent and Connection only when it sends, which the spy never does.
    assert req.header_items() == [("Accept", "application/vnd.github+json")]
    # Finite: with timeout=None a stalled API would hang the setup for good.
    assert (args, kwargs) == ((), {"timeout": 60})


def test_with_no_zip_asset_the_source_zipball_is_returned(monkeypatch):
    notes = _asset("notes.txt", DOWNLOAD + "notes.txt")
    _serve(monkeypatch, {"assets": [notes], "zipball_url": ZIPBALL})
    assert setup_cli._find_addon_asset_url() == ZIPBALL

    # No `assets` key at all reads as no assets, not as a crash.
    _serve(monkeypatch, {"zipball_url": ZIPBALL})
    assert setup_cli._find_addon_asset_url() == ZIPBALL

    # Neither a zip asset nor a zipball: there is nothing to download.
    _serve(monkeypatch, {"assets": [notes]})
    assert setup_cli._find_addon_asset_url() is None


def test_the_first_zip_asset_wins_and_an_asset_with_no_name_is_passed_over(
    monkeypatch,
):
    _serve(
        monkeypatch,
        {
            "assets": [
                {"browser_download_url": DOWNLOAD + "unnamed"},  # no `name`
                _asset("notes.txt", DOWNLOAD + "notes.txt"),
                _asset("importldraw1.2.1.zip", ASSET),
                _asset("docs.zip", DOWNLOAD + "docs.zip"),
            ],
            "zipball_url": ZIPBALL,
        },
    )
    assert setup_cli._find_addon_asset_url() == ASSET


def test_a_refused_url_is_logged_by_value_and_an_accepted_one_logs_nothing(
    monkeypatch, capsys
):
    _serve(monkeypatch, {"assets": [_asset("importldraw1.2.1.zip", ASSET)]})
    assert setup_cli._find_addon_asset_url() == ASSET
    assert capsys.readouterr().out == ""

    _serve(monkeypatch, {"assets": [_asset("a.zip", "http://github.com/a.zip")]})
    assert setup_cli._find_addon_asset_url() is None
    assert capsys.readouterr().out == (
        "[addon] refusing non-https asset URL from the release API: "
        "'http://github.com/a.zip'\n"
    )

    # The zipball fallback is held to the same rule.
    _serve(monkeypatch, {"assets": [], "zipball_url": "ftp://example.org/src.zip"})
    assert setup_cli._find_addon_asset_url() is None
    assert capsys.readouterr().out == (
        "[addon] refusing non-https asset URL from the release API: "
        "'ftp://example.org/src.zip'\n"
    )
