# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
Editor backend tests: reading and writing project files block by block, and the file operations
behind the library sidebar.
"""
from modulus.cli.commands.init import init
from modulus.editor.document import read_blocks, write_blocks
from modulus.editor.server import Project


AGENT = """# The researcher
[agent]
prompt = "hi"   # keep me
llm = "main"

[llm.main]
provider = "p"
model = "m"
"""


def test_single_table_sections_round_trip_with_comments():
    blocks = read_blocks(AGENT, "agent")
    assert [(b["section"], b["name"]) for b in blocks] == [("agent", "agent"), ("llm", "main")]

    blocks[0]["values"]["tools"] = ["search"]
    blocks.append({"section": "tool", "name": "search", "values": {"type": "function", "function": "functions/s.search"}})
    text = write_blocks(AGENT, blocks, [], "agent")
    assert text.startswith("# The researcher\n[agent]\nprompt = \"hi\"   # keep me\n")
    assert 'tools = ["search"]' in text
    assert text.rstrip().endswith('[tool.search]\ntype = "function"\nfunction = "functions/s.search"')


def test_routes_are_written_one_per_line():
    text = write_blocks("", [{"section": "step", "name": "verifier", "values": {
        "agent": "verifier",
        "routes": [{"label": "approved", "to": "@exit"}, {"label": "revise", "to": "researcher", "when": "wrong"}],
    }}], [], "flow")
    assert text == ('[step.verifier]\nagent = "verifier"\nroutes = [\n'
                    '    { label = "approved", to = "@exit" },\n'
                    '    { label = "revise", to = "researcher", when = "wrong" },\n]\n')
    assert read_blocks(text, "flow")[0]["values"]["routes"][1]["when"] == "wrong"


def test_deployment_nodes_of_every_type_are_blocks():
    text = '[deployment]\nport = 8080\n\n[api.ask]\ninput = "f"\n\n[flow.f]\ninput = ["ask", "chat"]\n'
    assert [(b["section"], b["name"]) for b in read_blocks(text, "deployment")] == [
        ("deployment", "deployment"), ("api", "ask"), ("flow", "f")]


def test_create_rename_and_delete_keep_references_in_step(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    init(".")
    project = Project(tmp_path)

    assert project.create("agent", "writer") is None
    writer = (tmp_path / "agents/writer.toml").read_text()
    assert '[llm.default]' in writer and 'model = "gpt-4o"' in writer   # starts on an existing agent's model
    assert "already" in project.create("agent", "writer")
    assert project.create("flow", "bad name") is not None

    assert project.rename("agent", "analyst", "analyzer") is None
    assert 'agent = "analyzer"' in (tmp_path / "flows/research.toml").read_text()
    assert project.rename("flow", "research", "loop") is None
    assert 'flow = "loop"' in (tmp_path / "deployments/default.toml").read_text()

    library = project.library()
    assert [f["name"] for f in library["flows"]] == ["loop"]
    assert all(item["issues"] == 0 for item in library["agents"] + library["flows"] + library["deployments"])

    project.save_layout("flow", "loop", {"step.researcher": [0, 0]})
    assert project.create("flow", "copy", copy="loop") is None
    assert project.layouts()["flows/copy.toml"] == {"step.researcher": [0, 0]}
    project.delete("flow", "copy")
    assert not (tmp_path / "flows/copy.toml").exists() and "flows/copy.toml" not in project.layouts()


def test_doc_reports_problems_in_its_own_file(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    init(".")
    (tmp_path / "flows/research.toml").write_text('[step.a]\nagent = "ghost"\n')
    doc = Project(tmp_path).doc("flow", "research")
    assert doc["issues"] == ["Step 'a' uses agent 'ghost', which doesn't exist yet (agents/ghost.toml): "
                             "create it, or use one of: analyst, researcher, verifier"]
    assert Project(tmp_path).doc("deployment", "default")["issues"] == []


def test_prompt_files_can_be_read_and_written_but_project_files_cannot(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    init(".")
    project = Project(tmp_path)

    prompt = project.read_text_file("prompts/researcher.prompt")
    assert prompt["exists"] and prompt["text"].startswith("You are a PhD level researcher.")
    assert project.read_text_file("prompts/new.prompt") == {"path": "prompts/new.prompt", "exists": False,
                                                             "mtime": 0.0, "text": ""}
    for path in ("../outside.txt", "agents/researcher.toml", "flows/research.toml", "modulus.toml",
                 ".modulus.layout.json", "prompts"):
        assert project.text_file(path) is None, path


def test_a_duplicated_agent_gets_its_own_prompt_file(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    init(".")
    project = Project(tmp_path)

    assert project.create("agent", "researcher2", copy="researcher") is None
    assert 'prompt = "@file:prompts/researcher2.prompt"' in (tmp_path / "agents/researcher2.toml").read_text()
    assert (tmp_path / "prompts/researcher2.prompt").read_text() == (tmp_path / "prompts/researcher.prompt").read_text()

    # New agents start without a prompt, and without a prompt file
    assert project.create("agent", "writer") is None
    assert "prompt" not in (tmp_path / "agents/writer.toml").read_text()
    assert not (tmp_path / "prompts/writer.prompt").exists()
