# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""web_fetch and web_search."""
import pytest

from modulus.core.resources.human import asking
from tests.support.tool_parts import code


def test_web_fetch_reads_a_page_as_text_and_asks_once_per_site(repo, monkeypatch):
    import http.server
    import threading

    class Page(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            body = (b"<html><head><title>x</title><script>steal()</script></head><body><nav>menu</nav>"
                    b"<h1>Release notes</h1><p>Version 2 adds <a href='https://example.com/x'>streaming</a>.</p>"
                    b"<ul><li>one</li><li>two</li></ul></body></html>")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = http.server.HTTPServer(("127.0.0.1", 0), Page)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{server.server_port}/notes"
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
    code("_approved").clear()
    with pytest.raises(ValueError, match="needs a person's OK"):
        fetch(url)
    server.shutdown()


def test_web_search_parses_results_and_asks_once_per_host(repo, monkeypatch):
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer

    from modulus.core.resources.human import asking

    html = (
        b'<html><body>'
        b'<div class="result"><a class="result__a" href="//duckduckgo.com/l/?uddg=https%3A%2F%2Fdocs.example.com%2Fguide">Modulus Guide</a>'
        b'<a class="result__snippet">Declarative LLM apps in TOML.</a></div>'
        b'<div class="result"><a class="result__a" href="https://example.org/changelog">Changelog</a>'
        b'<div class="result__snippet">Release notes for 1.0.</div></div>'
        b'</body></html>'
    )

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(html)

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{server.server_port}/html/"
    search_fn = code("web_search")
    monkeypatch.setitem(search_fn.__globals__, "_var", lambda k: url if k == "WEB_SEARCH_URL" else None)
    with pytest.raises(ValueError, match="private network"):
        search_fn("modulus")
    monkeypatch.setitem(search_fn.__globals__, "_public_host", lambda host: None)
    code("_approved").clear()
    asked = []
    with asking(lambda q, c: (asked.append(q), "yes")[1]):
        out = search_fn("modulus toml", limit=5)
        search_fn("modulus toml", limit=1)
    assert len(asked) == 1 and "127.0.0.1" in asked[0]
    assert "1. Modulus Guide" in out and "https://docs.example.com/guide" in out
    assert "Declarative LLM apps in TOML." in out
    assert "2. Changelog" in out and "https://example.org/changelog" in out
    with pytest.raises(ValueError, match="give a search query"):
        search_fn("   ")
    server.shutdown()


def test_web_search_reports_blocked_captcha_page(repo, monkeypatch):
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer

    body = b'<html><body><div class="anomaly-modal">Please complete the CAPTCHA</div></body></html>'

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{server.server_port}/html/"
    search_fn = code("web_search")
    monkeypatch.setitem(search_fn.__globals__, "_var",
                        lambda k: url if k == "WEB_SEARCH_URL" else ("allow" if k == "WEB_SEARCH" else None))
    monkeypatch.setitem(search_fn.__globals__, "_public_host", lambda host: None)
    try:
        with pytest.raises(ValueError, match="blocked"):
            search_fn("modulus")
    finally:
        server.shutdown()
