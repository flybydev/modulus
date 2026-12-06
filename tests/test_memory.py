# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
Memory tests. A deterministic bag-of-words embedder and a scripted LLM stand in for real models,
so these run without Ollama or API keys:

    pip install -e . pytest httpx && pytest
"""
import hashlib
import json
import time

import numpy as np
import pytest

from modulus.core.parser import TomlParser
from modulus.core.resources.agent import Agent
from modulus.core.resources.llm.messages import LLMResponse, ToolCall
from modulus.core.resources.memory import LocalConversationMemory, LocalMemory, Turn
from modulus.core.resources.memory.local import chunk_text
from modulus.core.resources.memory.tools import MemoryWriteTool, VectorLookupTool
from modulus.core.models import DeploymentConfig, FlowConfig, NodeConfig, StepConfig
from modulus.core.resources.deployment import Deployment
from modulus.core.resources.flow import Flow
from modulus.core.resources.tool import Function


class FakeEmbedder:
    """Each word lights up one of 256 dimensions, so texts sharing words are similar."""

    def __init__(self, model_name="fake-embed"):
        self.model_name = model_name
        self.calls = 0

    def embed(self, text):
        return self.embed_batch([text])[0]

    def embed_batch(self, texts):
        self.calls += 1
        out = []
        for text in texts:
            v = np.zeros(256)
            for word in text.lower().replace(":", " ").replace(",", " ").split():
                v[int(hashlib.md5(word.encode()).hexdigest(), 16) % 256] += 1
            out.append(v.tolist())
        return out


class BrokenEmbedder(FakeEmbedder):
    def embed_batch(self, texts):
        raise ConnectionError("embedding server is down")


class ScriptedLLM:
    """Replies with queued responses (text or tool calls) and records the system prompts it saw."""

    def __init__(self, *responses):
        self.responses = list(responses)
        self.systems = []
        self.messages = []

    def get_model(self):
        return "scripted"

    def chat(self, messages, system=None, tools=None, on_delta=None):
        self.systems.append(system or "")
        self.messages.append(list(messages))
        response = self.responses.pop(0) if self.responses else "ok"
        return response if isinstance(response, LLMResponse) else LLMResponse(text=response)


def tool_call(name, **arguments):
    return LLMResponse(text="", tool_calls=[ToolCall(id="1", name=name, arguments=arguments)])


# ----------------------------
# Vector memory
# ----------------------------

def test_search_ranks_by_similarity_and_applies_min_score():
    memory = LocalMemory("notes", FakeEmbedder(), min_score=0.2)
    memory.add("the red tractor is parked by the north fence")
    memory.add("battery swap takes ten minutes")
    hits = memory.search("where is the red tractor")
    assert [h.text for h in hits] == ["the red tractor is parked by the north fence"]
    assert hits[0].score > 0.2
    assert len(memory.search("where is the red tractor", min_score=-1)) == 2


def test_persists_and_reloads(tmp_path):
    memory = LocalMemory("notes", FakeEmbedder(), path=str(tmp_path / "m"))
    item_id = memory.add("gimbal pitch limit is 45 degrees up", {"kind": "note"})
    reloaded = LocalMemory("notes", FakeEmbedder(), path=str(tmp_path / "m"))
    assert reloaded.count() == 1
    assert reloaded.search("gimbal pitch limit")[0].id == item_id
    assert reloaded.delete(item_id)
    assert LocalMemory("notes", FakeEmbedder(), path=str(tmp_path / "m")).count() == 0


def test_refuses_store_built_with_another_model(tmp_path):
    LocalMemory("notes", FakeEmbedder("model-a"), path=str(tmp_path)).add("hello")
    with pytest.raises(ValueError, match="model-a"):
        LocalMemory("notes", FakeEmbedder("model-b"), path=str(tmp_path))


def test_max_items_evicts_oldest_but_keeps_sources(tmp_path):
    (tmp_path / "doc.md").write_text("pitch limit is 45 degrees")
    memory = LocalMemory("notes", FakeEmbedder(), max_items=3)
    memory.sync_sources([str(tmp_path / "doc.md")])
    for i in range(4):
        memory.add(f"note number {i}")
        time.sleep(0.01)
    texts = [i.text for i in memory.items(0, 10)[0]]
    assert len(texts) == 3
    assert "pitch limit is 45 degrees" in texts
    assert "note number 0" not in texts and "note number 1" not in texts


def test_sync_sources_skips_unchanged_and_replaces_changed(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "a.md").write_text("alpha facts\n\nmore alpha")
    (tmp_path / "docs" / "b.md").write_text("bravo facts")
    embedder = FakeEmbedder()
    memory = LocalMemory("kb", embedder, path="store")

    stats = memory.sync_sources(["@file:docs/*.md"])
    assert stats["updated"] == 2 and memory.count() == 2

    calls = embedder.calls
    memory = LocalMemory("kb", embedder, path="store")
    assert memory.sync_sources(["docs/*.md"])["unchanged"] == 2
    assert embedder.calls == calls

    (tmp_path / "docs" / "a.md").write_text("alpha changed")
    (tmp_path / "docs" / "b.md").unlink()
    stats = memory.sync_sources(["docs/*.md"])
    assert stats["updated"] == 1 and stats["removed"] == 1
    assert [i.text for i in memory.items()[0]] == ["alpha changed"]


def test_chunk_text_splits_on_paragraphs_and_long_text():
    assert chunk_text("one\n\ntwo") == ["one\n\ntwo"]
    assert chunk_text("# Guide\n\n## Landing\nGravel pad.\n\n## Batteries\n22 minutes.") == [
        "# Guide\n\n## Landing\nGravel pad.", "## Batteries\n22 minutes."]
    chunks = chunk_text(("word " * 500).strip(), size=200)
    assert all(len(c) <= 200 for c in chunks) and len(chunks) > 5


# ----------------------------
# Conversation memory
# ----------------------------

def test_conversation_keeps_last_turns_per_session_and_agent():
    memory = LocalConversationMemory("session", max_turns=2)
    for i in range(3):
        memory.append("s1", "f11", Turn(f"q{i}", f"a{i}"))
    memory.append("s1", "other", Turn("x", "y"))
    assert [t.user for t in memory.history("s1", "f11")] == ["q1", "q2"]
    assert memory.history("s2", "f11") == []
    assert memory.sessions()[0]["turns"] == 3
    assert memory.clear("s1") and memory.history("s1", "f11") == []


def test_conversation_expires_idle_sessions():
    memory = LocalConversationMemory("session", ttl_minutes=0.0001)
    memory.append("s1", "f11", Turn("q", "a"))
    time.sleep(0.02)
    assert memory.history("s1", "f11") == []


# ----------------------------
# Agents
# ----------------------------

def roles(messages):
    return [(m.role, m.content) for m in messages]


def test_agent_replays_earlier_turns_of_its_session_as_messages():
    session = LocalConversationMemory("session")
    llm = ScriptedLLM("Hello!", "You said hello.")
    agent = Agent("f11", llm, "You aim a camera.", memories=[session])

    agent.message("hello", session_id="abc")
    assert roles(llm.messages[0]) == [("user", "hello")]

    agent.message("what was my last message?", session_id="abc")
    assert roles(llm.messages[1]) == [("user", "hello"), ("assistant", "Hello!"),
                                      ("user", "what was my last message?")]
    # Tells the model the earlier messages are this conversation (qwen3 denies it otherwise), from the first
    # request on, so the system prompt is the same each time
    assert "## Conversation" in llm.systems[1] and llm.systems[0] == llm.systems[1]

    # Without a session id, nothing is remembered or recalled
    agent.message("hello")
    assert roles(llm.messages[2]) == [("user", "hello")]


def test_replayed_turns_include_tool_calls_and_results():
    def point(yaw: float) -> dict:
        return {"after": {"yaw": yaw}}

    session = LocalConversationMemory("session")
    llm = ScriptedLLM(tool_call("point", yaw=-30), "Pointed left.", "Pointing back.")
    agent = Agent("f11", llm, tools={"point": Function("point", point)}, memories=[session])
    agent.message("point 30 left", session_id="s")
    agent.message("go back to where you were", session_id="s")

    history = llm.messages[2]
    assert [m.role for m in history] == ["user", "assistant", "tool", "assistant", "user"]
    call, result = history[1].tool_calls[0], history[2].tool_results[0]
    assert (call.name, call.arguments) == ("point", {"yaw": -30})
    assert result.tool_call_id == call.id and '"yaw": -30' in result.content


def test_recall_skips_exchanges_from_the_current_session():
    notes = LocalMemory("notes", FakeEmbedder(), min_score=-1)
    session = LocalConversationMemory("session")
    llm = ScriptedLLM("first answer", "second answer")
    agent = Agent("f11", llm, memories=[session, notes])
    agent.message("hello there", session_id="s1")
    agent.message("hello again", session_id="s1")
    # The first exchange is already in the conversation history, so it isn't recalled as a note
    assert "first answer" not in llm.systems[1]
    agent.message("hello again", session_id="s2")
    assert "From an earlier, separate conversation" in llm.systems[2]


def test_agent_recalls_notes_and_saves_successful_exchanges():
    notes = LocalMemory("notes", FakeEmbedder(), min_score=0.1)
    notes.add("the landing zone is behind the red barn")
    llm = ScriptedLLM("It's behind the red barn.")
    agent = Agent("pilot", llm, memories=[notes])

    agent.message("where is the landing zone", query="where is the landing zone")
    assert "the landing zone is behind the red barn" in llm.systems[0]
    assert notes.count() == 2
    saved = notes.items()[0][0]
    assert saved.metadata["kind"] == "exchange"
    assert "User: where is the landing zone" in saved.text and "pilot: It's behind the red barn." in saved.text
    assert [(e.direction, e.detail) for e in agent.last_memory_events][1] == ("save", "saved exchange")


def test_agent_does_not_save_failed_exchanges_or_into_read_only_memory():
    def flaky() -> str:
        raise RuntimeError("gimbal not responding")

    notes = LocalMemory("notes", FakeEmbedder())
    kb = LocalMemory("kb", FakeEmbedder(), read_only=True)
    llm = ScriptedLLM(tool_call("flaky"), "The gimbal didn't respond.")
    agent = Agent("f11", llm, tools={"flaky": Function("flaky", flaky)}, memories=[notes, kb])
    agent.message("point left")
    assert notes.count() == 0 and kb.count() == 0
    assert any(e.detail == "skipped (a tool failed)" for e in agent.last_memory_events)

    quiet = Agent("f11", ScriptedLLM("hi"), memories=[notes], remember="none")
    quiet.message("hello")
    assert notes.count() == 0


def test_unreachable_memory_does_not_fail_the_request():
    agent = Agent("f11", ScriptedLLM("still answered"), memories=[LocalMemory("notes", BrokenEmbedder())])
    assert agent.message("hello") == "still answered"
    # Empty memories skip embedding on recall, so the failure shows up when saving
    assert agent.last_memory_events[-1].is_error
    assert "embedding server is down" in agent.last_memory_events[-1].detail


def test_memory_tools():
    notes = LocalMemory("notes", FakeEmbedder(), min_score=0.1)
    write = MemoryWriteTool("save_note", notes)
    lookup = VectorLookupTool("search_notes", notes)
    write.call({"text": "spare props are in the blue case"})
    result = json.loads(lookup.call({"query": "where are the spare props"}))
    assert result["results"][0]["text"] == "spare props are in the blue case"
    assert json.loads(lookup.call({"query": "zzz qqq"}))["results"] == []


# ----------------------------
# Tasks
# ----------------------------

def test_deployment_takes_session_id_out_of_the_input_and_reports_memory():
    session = LocalConversationMemory("session")
    llm = ScriptedLLM("first", "second")
    agent = Agent("f11", llm, memories=[session])
    flow = Flow(FlowConfig("control", steps={"f11": StepConfig("f11", "f11")}), {"f11": agent})
    config = DeploymentConfig("default", 8080, nodes={
        "control": NodeConfig("control", "api", ["run"]),
        "run": NodeConfig("run", "flow", ["control"], {"flow": "control"}),
    })
    deployment = Deployment(config, {"control": flow})

    deployment.handle("control", {"message": "point left", "session_id": "s1"})
    event = deployment.handle("control", {"message": "and take a picture", "session_id": "s1"})
    assert all("session_id" not in m.content for m in llm.messages[1])
    assert roles(llm.messages[1])[0] == ("user", "point left")
    assert event.response == "second"
    memory = event.trace[0]["steps"][0]["memory"]
    assert {"memory": "session", "direction": "recall", "detail": "1 earlier turns", "is_error": False} in memory
    assert {"memory": "session", "direction": "save", "detail": "saved turn", "is_error": False} in memory


# ----------------------------
# Config and verify
# ----------------------------

BASE = """
[agent]
prompt = "hi"
llm = "qwen"
tools = TOOLS
memory = MEMORY
remember = REMEMBER

[provider.local]
type = "ollama"

[embedding.nomic]
provider = "local"
model = "nomic-embed-text"

[llm.qwen]
provider = "local"
model = "qwen3:8b"
"""


def agent_text(text, tools="[]", memory="[]", remember='"exchanges"'):
    return BASE.replace("TOOLS", tools).replace("MEMORY", memory).replace("REMEMBER", remember) + text


def verify_text(text, **agent):
    from modulus.cli.commands.verify import verify_agent_file
    problems = list(verify_agent_file(TomlParser().parse_agent_text("f11", agent_text(text, **agent)), "f11"))
    return not problems, "\n".join(problems)


def test_agent_memory_accepts_a_name_or_a_list():
    parser = TomlParser()
    assert parser.parse_agent_text("a", agent_text("", memory='"one"'))["agent"].memory == ["one"]
    assert parser.parse_agent_text("b", agent_text("", memory='["one", "two"]'))["agent"].memory == ["one", "two"]


def test_verify_accepts_a_valid_memory_setup():
    ok, out = verify_text("""
[memory.session]
type = "conversation"
max_turns = 10

[memory.notes]
type = "local"
embedding = "nomic"
sources = ["docs/*.md"]

[tool.search]
type = "vector_lookup"
memory = "notes"
""", tools='["search"]', memory='["session", "notes"]')
    assert ok, out


@pytest.mark.parametrize("text, message, agent", [
    ('[memory.m]\ntype = "chroma"\nembedding = "nomic"', "unsupported type", {}),
    ('[memory.m]\ntype = "local"', "needs an 'embedding'", {}),
    ('[memory.m]\ntype = "local"\nembedding = "ada"', "non-existent embedding", {}),
    ('[memory.m]\ntype = "local"\nembedding_model = "x"', "no longer supported", {}),
    ('[memory.m]\ntype = "conversation"\nembedding = "nomic"', "doesn't use an embedding", {}),
    ('[memory.m]\ntype = "local"\nembedding = "nomic"\ntop_k = "4"', "invalid 'top_k'", {}),
    ('[memory.a]\ntype = "local"\nembedding = "nomic"\npath = "x"\n'
     '[memory.b]\ntype = "local"\nembedding = "nomic"\npath = "x"', "both store", {}),
    ('[memory.m]\ntype = "conversation"\n[tool.t]\ntype = "vector_lookup"\nmemory = "m"', "needs a vector memory", {}),
    ('[tool.t]\ntype = "memory_write"', "needs a 'memory'", {}),
    ('', "non-existent memory", {"memory": '"nope"'}),
    ('[memory.m]\ntype = "conversation"', "invalid 'remember'", {"memory": '"m"', "remember": '"always"'}),
])
def test_verify_rejects_bad_memory_config(text, message, agent):
    ok, out = verify_text(text, **agent)
    assert not ok
    assert message in out


# ----------------------------
# Deployment routes
# ----------------------------

def test_memory_routes():
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from modulus.core.resources.runtime.fastapi_runtime import add_memory_routes

    notes = LocalMemory("notes", FakeEmbedder())
    session = LocalConversationMemory("session")
    session.append("s1", "f11", Turn("q", "a"))
    app = FastAPI()
    add_memory_routes(app, {"f11": {"notes": notes, "session": session}})
    client = TestClient(app)

    listed = client.get("/_modulus/memory").json()
    assert {(m["agent"], m["name"]) for m in listed} == {("f11", "notes"), ("f11", "session")}
    item_id = client.post("/_modulus/memory/f11/notes", json={"text": "props in blue case"}).json()["id"]
    assert client.get("/_modulus/memory/f11/notes").json()["total"] == 1
    assert client.get("/_modulus/memory/f11/notes", params={"q": "blue case"}).json()["items"][0]["id"] == item_id
    assert client.delete(f"/_modulus/memory/f11/notes/{item_id}").status_code == 200
    assert client.get("/_modulus/memory/f11/session").json()["sessions"][0]["session_id"] == "s1"
    assert client.delete("/_modulus/memory/f11/session/s1").status_code == 200
    assert client.post("/_modulus/memory/f11/session", json={"text": "x"}).status_code == 400
    assert client.get("/_modulus/memory/f11/nope").status_code == 404
    assert client.get("/_modulus/memory/other/notes").status_code == 404
