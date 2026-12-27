# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
The first-party discord pack (nodes/discord): slash commands, a message command and buttons over
Discord's HTTP interactions (the discord.interactions source), and a thread per run for progress,
questions and the answer (the discord.thread sink). Installed from the repository's nodes/ registry.
Discord is a local stand-in (requests are recorded; interactions are signed with a key made here).
"""
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
from typer.testing import CliRunner

from modulus.cli.main import app
from modulus.core.build import build_flows
from modulus.core.project import load_project
from modulus.core.resources.deployment import Deployment
from modulus.core.runs import RunStore
from tests.fakes import ScriptedLLM, tool_call

REPO_NODES = Path(__file__).resolve().parent.parent / "nodes"


class FakeDiscord:
    """
    Records REST calls; messages get increasing ids, and a thread made from a message shares its id.
    Faults for posting in a channel: `post_delay` seconds before answering, `fail_posts` answers of
    502 before working again, and `refuse_posts` (status, message) for every post.
    """

    def __init__(self):
        self.calls: list[tuple[str, str, dict | None, dict]] = []
        self.messages: dict[str, list[dict]] = {}
        self.followups: list[dict] = []
        self.next_id = 1000
        self.post_delay = 0.0
        self.fail_posts = 0
        self.refuse_posts: tuple[int, str] | None = None
        self.lock = threading.Lock()
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def _reply(self, status, body):
                data = json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def _handle(self, method):
                length = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(length)) if length else None
                headers = {k.lower(): v for k, v in self.headers.items()}
                if method == "POST" and self.path.split("?")[0].endswith("/messages") and fake.post_delay:
                    time.sleep(fake.post_delay)
                with fake.lock:
                    fake.calls.append((method, self.path, body, headers))
                    status, reply = fake.route(method, self.path, body)
                self._reply(status, reply)

            def do_GET(self):
                self._handle("GET")

            def do_POST(self):
                self._handle("POST")

            def do_PUT(self):
                self._handle("PUT")

            def do_PATCH(self):
                self._handle("PATCH")

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_port}/api/v10"

    def route(self, method, path, body):
        parts = path.split("?")[0].split("/")[3:]   # after /api/v10
        if method == "POST" and parts[0] == "channels" and parts[2:] == ["messages"]:
            if self.refuse_posts:
                return self.refuse_posts[0], {"message": self.refuse_posts[1], "code": 50001}
            if self.fail_posts > 0:
                self.fail_posts -= 1
                return 502, {"message": "Bad Gateway"}
            self.next_id += 1
            message = {"id": str(self.next_id), "channel_id": parts[1], **(body or {})}
            self.messages.setdefault(parts[1], []).append(message)
            return 200, message
        if method == "POST" and parts[0] == "channels" and len(parts) == 5 and parts[4] == "threads":
            return 201, {"id": parts[3], "name": (body or {}).get("name"), "parent_id": parts[1]}
        if method == "GET" and parts[0] == "channels" and parts[2:] == ["messages"]:
            return 200, list(reversed(self.messages.get(parts[1], [])))
        if method == "PUT" and parts[0] == "applications":
            return 200, body
        # Editing a deferred interaction's reply: /webhooks/<application>/<token>/messages/@original
        if method == "PATCH" and parts[0] == "webhooks" and parts[3:] == ["messages", "@original"]:
            self.followups.append({"application": parts[1], "token": parts[2], **(body or {})})
            return 200, {"id": "reply", **(body or {})}
        return 404, {"message": f"no route for {method} {path}"}

    def posted(self, channel: str) -> list[dict]:
        return list(self.messages.get(channel, []))

    def stop(self):
        self.server.shutdown()


@pytest.fixture
def discord(monkeypatch):
    fake = FakeDiscord()
    key = Ed25519PrivateKey.generate()
    public = key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw).hex()
    monkeypatch.setenv("DISCORD_PUBLIC_KEY", public)
    monkeypatch.setenv("DISCORD_BOT_TOKEN", "bot-secret")
    monkeypatch.setenv("DISCORD_APPLICATION_ID", "app1")
    monkeypatch.setenv("DISCORD_API_URL", fake.url)
    fake.key = key
    yield fake
    fake.stop()


AGENT_TOML = """
[agent]
llm = "m"
tools = ["ask"]

[provider.local]
type = "ollama"

[llm.m]
provider = "local"
model = "scripted"

[tool.ask]
type = "function"
function = "functions/tools.ask"
"""

TOOLS_PY = """
from modulus.core.resources.human import ask_user


def ask(question: str) -> str:
    \"\"\"Ask the person who sent the request.\"\"\"
    return ask_user(question, ["Yes", "No"])
"""

FLOW_TOML = """
[node.discord]
type = "discord.interactions"
port = 8770
commands = { feature = "Feature request from {user}: {description}", bug = "Bug report from {user}: {description}" }
message_command = "Send to Modulus"
guild_id = "g1"
channels = ["c1"]
progress = "milestones"
next = ["helper"]

[node.helper]
agent = "helper"
next = ["thread"]

[node.thread]
type = "discord.thread"
"""


@pytest.fixture
def project(tmp_path, monkeypatch, discord):
    root = tmp_path / "app"
    for name, text in {
        "modulus.toml": "[vars]\n",
        "functions/tools.py": TOOLS_PY,
        "agents/helper.toml": AGENT_TOML,
        "flows/main.toml": FLOW_TOML,
    }.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text.lstrip("\n"))
    monkeypatch.chdir(root)
    monkeypatch.setenv("MODULUS_REGISTRY", str(REPO_NODES))
    result = CliRunner().invoke(app, ["install", "discord"])
    assert result.exit_code == 0, result.output
    return root


def _serve(root: Path, *responses):
    from fastapi.testclient import TestClient

    from modulus.core.resources.runtime import build_app
    loaded = load_project(root)
    config = loaded.flow_service("main")
    flows, agents, memories = build_flows(loaded, loaded.deployment_flows(config))
    agents["helper"].llm = ScriptedLLM(*responses)
    deployment = Deployment(config, flows, memories, root=root, vars=loaded.vars.values)
    return deployment, agents["helper"].llm, TestClient(build_app(deployment))


def _signed(client, discord, payload: dict, good: bool = True):
    body = json.dumps(payload)
    timestamp = str(int(time.time()))
    signature = discord.key.sign((timestamp + body).encode()).hex()
    if not good:
        signature = "00" * 64
    return client.post("/hooks/discord/interactions", content=body,
                       headers={"X-Signature-Ed25519": signature, "X-Signature-Timestamp": timestamp,
                                "Content-Type": "application/json"})


def _command(name: str, description: str, channel: str = "c1") -> dict:
    return {"type": 2, "id": "i1", "application_id": "app1", "token": "itok", "guild_id": "g1",
            "channel_id": channel, "member": {"user": {"id": "u1", "username": "sam"}},
            "data": {"name": name, "type": 1, "options": [{"name": "description", "type": 3, "value": description}]}}


def _wait_for(check, timeout=15.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = check()
        if value:
            return value
        time.sleep(0.05)
    raise AssertionError("timed out waiting")


def _request_message(discord, channel: str = "c1") -> dict:
    """The request posted in the channel: commands answer Discord first and post right after."""
    return _wait_for(lambda: discord.posted(channel))[0]


def _thread_text(discord, thread: str) -> str:
    return "\n".join(m.get("content") or "" for m in discord.posted(thread))


# ----------------------------
# Interactions
# ----------------------------

def test_unsigned_interactions_are_refused_and_pings_answered(project, discord):
    _, _, client = _serve(project)
    assert _signed(client, discord, {"type": 1}, good=False).status_code == 401
    response = _signed(client, discord, {"type": 1})
    assert response.status_code == 200 and response.json() == {"type": 1}


def test_a_command_opens_a_thread_and_the_answer_lands_in_it(project, discord):
    _, llm, client = _serve(project, "Added sign-out")
    started = time.monotonic()
    response = _signed(client, discord, _command("feature", "add sign-out"))
    assert response.status_code == 200 and time.monotonic() - started < 3
    # Discord is answered at once with a private "thinking" reply (deferred, ephemeral)
    assert response.json()["type"] == 5 and response.json()["data"]["flags"] & 64
    # The request is posted in the channel, and a thread is started from that message
    request_message = _request_message(discord)
    assert "add sign-out" in request_message["content"]
    thread = request_message["id"]
    # The thread is opened in the background, after the command is acknowledged
    _wait_for(lambda: any(m == "POST" and p.endswith(f"/channels/c1/messages/{thread}/threads")
                          for m, p, _, _ in discord.calls))
    answer = _wait_for(lambda: [m for m in discord.posted(thread) if "Added sign-out" in (m.get("content") or "")])
    assert "<@u1>" in answer[0]["content"]
    # The run's text came from the command's template
    assert "Feature request from sam: add sign-out" in str(llm.messages[0])
    # The private reply is then edited to link the thread
    reply = _wait_for(lambda: [f for f in discord.followups if thread in (f.get("content") or "")])[0]
    assert reply["application"] == "app1" and reply["token"] == "itok"
    # Every REST call outside the interaction's own webhook carries the bot token
    assert all(h.get("authorization") == "Bot bot-secret" for _, p, _, h in discord.calls if "/webhooks/" not in p)


def test_progress_milestones_are_posted_in_the_thread(project, discord):
    _, _, client = _serve(project, "Done")
    _signed(client, discord, _command("bug", "the page is blank"))
    thread = _request_message(discord)["id"]
    _wait_for(lambda: "Done" in _thread_text(discord, thread))
    assert "helper" in _thread_text(discord, thread)


def test_all_progress_also_posts_why_each_tool_was_called(project, discord):
    flow = project / "flows" / "main.toml"
    flow.write_text(flow.read_text().replace('progress = "milestones"', 'progress = "all"'))
    tools = project / "functions" / "tools.py"
    tools.write_text(tools.read_text().replace('return ask_user(question, ["Yes", "No"])', "return question"))
    _, _, client = _serve(project, tool_call("ask", question="a", purpose="Check the page's address"),
                          tool_call("ask", question="b"), "Done")
    _signed(client, discord, _command("bug", "the page is blank"))
    thread = _request_message(discord)["id"]
    _wait_for(lambda: "Done" in _thread_text(discord, thread))
    lines = _thread_text(discord, thread).splitlines()
    assert "Check the page's address (ask)" in lines and "Tool: ask" in lines


def test_a_command_is_answered_before_a_slow_discord_replies(project, discord):
    # Discord gives an interaction 3 seconds; posting the request may take longer than that
    discord.post_delay = 2.5
    _, llm, client = _serve(project, "Added sign-out")
    started = time.monotonic()
    response = _signed(client, discord, _command("feature", "add sign-out"))
    assert response.status_code == 200 and time.monotonic() - started < 1.0
    assert response.json()["type"] == 5
    discord.post_delay = 0      # only the post it had to answer before is slow
    thread = _request_message(discord)["id"]
    _wait_for(lambda: "Added sign-out" in _thread_text(discord, thread))


def test_a_failed_post_is_retried(project, discord):
    discord.fail_posts = 1
    _, llm, client = _serve(project, "Added sign-out")
    response = _signed(client, discord, _command("feature", "add sign-out"))
    assert response.status_code == 200
    thread = _request_message(discord)["id"]
    _wait_for(lambda: "Added sign-out" in _thread_text(discord, thread))
    assert len(RunStore(Path.cwd(), "main").list()) == 1


def test_a_refused_post_is_reported_to_the_person_and_starts_nothing(project, discord):
    discord.refuse_posts = (403, "Missing Access")
    _, llm, client = _serve(project, "never")
    response = _signed(client, discord, _command("feature", "add sign-out"))
    assert response.status_code == 200 and response.json()["type"] == 5
    reply = _wait_for(lambda: discord.followups)[0]
    assert "403" in reply["content"] or "Missing Access" in reply["content"]
    assert "bot-secret" not in json.dumps(discord.followups)
    time.sleep(0.3)
    assert llm.messages == [] and RunStore(Path.cwd(), "main").list() == []


def test_commands_from_other_channels_are_turned_away(project, discord):
    _, llm, client = _serve(project, "never")
    response = _signed(client, discord, _command("feature", "x", channel="elsewhere"))
    assert response.json()["type"] == 4 and response.json()["data"]["flags"] & 64
    time.sleep(0.3)
    assert llm.messages == [] and discord.posted("elsewhere") == []


def test_send_to_modulus_starts_a_run_from_an_existing_message(project, discord):
    _, llm, client = _serve(project, "Fixed it")
    payload = {"type": 2, "id": "i2", "application_id": "app1", "token": "itok", "guild_id": "g1",
               "channel_id": "c1", "member": {"user": {"id": "u1", "username": "sam"}},
               "data": {"type": 3, "name": "Send to Modulus", "target_id": "m9",
                        "resolved": {"messages": {"m9": {"id": "m9", "content": "the sign-in page is broken",
                                                          "author": {"id": "u2", "username": "ana"}}}}}}
    assert _signed(client, discord, payload).status_code == 200
    _wait_for(lambda: llm.messages)
    assert "the sign-in page is broken" in str(llm.messages[0])


# ----------------------------
# Questions
# ----------------------------

def _ask_flow(project, discord, *after):
    deployment, llm, client = _serve(project, tool_call("ask", question="Should sign-out need a PIN?"), *after)
    _signed(client, discord, _command("feature", "add sign-out"))
    thread = _request_message(discord)["id"]
    question = _wait_for(lambda: [m for m in discord.posted(thread) if "PIN" in (m.get("content") or "")])[0]
    return deployment, llm, client, thread, question


def _buttons(message: dict) -> list[dict]:
    return [c for row in message.get("components", []) for c in row.get("components", [])]


def test_a_question_has_a_button_per_choice_and_a_button_answers_it(project, discord):
    deployment, llm, client, thread, question = _ask_flow(project, discord, "Sign-out with a PIN")
    labels = [b.get("label") for b in _buttons(question)]
    assert "Yes" in labels and "No" in labels and "Answer" in labels
    assert "<@u1>" in question["content"]
    yes = next(b for b in _buttons(question) if b.get("label") == "Yes")
    assert len(yes["custom_id"]) <= 100
    press = {"type": 3, "id": "i3", "application_id": "app1", "token": "itok2", "guild_id": "g1",
             "channel_id": thread, "member": {"user": {"id": "u1", "username": "sam"}},
             "message": {"id": question["id"]}, "data": {"custom_id": yes["custom_id"], "component_type": 2}}
    response = _signed(client, discord, press)
    assert response.status_code == 200 and response.json()["type"] == 7
    assert "Yes" in response.json()["data"]["content"]
    _wait_for(lambda: "Sign-out with a PIN" in _thread_text(discord, thread))
    assert "Yes" in str(llm.messages[1][-1].content)


def test_the_answer_button_opens_a_form_for_a_written_answer(project, discord):
    deployment, llm, client, thread, question = _ask_flow(project, discord, "Sign-out with a badge tap")
    other = next(b for b in _buttons(question) if b.get("label") == "Answer")
    press = {"type": 3, "id": "i4", "application_id": "app1", "token": "itok3", "guild_id": "g1",
             "channel_id": thread, "member": {"user": {"id": "u1", "username": "sam"}},
             "message": {"id": question["id"]}, "data": {"custom_id": other["custom_id"], "component_type": 2}}
    modal = _signed(client, discord, press).json()
    assert modal["type"] == 9
    field = modal["data"]["components"][0]["components"][0]
    submit = {"type": 5, "id": "i5", "application_id": "app1", "token": "itok4", "guild_id": "g1",
              "channel_id": thread, "member": {"user": {"id": "u1", "username": "sam"}},
              "data": {"custom_id": modal["data"]["custom_id"],
                       "components": [{"type": 1, "components": [{"type": 4, "custom_id": field["custom_id"],
                                                                  "value": "No PIN, a badge tap"}]}]}}
    assert _signed(client, discord, submit).status_code == 200
    _wait_for(lambda: "badge tap" in _thread_text(discord, thread) and len(llm.messages) == 2)
    assert "No PIN, a badge tap" in str(llm.messages[1][-1].content)


def test_a_button_answer_keeps_the_question_in_the_thread(project, discord):
    # Discord sends the clicked message with the interaction; the updated message must still
    # say what was asked, so someone reading the thread later sees the question and its answer.
    deployment, llm, client, thread, question = _ask_flow(project, discord, "ok")
    yes = next(b for b in _buttons(question) if b.get("label") == "Yes")
    press = {"type": 3, "id": "i8", "application_id": "app1", "token": "itok8", "guild_id": "g1",
             "channel_id": thread, "member": {"user": {"id": "u2", "username": "kim"}},
             "message": {"id": question["id"], "content": question["content"]},
             "data": {"custom_id": yes["custom_id"], "component_type": 2}}
    body = _signed(client, discord, press).json()
    assert body["type"] == 7
    content = body["data"]["content"]
    assert "Should sign-out need a PIN?" in content
    assert "<@u2>" in content and "Yes" in content
    assert content.index("Should sign-out need a PIN?") < content.index("Yes")
    assert body["data"]["components"] == []
    assert len(content) <= 2000


def test_a_written_answer_keeps_the_question_in_the_thread(project, discord):
    deployment, llm, client, thread, question = _ask_flow(project, discord, "ok")
    other = next(b for b in _buttons(question) if b.get("label") == "Answer")
    press = {"type": 3, "id": "i9", "application_id": "app1", "token": "itok9", "guild_id": "g1",
             "channel_id": thread, "member": {"user": {"id": "u1", "username": "sam"}},
             "message": {"id": question["id"], "content": question["content"]},
             "data": {"custom_id": other["custom_id"], "component_type": 2}}
    modal = _signed(client, discord, press).json()
    field = modal["data"]["components"][0]["components"][0]
    submit = {"type": 5, "id": "i10", "application_id": "app1", "token": "itok10", "guild_id": "g1",
              "channel_id": thread, "member": {"user": {"id": "u1", "username": "sam"}},
              "message": {"id": question["id"], "content": question["content"]},
              "data": {"custom_id": modal["data"]["custom_id"],
                       "components": [{"type": 1, "components": [{"type": 4, "custom_id": field["custom_id"],
                                                                  "value": "Only after 6pm"}]}]}}
    body = _signed(client, discord, submit).json()
    assert body["type"] == 7
    content = body["data"]["content"]
    assert "Should sign-out need a PIN?" in content and "Only after 6pm" in content
    assert content.index("Should sign-out need a PIN?") < content.index("Only after 6pm")
    assert len(content) <= 2000


def test_a_long_question_and_answer_stay_under_discords_limit(project, discord):
    deployment, llm, client, thread, question = _ask_flow(project, discord, "ok")
    other = next(b for b in _buttons(question) if b.get("label") == "Answer")
    long_question = "Should sign-out need a PIN? " + "x" * 1990
    submit = {"type": 5, "id": "i11", "application_id": "app1", "token": "itok11", "guild_id": "g1",
              "channel_id": thread, "member": {"user": {"id": "u1", "username": "sam"}},
              "message": {"id": question["id"], "content": long_question},
              "data": {"custom_id": f"m:{other['custom_id'][2:]}",
                       "components": [{"type": 1, "components": [{"type": 4, "custom_id": "answer",
                                                                  "value": "y" * 900}]}]}}
    body = _signed(client, discord, submit).json()
    content = body["data"]["content"]
    assert len(content) <= 2000
    # The answer is what the run acts on: it survives whole, and the question is shortened instead
    assert "y" * 900 in content
    assert content.startswith("Should sign-out need a PIN?")


def test_a_question_answered_twice_is_answered_once(project, discord):
    deployment, llm, client, thread, question = _ask_flow(project, discord, "ok")
    yes = next(b for b in _buttons(question) if b.get("label") == "Yes")
    press = {"type": 3, "id": "i6", "application_id": "app1", "token": "t", "guild_id": "g1", "channel_id": thread,
             "member": {"user": {"id": "u1", "username": "sam"}}, "message": {"id": question["id"]},
             "data": {"custom_id": yes["custom_id"], "component_type": 2}}
    _signed(client, discord, press)
    second = _signed(client, discord, press).json()
    assert second["type"] == 4 and second["data"]["flags"] & 64
    _wait_for(lambda: len(llm.messages) == 2)
    time.sleep(0.3)
    assert len(llm.messages) == 2


# ----------------------------
# Status, long messages, notices, setup, tools
# ----------------------------

def test_status_lists_runs_and_cancel_stops_one(project, discord):
    deployment, llm, client, thread, question = _ask_flow(project, discord, "never")
    run_id = RunStore(project, "main").list()[0].id
    status = _signed(client, discord, {"type": 2, "id": "i7", "application_id": "app1", "token": "t",
                                       "guild_id": "g1", "channel_id": "c1",
                                       "member": {"user": {"id": "u1", "username": "sam"}},
                                       "data": {"name": "status", "type": 1}}).json()
    assert run_id[:6] in status["data"]["content"] and "waiting" in status["data"]["content"]
    _signed(client, discord, {"type": 2, "id": "i8", "application_id": "app1", "token": "t", "guild_id": "g1",
                              "channel_id": "c1", "member": {"user": {"id": "u1", "username": "sam"}},
                              "data": {"name": "cancel", "type": 1,
                                       "options": [{"name": "run", "type": 3, "value": run_id}]}})
    _wait_for(lambda: RunStore(project, "main").get(run_id).status in ("paused", "stopped", "failed"))


def test_long_answers_are_split_under_discords_limit(project, discord):
    long = "\n\n".join(f"Paragraph {i}: " + "x" * 300 for i in range(20))
    _, _, client = _serve(project, long)
    _signed(client, discord, _command("feature", "explain"))
    thread = _request_message(discord)["id"]
    _wait_for(lambda: "Paragraph 19" in _thread_text(discord, thread))
    assert all(len(m.get("content") or "") <= 2000 for m in discord.posted(thread))


def _load(path: Path, name: str):
    import importlib.util
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_notices_go_to_the_thread(project, discord):
    from modulus.core.nodes import SinkContext
    sink = _load(project / "packs/discord/nodes/interactions/node.py", "discord_interactions_trigger")
    sink.notify({"channel_id": "c1", "thread_id": "t77", "user_id": "u1"}, "The monthly budget is spent.",
                {}, SinkContext(root=project))
    assert "monthly budget" in _thread_text(discord, "t77")


def test_setup_registers_the_commands(project, discord):
    module = _load(project / "packs/discord/setup.py", "discord_setup")
    module.setup(load_project(project), print)
    put = [(p, b) for m, p, b, _ in discord.calls if m == "PUT"]
    assert put and put[0][0].endswith("/applications/app1/guilds/g1/commands")
    names = {c["name"] for c in put[0][1]}
    assert {"feature", "bug", "status", "cancel", "Send to Modulus"} <= names


def test_pack_tools_post_to_and_read_the_runs_thread(project, discord):
    from modulus.core.build import load_function
    from modulus.core.reply import with_reply_to
    post = load_function(f"{project}/packs/discord/functions/discord.post")
    read_thread = load_function(f"{project}/packs/discord/functions/discord.read_thread")
    with with_reply_to({"channel_id": "c1", "thread_id": "t5", "user_id": "u1"}):
        post("Working on it")
        assert "Working on it" in read_thread(10)
    assert "Working on it" in _thread_text(discord, "t5")


def test_the_pack_is_in_the_repositorys_registry():
    index = (REPO_NODES / "index.toml").read_text()
    assert 'name = "discord"' in index
    assert (REPO_NODES / "discord" / "pack.toml").is_file()


def test_the_bot_token_never_appears_in_run_records(project, discord):
    _, _, client = _serve(project, "Done")
    _signed(client, discord, _command("feature", "add sign-out"))
    thread = _request_message(discord)["id"]
    _wait_for(lambda: "Done" in _thread_text(discord, thread))
    for path in (project / ".modulus").rglob("*.json"):
        assert "bot-secret" not in path.read_text()

