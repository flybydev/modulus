# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
Memory tests. A deterministic bag-of-words embedder and a scripted LLM stand in for real models,
so these run without Ollama or API keys:

    pip install -e . pytest httpx && pytest
"""
import json
import time

import pytest

from modulus.core.models import DeploymentConfig, FlowConfig, NodeConfig, StepConfig
from modulus.core.parser import TomlParser
from modulus.core.resources.agent import Agent
from modulus.core.resources.deployment import Deployment
from modulus.core.resources.flow import Flow
from modulus.core.resources.memory import LocalConversationMemory, LocalMemory, Turn
from modulus.core.resources.memory.local import chunk_text
from modulus.core.resources.memory.tools import MemoryWriteTool, VectorLookupTool
from modulus.core.resources.tool import Function
from tests.fakes import BrokenEmbedder, FakeEmbedder, ScriptedLLM, tool_call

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


def _shared_views(monkeypatch, tmp_path, **settings):
    """Two agents' memories of one shared, persisted conversation, as their files' blocks build them."""
    from modulus.core import build
    from modulus.core.models.memory import MemoryConfig

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(build, "_shared_conversations", {})
    return [build.build_memories({"memory": {"session": MemoryConfig("session", "conversation", True, params={
        "shared": "team", **own})}}, {}, agent)["session"] for agent, own in settings.items()]


@pytest.mark.parametrize("order", [("quick", "lead"), ("lead", "quick")])
def test_agents_that_share_a_conversation_each_see_as_much_of_it_as_they_ask_for(monkeypatch, tmp_path, order):
    sizes = {"quick": {"max_turns": 2, "max_history_chars": 1000}, "lead": {"max_turns": 5}}
    built = dict(zip(order, _shared_views(monkeypatch, tmp_path, **{name: sizes[name] for name in order})))
    # Whoever answers, both see it, and the one that sees less doesn't shorten it for the other
    for n in range(7):
        built["quick" if n % 2 else "lead"].append("s", "x", Turn(f"q{n}", f"a{n}", at=time.time()))
    assert [t.user for t in built["quick"].history("s", "quick")] == ["q5", "q6"]
    assert [t.user for t in built["lead"].history("s", "lead")] == ["q2", "q3", "q4", "q5", "q6"]
    # The same after a restart, also when the one that sees less is the first to read and write
    built = dict(zip(order, _shared_views(monkeypatch, tmp_path, **{name: sizes[name] for name in order})))
    built["quick"].append("s", "quick", Turn("q7", "a7", at=time.time()))
    assert [t.user for t in built["lead"].history("s", "lead")] == ["q3", "q4", "q5", "q6", "q7"]
    # What takes turns back does so for both
    built["quick"].clear("s")
    assert built["lead"].history("s", "lead") == []


def test_compacting_a_shared_conversation_through_each_of_its_memories_shortens_it_once(monkeypatch, tmp_path):
    views = _shared_views(monkeypatch, tmp_path, quick={"max_turns": 5}, lead={"max_turns": 9})
    for n in range(6):
        views[0].append("s", "x", Turn(f"question {n}", f"answer {n}", at=time.time()))
    assert [view.compact("s") for view in views] == [4, 0]
    summary = views[1].history("s", "lead")[0].reply
    assert all(f"answer {n}" in summary for n in range(4))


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


# ----------------------------
# Persistent file-based notes memory
# ----------------------------

def test_notes_memory_save_update_delete(tmp_path):
    from modulus.core.resources.memory.notes import NotesMemory

    mem = NotesMemory("notes", path=str(tmp_path / "notes"), scope="global")
    first = mem.save("prefer_pytest", "Always run pytest with -q", "feedback", "Use -q for quiet output.")
    assert first.name == "prefer_pytest"
    assert first.type == "feedback"
    assert (tmp_path / "notes" / "MEMORY.md").exists()
    assert "prefer_pytest" in (tmp_path / "notes" / "MEMORY.md").read_text(encoding="utf-8")

    # Updating by name overwrites the existing note rather than duplicating it.
    mem.save("prefer_pytest", "Run pytest quietly", "feedback", "Use -q --tb=short.")
    listed = mem.list_notes()
    assert len(listed) == 1
    loaded = mem.read("prefer_pytest")
    assert loaded is not None
    assert loaded.description == "Run pytest quietly"
    assert "tb=short" in loaded.content

    # Deleting removes both the file and the index entry.
    assert mem.delete("prefer_pytest") is True
    assert mem.delete("prefer_pytest") is False
    assert mem.list_notes() == []
    assert mem.read("prefer_pytest") is None

    # Invalid note type is rejected.
    with pytest.raises(ValueError):
        mem.save("bad", "desc", "unknown_type", "body")


def test_notes_memory_index_in_prompt_and_cap(tmp_path):
    from modulus.core.resources.memory.notes import NotesMemory

    mem = NotesMemory("notes", path=str(tmp_path / "notes"), scope="global", max_index_lines=2)
    mem.save("alpha", "First note", "project", "Body A")
    mem.save("beta", "Second note", "user", "Body B")
    mem.save("gamma", "Third note", "reference", "Body C")

    index, _total, truncated = mem.render_index()
    assert "alpha" in index and "beta" in index
    assert "gamma" not in index
    assert truncated is True
    assert "truncated" in index.lower()

    llm = ScriptedLLM(["ok"])
    agent = Agent("coder", llm=llm, prompt="Base prompt.", memories=[mem])
    agent.message("hello")
    assert len(llm.systems) == 1
    sent_system = llm.systems[0]
    assert "Base prompt." in sent_system
    assert "## Memory" in sent_system
    assert "alpha" in sent_system
    assert "truncated" in sent_system.lower()


def test_notes_memory_shared_across_worktree_and_origin(tmp_path, monkeypatch):
    import subprocess

    from modulus.core.resources.memory.notes import NotesMemory

    origin = tmp_path / "repo"
    origin.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=origin, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=origin, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=origin, check=True)
    (origin / "README.md").write_text("hi\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=origin, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=origin, check=True)

    worktree = tmp_path / "wt"
    subprocess.run(["git", "worktree", "add", "-q", "-b", "feat", str(worktree)], cwd=origin, check=True)

    base = str(tmp_path / "mem_root")
    monkeypatch.setenv("MODULUS_CWD", str(origin))
    mem_origin = NotesMemory("notes", path=base, scope="repo")
    mem_origin.save("deploy_rule", "Never deploy on Friday", "project", "Release freeze on Fridays.")

    monkeypatch.setenv("MODULUS_CWD", str(worktree))
    mem_wt = NotesMemory("notes", path=base, scope="repo")
    loaded = mem_wt.read("deploy_rule")
    assert loaded is not None
    assert "Friday" in loaded.content


def test_notes_memory_concurrent_saves(tmp_path):
    from concurrent.futures import ThreadPoolExecutor

    from modulus.core.resources.memory.notes import NotesMemory

    mem = NotesMemory("notes", path=str(tmp_path / "notes"), scope="global")

    def _save(i: int):
        mem.save(f"note_{i}", f"Description {i}", "project", f"Body {i}")

    with ThreadPoolExecutor(max_workers=6) as pool:
        list(pool.map(_save, range(12)))

    listed = mem.list_notes()
    assert len(listed) == 12
    index_text = (tmp_path / "notes" / "MEMORY.md").read_text(encoding="utf-8")
    for i in range(12):
        assert f"note_{i}" in index_text


def test_notes_memory_scrubs_secrets(tmp_path):
    from modulus.core.resources.memory.notes import NotesMemory

    mem = NotesMemory("notes", path=str(tmp_path / "notes"), scope="global")
    secret = "sk-ant-api03-abcdefghijklmnopqrstuvwxyz1234567890"
    saved = mem.save("api_info", f"Key is {secret}", "reference", f"Token: {secret}")
    assert secret not in saved.description
    assert secret not in saved.content

    on_disk = (tmp_path / "notes" / "api_info.md").read_text(encoding="utf-8")
    assert secret not in on_disk
    index_disk = (tmp_path / "notes" / "MEMORY.md").read_text(encoding="utf-8")
    assert secret not in index_disk


def test_notes_memory_verify_and_tools(tmp_path):
    from modulus.core.resources.memory.notes import NotesMemory
    from modulus.core.resources.memory.tools import notes_tools

    ok, out = verify_text("""
[memory.notes]
type = "notes"
scope = "repo"

[tool.notes]
type = "notes"
memory = "notes"
""", tools='["notes"]', memory='["notes"]')
    assert ok, out

    bad_scope_ok, bad_scope_out = verify_text('[memory.notes]\ntype = "notes"\nscope = "invalid"')
    assert not bad_scope_ok and "invalid scope 'invalid'" in bad_scope_out

    bad_emb_ok, bad_emb_out = verify_text('[memory.notes]\ntype = "notes"\nembedding = "nomic"')
    assert not bad_emb_ok and "doesn't use an embedding" in bad_emb_out

    mem = NotesMemory("notes", path=str(tmp_path / "notes"), scope="global")
    toolset = notes_tools(mem)
    assert set(toolset) == {"read_note", "save_note", "delete_note"}

    saved_msg = toolset["save_note"].call({"name": "n1", "description": "d1", "type": "user", "content": "hello"})
    assert json.loads(saved_msg)["saved"] == "n1"
    read_msg = toolset["read_note"].call({"name": "n1"})
    assert "hello" in read_msg
    del_msg = toolset["delete_note"].call({"name": "n1"})
    assert json.loads(del_msg)["deleted"] is True


def test_notes_memory_http_endpoints(tmp_path):
    from fastapi.testclient import TestClient

    from modulus.core.resources.memory.notes import NotesMemory
    from modulus.core.resources.runtime.fastapi_runtime import build_app

    mem = NotesMemory("notes", path=str(tmp_path / "notes"), scope="global")
    mem.save("deploy_rule", "Freeze on Fridays", "project", "No production deploys on Friday.")

    agent = Agent("coder", llm=ScriptedLLM(["ok"]), memories=[mem])
    flow = Flow(FlowConfig(name="f", steps={"a": StepConfig(name="a", type="agent", agent="coder")}), {"coder": agent})
    dep = Deployment(
        DeploymentConfig(name="d", nodes={"api": NodeConfig(name="api", type="api")}),
        {"f": flow},
        memories={"coder": {"notes": mem}},
    )
    client = TestClient(build_app(dep))

    listed = client.get("/_modulus/memory")
    assert listed.status_code == 200
    assert any(m["name"] == "notes" and m["agent"] == "coder" for m in listed.json())

    resp = client.get("/_modulus/memory/coder/notes")
    assert resp.status_code == 200
    body = resp.json()
    assert len(body["notes"]) == 1
    assert body["notes"][0]["name"] == "deploy_rule"
    assert "Friday" in body["notes"][0]["content"]

    post_resp = client.post("/_modulus/memory/coder/notes", json={"text": "hi"})
    assert post_resp.status_code == 400

    del_resp = client.delete("/_modulus/memory/coder/notes/deploy_rule")
    assert del_resp.status_code == 200
    assert mem.read("deploy_rule") is None
