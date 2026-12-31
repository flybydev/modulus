# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""The editor's HTTP side: what each route answers and writes, and what it refuses."""
import http.client
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from modulus.cli.commands.example import create_example
from modulus.editor import server as editor_server

RESEARCH = "/api/doc?kind=flow&name=research"


@pytest.fixture
def request_editor(tmp_path):
    """Send one request to an editor of the example project in tmp_path; returns (status, JSON or text)."""
    create_example(str(tmp_path))
    server = editor_server.serve(tmp_path, 0)
    threading.Thread(target=server.serve_forever, daemon=True).start()

    def request(method, path, body=None, **headers):
        connection = http.client.HTTPConnection("127.0.0.1", server.server_address[1], timeout=30)
        data = body if isinstance(body, bytes) or body is None else json.dumps(body).encode()
        connection.request(method, path, data, {name.replace("_", "-"): value for name, value in headers.items()})
        response = connection.getresponse()
        text = response.read().decode()
        connection.close()
        return response.status, json.loads(text) if response.headers["Content-Type"].startswith("application/json") else text

    yield request
    server.shutdown()
    server.server_close()


def test_the_page_and_its_library_are_served(request_editor, tmp_path):
    status, page = request_editor("GET", "/")
    assert status == 200 and "<html" in page
    assert request_editor("GET", "/library.js")[0] == 200
    assert [flow["name"] for flow in request_editor("GET", "/api/project")[1]["flows"]] == ["app", "research"]
    assert request_editor("GET", "/api/mtimes")[1]["flows/app.toml"] == (tmp_path / "flows/app.toml").stat().st_mtime
    assert request_editor("GET", "/api/running") == (200, [])
    assert request_editor("POST", "/api/apply", {}) == (200, {"results": []})


def test_a_file_is_previewed_saved_and_kept_when_it_changed_meanwhile(request_editor, tmp_path):
    file = tmp_path / "flows/research.toml"
    before = file.read_text()
    doc = request_editor("GET", RESEARCH)[1]
    doc["blocks"][0]["values"]["description"] = "Edited"
    sent = {key: doc[key] for key in ("kind", "name", "blocks", "mtime")}

    status, preview = request_editor("POST", "/api/preview", sent)
    assert status == 200 and 'description = "Edited"' in preview["text"] and preview["issues"] == []
    assert file.read_text() == before

    assert request_editor("POST", "/api/save", sent | {"mtime": 1}) == (409, {"conflict": True})
    assert file.read_text() == before
    status, saved = request_editor("POST", "/api/save", sent)
    assert status == 200 and file.read_text() == saved["text"] == preview["text"]
    assert request_editor("POST", "/api/save", sent | {"mtime": 1, "force": True})[0] == 200


def test_files_are_created_renamed_laid_out_and_deleted(request_editor, tmp_path):
    named = {"kind": "agent", "name": "writer"}
    assert request_editor("POST", "/api/create", named)[1]["file"] == "agents/writer.toml"
    status, refused = request_editor("POST", "/api/create", named)
    assert status == 409 and "already" in refused["error"]
    assert request_editor("PUT", "/api/layout", named | {"layout": {"agent": [1, 2]}}) == (200, {"ok": True})
    assert request_editor("GET", "/api/doc?kind=agent&name=writer")[1]["layout"] == {"agent": [1, 2]}

    rename = {"kind": "agent", "from": "writer", "to": "author"}
    assert request_editor("POST", "/api/rename", rename) == (200, {"ok": True})
    status, refused = request_editor("POST", "/api/rename", rename | {"from": "author", "to": "analyst"})
    assert status == 409 and "already" in refused["error"]
    assert request_editor("GET", "/api/doc?kind=agent&name=author")[1]["layout"] == {"agent": [1, 2]}
    assert request_editor("POST", "/api/delete", {"kind": "agent", "name": "author"}) == (200, {"ok": True})
    assert not (tmp_path / "agents/author.toml").exists()


def test_a_prompt_is_read_written_and_kept_when_it_changed_meanwhile(request_editor, tmp_path):
    path = "prompts/analyst.prompt"
    read = request_editor("GET", f"/api/file?path={path}")[1]
    assert read["text"] == (tmp_path / path).read_text()
    assert request_editor("POST", "/api/file", {"path": path, "text": "new", "mtime": 1}) == (409, {"conflict": True})
    assert (tmp_path / path).read_text() == read["text"]
    assert request_editor("POST", "/api/file", {"path": path, "text": "new", "mtime": read["mtime"]})[1]["text"] == "new"
    assert (tmp_path / path).read_text() == "new"


def test_what_the_editor_refuses(request_editor):
    bad_file = (400, {"error": "bad file"})
    not_written = (400, {"error": "That file can't be written here"})
    bad_length = (400, {"error": "invalid Content-Length"})
    wrong = []
    for (method, path, body, headers), expected in (
        (("GET", "/api/doc?kind=flow&name=../x", None, {}), bad_file),
        (("GET", "/api/file?path=modulus.toml", None, {}), (400, {"error": "That file can't be opened here"})),
        (("GET", "/../server.py", None, {}), (404, "not found")),
        (("POST", "/api/save", {"kind": "tool", "name": "x"}, {}), bad_file),
        (("POST", "/api/delete", {"kind": "agent", "name": "../x"}, {}), bad_file),
        (("POST", "/api/rename", {"kind": "agent", "from": "../x", "to": "y"}, {}), bad_file),
        (("PUT", "/api/layout", {"kind": "agent", "name": ""}, {}), bad_file),
        (("POST", "/api/file", {"path": "../x", "text": ""}, {}), not_written),
        (("POST", "/api/file", {"path": "prompts/x", "text": "x" * 1_000_001}, {}), not_written),
        (("POST", "/api/nothing", {}, {}), (404, "not found")),
        (("PUT", "/api/nothing", {}, {}), (404, "not found")),
        (("POST", "/api/save", b"{not-json", {}), (400, {"error": "invalid JSON body"})),
        (("POST", "/api/save", [], {}), (400, {"error": "JSON body must be an object"})),
        (("POST", "/api/save", b"", {"Content_Length": "abc"}), bad_length),
        (("POST", "/api/save", b"", {"Content_Length": "-1"}), bad_length),
        (("POST", "/api/save", b"", {"Content_Length": str(20 * 1024 * 1024)}), (413, {"error": "request body too large"})),
    ):
        if (got := request_editor(method, path, body, **headers)) != expected:
            wrong.append((method, path, got))
    # Another site's name that points at this machine (DNS rebinding), whatever it asks for
    for method, path in (("GET", "/api/project"), ("POST", "/api/apply"), ("PUT", "/api/layout")):
        status, said = request_editor(method, path, {}, Host="attacker.example")
        if status != 403 or "forbidden" not in said:
            wrong.append((method, path, status))
    assert not wrong


def test_a_test_needs_a_running_deployment_that_takes_it(request_editor, monkeypatch):
    """What a working one answers is tested with a real deployment, in tests/core/serving/test_live.py."""
    status, said = request_editor("POST", "/api/test", {"kind": "agent", "name": "analyst", "message": "hi"})
    assert status == 409 and "Nothing is running" in said["error"]

    class Older(BaseHTTPRequestHandler):
        def do_POST(self):
            self.send_error(404)

        def log_message(self, format, *args):
            pass

    older = ThreadingHTTPServer(("127.0.0.1", 0), Older)
    threading.Thread(target=older.serve_forever, daemon=True).start()
    running = [{"deployment": "app", "port": older.server_address[1], "token": "t"}]
    monkeypatch.setattr(editor_server, "running_deployments", lambda root: running)
    status, said = request_editor("POST", "/api/test", {})
    assert status == 502 and "refused the test (HTTP 404)" in said["error"]
    older.shutdown()
    older.server_close()
    status, said = request_editor("POST", "/api/test", {})
    assert status == 502 and "Couldn't reach modulus run" in said["error"]
