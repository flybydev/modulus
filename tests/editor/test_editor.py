# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
Editor backend tests: reading and writing project files block by block, and the file operations
behind the library sidebar.
"""
import http.client
import threading

from modulus.cli.commands.init import create_example
from modulus.editor.document import read_blocks, write_blocks
from modulus.editor.server import Project, serve
from tests.support.paths import TESTS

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
    text = write_blocks("", [{"section": "node", "name": "verifier", "values": {
        "agent": "verifier",
        "routes": [{"label": "approved", "to": "@exit"}, {"label": "revise", "to": "researcher", "when": "wrong"}],
    }}], [], "flow")
    assert text == ('[node.verifier]\nagent = "verifier"\nroutes = [\n'
                    '    { label = "approved", to = "@exit" },\n'
                    '    { label = "revise", to = "researcher", when = "wrong" },\n]\n')
    assert read_blocks(text, "flow")[0]["values"]["routes"][1]["when"] == "wrong"


def test_create_rename_and_delete_keep_references_in_step(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    create_example(".")
    project = Project(tmp_path)

    assert project.create("agent", "writer") is None
    writer = (tmp_path / "agents/writer.toml").read_text()
    assert '[llm.default]' in writer and 'model = "gpt-4o"' in writer   # starts on an existing agent's model
    assert "already" in project.create("agent", "writer")
    assert project.create("flow", "bad name") is not None

    assert project.rename("agent", "analyst", "analyzer") is None
    assert 'agent = "analyzer"' in (tmp_path / "flows/research.toml").read_text()
    assert project.rename("flow", "research", "loop") is None
    assert 'flow = "loop"' in (tmp_path / "flows/app.toml").read_text()

    library = project.library()
    assert [f["name"] for f in library["flows"]] == ["app", "loop"]
    assert all(item["issues"] == 0 for item in library["agents"] + library["flows"])

    project.save_layout("flow", "loop", {"node.researcher": [0, 0]})
    assert project.create("flow", "copy", copy="loop") is None
    assert project.layouts()["flows/copy.toml"] == {"node.researcher": [0, 0]}
    project.delete("flow", "copy")
    assert not (tmp_path / "flows/copy.toml").exists() and "flows/copy.toml" not in project.layouts()


def test_doc_reports_problems_in_its_own_file(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    create_example(".")
    (tmp_path / "flows/research.toml").write_text('[node.a]\nagent = "ghost"\n')
    doc = Project(tmp_path).doc("flow", "research")
    assert doc["issues"] == ["Node 'a' uses agent 'ghost', which doesn't exist yet (agents/ghost.toml): "
                             "create it, or use one of: analyst, researcher, verifier"]


def test_prompt_files_can_be_read_and_written_but_project_files_cannot(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    create_example(".")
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
    create_example(".")
    project = Project(tmp_path)

    assert project.create("agent", "researcher2", copy="researcher") is None
    assert 'prompt = "@file:prompts/researcher2.prompt"' in (tmp_path / "agents/researcher2.toml").read_text()
    assert (tmp_path / "prompts/researcher2.prompt").read_text() == (tmp_path / "prompts/researcher.prompt").read_text()

    # New agents start without a prompt, and without a prompt file
    assert project.create("agent", "writer") is None
    assert "prompt" not in (tmp_path / "agents/writer.toml").read_text()
    assert not (tmp_path / "prompts/writer.prompt").exists()


GOLDEN_DOC_DIR = TESTS / "golden" / "document"


def test_document_patching_golden_agent():
    import os

    before = (GOLDEN_DOC_DIR / "agent_before.toml").read_text(encoding="utf-8")
    blocks = read_blocks(before, "agent")
    # Update max_tokens on fast, delete unused, and add a new llm block.
    updated = []
    for b in blocks:
        if b["section"] == "llm" and b["name"] == "unused":
            continue
        if b["section"] == "llm" and b["name"] == "fast":
            b["values"]["max_tokens"] = 2048
        updated.append(b)
    updated.append(
        {
            "section": "llm",
            "name": "deep",
            "values": {"provider": "openai", "model": "gpt-5.4"},
        }
    )
    actual = write_blocks(before, updated, [], "agent")
    after_path = GOLDEN_DOC_DIR / "agent_after.toml"
    if os.environ.get("UPDATE_GOLDEN") == "1":
        after_path.write_text(actual, encoding="utf-8")
        return
    assert actual == after_path.read_text(encoding="utf-8")


def test_document_patching_golden_flow():
    import os

    before = (GOLDEN_DOC_DIR / "flow_before.toml").read_text(encoding="utf-8")
    blocks = read_blocks(before, "flow")
    renames = []
    for b in blocks:
        if b["section"] == "node" and b["name"] == "work":
            b["name"] = "execute"
            b["values"]["agent"] = "lead_coder"
            renames.append({"section": "node", "from": "work", "to": "execute"})
    actual = write_blocks(before, blocks, renames, "flow")
    after_path = GOLDEN_DOC_DIR / "flow_after.toml"
    if os.environ.get("UPDATE_GOLDEN") == "1":
        after_path.write_text(actual, encoding="utf-8")
        return
    assert actual == after_path.read_text(encoding="utf-8")


def test_document_patching_property_preserves_comments_and_matches_dict():
    import tomlkit
    from hypothesis import given, settings
    from hypothesis import strategies as st

    base_text = (
        "# File header comment\n"
        "\n"
        "[flow]\n"
        "# Untouched flow comment\n"
        'entry = "a"\n'
        "\n"
        "# Banner before steps\n"
        "\n"
        "[node.a]\n"
        "# Comment inside a\n"
        'agent = "alpha"\n'
        "\n"
        "[node.b]\n"
        "# Comment inside b\n"
        'agent = "beta"\n'
        "\n"
        "[node.c]\n"
        "# Comment inside c\n"
        'agent = "gamma"\n'
        "\n"
        "# Footer comment\n"
    )

    op_strategy = st.one_of(
        st.tuples(
            st.just("set"),
            st.sampled_from(["a", "b", "c"]),
            st.sampled_from(["alpha2", "beta2", "gamma2", "delta"]),
        ),
        st.tuples(
            st.just("rename"),
            st.sampled_from(["a", "b", "c"]),
            st.sampled_from(["x", "y", "z"]),
        ),
        st.tuples(
            st.just("delete"),
            st.sampled_from(["a", "b", "c"]),
        ),
    )

    @settings(max_examples=40, deadline=None)
    @given(ops=st.lists(op_strategy, min_size=1, max_size=5))
    def check(ops):
        text = base_text
        model = tomlkit.parse(base_text).unwrap()
        touched: set[str] = set()

        for op in ops:
            blocks = read_blocks(text, "flow")
            renames = []
            if op[0] == "set":
                _, target, new_agent = op
                for b in blocks:
                    if b["section"] == "node" and b["name"] == target:
                        b["values"]["agent"] = new_agent
                        model["node"][target]["agent"] = new_agent
                        touched.add(target)
                        break
            elif op[0] == "rename":
                _, target, new_name = op
                existing_names = {b["name"] for b in blocks if b["section"] == "node"}
                if target in existing_names and new_name not in existing_names:
                    for b in blocks:
                        if b["section"] == "node" and b["name"] == target:
                            b["name"] = new_name
                            renames.append({"section": "node", "from": target, "to": new_name})
                            model["node"][new_name] = model["node"].pop(target)
                            touched.add(target)
                            touched.add(new_name)
                            break
            elif op[0] == "delete":
                _, target = op
                new_blocks = [b for b in blocks if not (b["section"] == "node" and b["name"] == target)]
                if len(new_blocks) != len(blocks):
                    blocks = new_blocks
                    model["node"].pop(target, None)
                    if not model["node"]:
                        model.pop("node", None)
                    touched.add(target)

            text = write_blocks(text, blocks, renames, "flow")

        # Parsed TOML matches the plain dict model.
        parsed = tomlkit.parse(text).unwrap()
        if "node" in parsed and not parsed["node"]:
            parsed.pop("node")
        assert parsed == model

        # Comments outside touched blocks survive unchanged.
        assert "# File header comment" in text
        assert "# Untouched flow comment" in text
        assert "# Banner before steps" in text
        assert "# Footer comment" in text
        for name in ("a", "b", "c"):
            if name not in touched:
                assert f"# Comment inside {name}" in text

    check()


def test_editor_server_rejects_bad_content_length_and_json(tmp_path):
    (tmp_path / "modulus.toml").write_text("")
    server = serve(tmp_path, 0)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        conn.request("POST", "/api/save", body=b"{not-json", headers={"Content-Type": "application/json"})
        resp = conn.getresponse()
        assert resp.status == 400
        resp.read()

        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        conn.request("POST", "/api/save", body=b"", headers={"Content-Length": "abc"})
        resp = conn.getresponse()
        assert resp.status == 400
        resp.read()

        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        conn.request("POST", "/api/save", body=b"", headers={"Content-Length": str(20 * 1024 * 1024)})
        resp = conn.getresponse()
        assert resp.status == 413
        resp.read()
    finally:
        server.shutdown()
        server.server_close()
