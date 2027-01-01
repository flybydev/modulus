# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""web_fetch and web_search."""
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from modulus.core.resources.human import asking
from tests.support.tool_parts import code


@pytest.fixture
def site():
    """site(html) serves that page on this machine, whatever is asked for, and gives its address."""
    servers = []

    def serve(html: bytes) -> str:
        class Page(BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.end_headers()
                self.wfile.write(html)

            def log_message(self, *args):
                pass
        servers.append(HTTPServer(("127.0.0.1", 0), Page))
        threading.Thread(target=servers[-1].serve_forever, daemon=True).start()
        return f"http://127.0.0.1:{servers[-1].server_port}"
    yield serve
    for server in servers:
        server.shutdown()


def test_web_fetch_reads_a_page_as_text_and_asks_once_per_site(repo, monkeypatch, site):
    url = site(b"<html><head><title>x</title><script>steal()</script></head><body><nav>menu</nav>"
               b"<h1>Release notes</h1><p>Version 2 adds <a href='https://example.com/x'>streaming</a>.</p>"
               b"<ul><li>one</li><li>two</li></ul></body></html>") + "/notes"
    fetch = code("web_fetch")
    # This machine isn't the public web
    with pytest.raises(ValueError, match="private network"):
        with asking(lambda q, c: "yes"):
            fetch(url)
    monkeypatch.setitem(fetch.__globals__, "_public_host", lambda host: None)
    asked = []
    with asking(lambda question, choices: asked.append(question) or "yes"):
        text = fetch(url)
        fetch(url)
    assert len(asked) == 1 and "127.0.0.1" in asked[0]
    assert "Title: x" in text and "# Release notes" in text and "streaming (https://example.com/x)" in text and "- one" in text
    assert "steal" not in text and "menu" not in text
    with pytest.raises(ValueError, match="give a full"):
        fetch("file:///etc/passwd")
    code("approved_keys").clear()
    with pytest.raises(ValueError, match="needs a person's OK"):
        fetch(url)


def test_web_search_parses_results_and_asks_once_per_host(repo, monkeypatch, site):
    url = site(
        b'<html><body>'
        b'<div class="result"><a class="result__a" href="//duckduckgo.com/l/?uddg=https%3A%2F%2Fdocs.example.com%2Fguide">Modulus Guide</a>'
        b'<a class="result__snippet">Declarative LLM apps in TOML.</a></div>'
        b'<div class="result"><a class="result__a" href="https://example.org/changelog">Changelog</a>'
        b'<div class="result__snippet">Release notes for 1.0.</div></div>'
        b'</body></html>') + "/html/"
    search = code("web_search")
    monkeypatch.setitem(search.__globals__, "project_var", {"WEB_SEARCH_URL": url}.get)
    with pytest.raises(ValueError, match="private network"):
        search("modulus")
    monkeypatch.setitem(search.__globals__, "_public_host", lambda host: None)
    code("approved_keys").clear()
    asked = []
    with asking(lambda question, choices: asked.append(question) or "yes"):
        out = search("modulus toml", limit=5)
        search("modulus toml", limit=1)
    assert len(asked) == 1 and "127.0.0.1" in asked[0]
    assert "1. Modulus Guide" in out and "https://docs.example.com/guide" in out
    assert "Declarative LLM apps in TOML." in out
    assert "2. Changelog" in out and "https://example.org/changelog" in out
    with pytest.raises(ValueError, match="give a search query"):
        search("   ")


def test_web_search_reports_blocked_captcha_page(repo, monkeypatch, site):
    url = site(b'<html><body><div class="anomaly-modal">Please complete the CAPTCHA</div></body></html>') + "/html/"
    search = code("web_search")
    monkeypatch.setitem(search.__globals__, "project_var", {"WEB_SEARCH_URL": url, "WEB_SEARCH": "allow"}.get)
    monkeypatch.setitem(search.__globals__, "_public_host", lambda host: None)
    with pytest.raises(ValueError, match="blocked"):
        search("modulus")
