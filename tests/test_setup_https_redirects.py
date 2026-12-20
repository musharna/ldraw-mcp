"""Every request ldraw-mcp-setup makes stays on https, redirects included.

urlopen follows a redirect itself, so a check on the URL handed to it covers
the first hop alone. These tests drive urllib's real redirect handling: the
installed opener is a real one whose http/https handlers answer from memory
(no socket is opened) and record each URL requested.
"""

import email.message
import io
import json
import urllib.error
import urllib.request
import urllib.response
import zipfile

import pytest

from ldraw_mcp import setup_cli

API = setup_cli.IMPORTLDRAW_LATEST_API
ASSET = "https://github.com/TobyLobster/ImportLDraw/releases/download/v1/a.zip"
# Where GitHub actually serves a release asset from: a second https host.
CDN = "https://objects.githubusercontent.com/a.zip"


def _zip(members):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, data in members.items():
            zf.writestr(name, data)
    return buf.getvalue()


ADDON = _zip({"importldraw-1/__init__.py": "# addon\n"})


def _release(url):
    return json.dumps({"assets": [{"name": "a.zip", "browser_download_url": url}]})


def _serve(monkeypatch, routes):
    """Install a real opener answering `routes` ({url: (status, location, body)})."""
    seen = []

    def answer(req):
        seen.append(req.full_url)
        if req.full_url not in routes:
            raise urllib.error.URLError(f"no route for {req.full_url}")
        status, location, body = routes[req.full_url]
        msg = email.message.Message()
        if location:
            msg["Location"] = location
        resp = urllib.response.addinfourl(io.BytesIO(body), msg, req.full_url, status)
        resp.msg = "Found" if status == 302 else "OK"
        return resp

    class Https(urllib.request.HTTPSHandler):
        def https_open(self, req):
            return answer(req)

    class Http(urllib.request.HTTPHandler):
        def http_open(self, req):
            return answer(req)

    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), Https, Http)
    monkeypatch.setattr(urllib.request, "_opener", opener)
    return seen


def test_the_release_query_does_not_follow_a_redirect_to_http(
    monkeypatch, tmp_path, capsys
):
    """The release JSON names the addon that is installed into Blender: read
    over plain http, the network would choose the code that is installed."""
    # Positive control: an https -> https redirect, as GitHub's asset download
    # makes, is followed for the query and the download alike.
    seen = _serve(
        monkeypatch,
        {
            API: (302, API + "?moved", b""),
            API + "?moved": (200, None, _release(ASSET).encode()),
            ASSET: (302, CDN, b""),
            CDN: (200, None, ADDON),
        },
    )
    assert setup_cli.install_importldraw_addon([tmp_path / "ok"]) is True
    assert (tmp_path / "ok" / "io_scene_importldraw" / "__init__.py").is_file()
    assert seen == [API, API + "?moved", ASSET, CDN]
    capsys.readouterr()

    plain = "http://" + API[len("https://") :]
    seen = _serve(
        monkeypatch,
        {
            API: (302, plain, b""),
            plain: (200, None, _release(ASSET).encode()),
            ASSET: (200, None, ADDON),
        },
    )
    assert setup_cli.install_importldraw_addon([tmp_path / "case"]) is False
    assert seen == [API]
    assert not (tmp_path / "case").exists()
    lines = capsys.readouterr().out.splitlines()
    assert lines[1] == (
        f"[addon] could not query GitHub release: "
        f"<urlopen error refusing non-https URL {plain!r}>"
    )


def test_the_https_rule_holds_only_inside_setups_own_requests(monkeypatch):
    """The audit hook is process-wide, so outside a setup request it must
    leave every other http request alone."""
    seen = _serve(monkeypatch, {"http://example.invalid/": (200, None, b"ok")})

    # Positive control: outside setup's own requests, plain http is opened.
    with urllib.request.urlopen("http://example.invalid/", timeout=5) as resp:
        assert resp.read() == b"ok"
    assert seen == ["http://example.invalid/"]

    with pytest.raises(urllib.error.URLError) as caught:
        setup_cli._urlopen_https("http://example.invalid/", timeout=5)
    assert caught.value.reason == "refusing non-https URL 'http://example.invalid/'"
    assert seen == ["http://example.invalid/"]

    # The flag is reset on the way out, an exception included.
    with urllib.request.urlopen("http://example.invalid/", timeout=5) as resp:
        assert resp.read() == b"ok"
