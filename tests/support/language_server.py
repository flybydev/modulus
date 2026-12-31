# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
A stand-in language server speaking the protocol over stdio, for the tests of `definition`, `references` and edit errors,
with the fixtures that install it (`server`, and `servers` alone for a machine without one; conftest.py has both).
"""
import importlib
import json
import shutil
import sys

import pytest

from modulus.cli.commands.init import HOME_TEMPLATE
from modulus.core.build import load_function

# What it finds wrong: a call with another number of arguments than the function has, and any line that says BAD.
# Used by the server and by the stand-ins for the type checkers' own commands
CHECKER = '''
import pathlib, re
DEF = re.compile(r"^\\s*(?:export )?(?:def|function|func|fn|int) (\\w+)\\((.*?)\\)")
def count(arguments):
    return len([a for a in arguments.split(",") if a.strip()])
def problems(root, name, texts):
    """(line from 1, message) for a file, with `texts` in place of what's on disk."""
    texts = {**{f.relative_to(root).as_posix(): f.read_text() for f in root.rglob("*" + pathlib.Path(name).suffix)},
             **{n: t for n, t in texts.items() if t is not None}}
    takes = {}
    for text in texts.values():
        takes.update({m[1]: count(m[2]) for line in text.splitlines() if (m := DEF.match(line))})
    found = []
    for number, line in enumerate(texts.get(name, "").splitlines(), 1):
        if "BAD" in line:
            found.append((number, "that is bad"))
        if not DEF.match(line):
            found += [(number, f"{m[1]} takes {takes[m[1]]} argument(s)") for m in re.finditer(r"(\\w+)\\((.*?)\\)", line)
                      if m[1] in takes and count(m[2]) != takes[m[1]]]
    return found
'''

# Finds what plan.json lists, and logs every message it gets to log.jsonl. The plan can also make it slow or broken
SERVER = '''#!{python}
import json, pathlib, sys, time
from urllib.parse import unquote
here = pathlib.Path({folder!r})
plan = json.loads((here / "plan.json").read_text())
root = None
shown = {{}}
last = {{}}
{checker}

def receive():
    length = 0
    while line := sys.stdin.buffer.readline():
        if not line.strip():
            return json.loads(sys.stdin.buffer.read(length))
        name, value = line.split(b":", 1)
        if name.lower() == b"content-length":
            length = int(value)
    sys.exit()

def send(**message):
    body = json.dumps({{"jsonrpc": "2.0", **message}}).encode()
    sys.stdout.buffer.write(b"Content-Length: %d\\r\\n\\r\\n" % len(body) + body)
    sys.stdout.buffer.flush()

def path_of(uri):
    return pathlib.Path(unquote(uri.removeprefix("file://"))).relative_to(folder_of_root()).as_posix()

def folder_of_root():
    return pathlib.Path(unquote(root.removeprefix("file://")))

def location(uri, line):
    at = {{"start": {{"line": line - 1, "character": 0}}, "end": {{"line": line - 1, "character": 1}}}}
    return {{"uri": uri if uri.startswith("file:") else root + "/" + uri, "range": at}}

def diagnose(uri):
    found = problems(folder_of_root(), path_of(uri), shown)
    if plan.get("wrong_first", 0) > 0:
        plan["wrong_first"] -= 1
        found.append((1, "the project isn't loaded yet"))
    return [{{"range": {{"start": {{"line": line - 1, "character": 0}}, "end": {{"line": line - 1, "character": 1}}}},
              "severity": 1, "code": "x", "message": message}} for line, message in found] + [
           {{"range": {{"start": {{"line": 0, "character": 0}}, "end": {{"line": 0, "character": 1}}}},
             "severity": 2, "message": "only a warning"}}]

def push(document):
    uri, version = document["uri"], document["version"]
    given = {{}} if plan.get("unversioned") else {{"version": version}}
    if plan.get("stale") and uri in last:
        # An answer about the text before this one, which took its time
        send(method="textDocument/publishDiagnostics", params=last[uri])
        time.sleep(0.05)
    last[uri] = {{"uri": uri, "diagnostics": diagnose(uri), **given}}
    send(method="textDocument/publishDiagnostics", params=last[uri])

while True:
    message = receive()
    with open(here / "log.jsonl", "a") as log:
        log.write(json.dumps(message) + "\\n")
    method = message.get("method")
    params = message.get("params") or {{}}
    if method == "initialize":
        if plan.get("broken"):
            sys.exit("no")
        root = message["params"]["rootUri"]
        if plan.get("hangs_in") and root.endswith(plan["hangs_in"]):
            continue
        # A server that gets no answer to its own request goes no further
        for number, (asked, about) in enumerate([
                ("client/registerCapability", {{"registrations": []}}), ("window/workDoneProgress/create", {{"token": 1}}),
                ("workspace/configuration", {{"items": [{{"section": plan.get("section", "python")}}, {{}}]}})]):
            send(id=f"ask{{number}}", method=asked, params=about)
            while (answer := receive()).get("id") != f"ask{{number}}":
                pass
        assert answer["result"] == [plan.get("settings"), None]
        send(id=message["id"], result={{"capabilities": {{}}}})
    elif method == "initialized":
        send(method="window/logMessage", params={{"type": 3, "message": "Found 3 source files"}})
        send(method="experimental/serverStatus", params={{"health": "ok", "quiescent": not plan.get("loading")}})
    elif method in ("textDocument/didOpen", "textDocument/didChange"):
        document = params["textDocument"]
        shown[path_of(document["uri"])] = (params.get("contentChanges") or [document])[0]["text"]
        if plan.get("push") and not plan.get("hang") and plan.get("hang_on") != path_of(document["uri"]):
            push(document)
    elif method == "textDocument/didClose":
        shown.pop(path_of(params["textDocument"]["uri"]), None)
    elif method == "textDocument/diagnostic" and not plan.get("push"):
        while (here / "wait").exists():
            time.sleep(0.01)
        if plan.get("hang") or plan.get("hang_on") == path_of(params["textDocument"]["uri"]):
            continue
        if plan.get("dies"):
            sys.exit("no")
        send(id=message["id"], result={{"kind": "full", "items": diagnose(params["textDocument"]["uri"])}})
    elif method == "textDocument/diagnostic":
        send(id=message["id"], error={{"code": -32601, "message": "method not found"}})
    elif method == "workspace/executeCommand":
        command, arguments, _ = params["arguments"]
        name = pathlib.Path(arguments["file"]).relative_to(folder_of_root()).as_posix()
        if command == "projectInfo":
            included = name not in plan.get("not_included", [])
            body = {{"configFileName": str(folder_of_root() / "tsconfig.json") if included else "/dev/null/inferredProject1*"}}
        else:
            body = [] if command.startswith("syntactic") else [
                {{"start": {{"line": line, "offset": 1}}, "end": {{"line": line, "offset": 2}}, "text": text, "code": 2554,
                  "category": "error"}} for line, text in problems(folder_of_root(), name, shown)]
        send(id=message["id"], result={{"type": "response", "success": True, "body": body}})
    elif method == "textDocument/references":
        if plan.get("hang"):
            continue
        if plan.get("dies"):
            sys.exit("no")
        if plan.get("empty", 0) > 0:
            plan["empty"] -= 1
            send(id=message["id"], result=[])
            continue
        # Like clangd without its index, one with "only_open" knows the files that are open
        send(id=message["id"], result=[
            location(uri, line) for uri, line in json.loads((here / "plan.json").read_text())["found"]
            if not plan.get("only_open") or unquote(uri) in shown])
    elif method == "textDocument/definition":
        if plan.get("hang"):
            continue
        if plan.get("dies"):
            sys.exit("no")
        # By the place that's asked about, file:line:column with the line from 1: an answer only for exactly that one
        at = params["position"]
        place = f"{{path_of(params['textDocument']['uri'])}}:{{at['line'] + 1}}:{{at['character']}}"
        found = [location(uri, line) for uri, line in plan.get("defined", {{}}).get(place, [])]
        if plan.get("links"):
            found = [{{"targetUri": f["uri"], "targetRange": location("x", 1)["range"], "targetSelectionRange": f["range"]}}
                     for f in found]
        send(id=message["id"], result=found[0] if plan.get("single") else found)
    elif method == "textDocument/hover":
        if plan.get("hover") != "hang":
            send(id=message["id"], result={{"contents": plan["hover"]}} if "hover" in plan else None)
    elif "id" in message:
        send(id=message["id"], result=None)
'''


def write(repo, files):
    for name, text in files.items():
        (repo / name).parent.mkdir(parents=True, exist_ok=True)
        (repo / name).write_text(text)


def sent(messages, method):
    return [m["params"] for m in messages if m.get("method") == method]


@pytest.fixture
def servers(repo, tmp_path, monkeypatch):
    """The language server module, with a PATH without any language server of this machine."""
    load_function(f"{HOME_TEMPLATE}/functions/code.definition")     # puts the functions folder on sys.path
    module = importlib.import_module("code_tools.editing.language_server")
    folder = tmp_path / "bin"
    folder.mkdir()
    for program in ("git", "bash"):
        found = shutil.which(program)
        assert found
        (folder / program).symlink_to(found)
    monkeypatch.setenv("PATH", str(folder))
    module.stop_servers()
    yield module
    module.stop_servers()


@pytest.fixture
def server(servers, tmp_path):
    """Install the stand-in with a plan; `log` returns the messages it has got so far."""
    folder = tmp_path / "bin"

    def install(name="pyright-langserver", **plan):
        (folder / "plan.json").write_text(json.dumps(plan))
        (folder / name).write_text(SERVER.format(python=sys.executable, folder=str(folder), checker=CHECKER))
        (folder / name).chmod(0o755)

    def log():
        file = folder / "log.jsonl"
        return [json.loads(line) for line in file.read_text().splitlines()] if file.exists() else []
    install.log = log
    install.folder = folder
    return install
