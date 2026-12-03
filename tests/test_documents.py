# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
Reading documents (text, PDF, Word): in read_file steps, as a deployment's file input, and as tools.
"""
import sys
import zipfile

import pytest

from modulus.core.documents import DocumentError, read_document
from modulus.core.nodes import NodeContext, NodeError, load_node_types
from modulus.core.parser import TomlParser
from modulus.core.resources.deployment import Deployment
from modulus.core.resources.flow import Flow

from tests.pdf import write_pdf
from tests.test_flow import AGENT, agents, last_input, project_problems


def can_read_pdfs() -> bool:
    try:
        import pypdf  # noqa: F401
        return True
    except ImportError:
        return sys.platform == "darwin"   # macOS reads them with PDFKit


needs_pdf = pytest.mark.skipif(not can_read_pdfs(), reason="needs pypdf (or macOS)")


@needs_pdf
def test_a_pdfs_pages_are_marked(tmp_path):
    pdf = write_pdf(tmp_path / "r.pdf", [["Revenue grew (a lot)."], ["The main risk is drought."]])
    assert read_document(pdf) == "[Page 1]\nRevenue grew (a lot).\n\n[Page 2]\nThe main risk is drought."


def test_word_and_text_files(tmp_path):
    docx = tmp_path / "memo.docx"
    with zipfile.ZipFile(docx, "w") as z:
        z.writestr("word/document.xml", '<w:document><w:body><w:p><w:r><w:t>Hello &amp; </w:t></w:r>'
                                        '<w:r><w:t xml:space="preserve">welcome</w:t></w:r></w:p>'
                                        '<w:p><w:r><w:t>Second</w:t></w:r></w:p></w:body></w:document>')
    assert read_document(docx) == "Hello & welcome\nSecond"
    (tmp_path / "notes.md").write_text("# Notes\nhi")
    assert read_document(tmp_path / "notes.md") == "# Notes\nhi"
    (tmp_path / "blob.bin").write_bytes(b"\0\1\2")
    with pytest.raises(DocumentError, match="isn't a text file"):
        read_document(tmp_path / "blob.bin")
    with pytest.raises(DocumentError, match="There's no file"):
        read_document(tmp_path / "nope.pdf")


def read_file_step(tmp_path, path, input_text="x"):
    project = tmp_path / "project"
    project.mkdir(exist_ok=True)
    ctx = NodeContext(flow="f", step="s", request=input_text, inputs=[], outputs={}, root=project, input=input_text)
    return load_node_types().get("read_file").run(input_text, {"path": path}, ctx)


def test_read_file_reads_files_anywhere_but_not_from_the_request(tmp_path):
    outside = tmp_path / "elsewhere.txt"
    outside.write_text("the text")
    # Written in the flow: any file
    assert read_file_step(tmp_path, str(outside)) == "the text"
    # Built from the request: only inside the project, so a message can't read any file
    with pytest.raises(NodeError, match="outside the project"):
        read_file_step(tmp_path, "{input}", input_text=str(outside))
    (tmp_path / "project/inside.txt").write_text("inside")
    assert read_file_step(tmp_path, "{input}", input_text="inside.txt") == "inside"


@needs_pdf
def test_a_flow_can_answer_from_a_pdf(tmp_path):
    pdf = write_pdf(tmp_path / "r.pdf", [["The main theme is water."]])
    team = agents(analyst=["It's about water."])
    flow = Flow(TomlParser().parse_flow_text("ask", f'''
[step.doc]
type = "read_file"
path = "{pdf}"
next = ["analyst"]

[step.analyst]
agent = "analyst"'''), team, load_node_types(), root=tmp_path)
    assert flow.run("what is the main theme?").output == "It's about water."
    assert last_input(team["analyst"]) == ("## Request\n\nwhat is the main theme?\n\n"
                                           "## From doc\n\n[Page 1]\nThe main theme is water.")


def test_a_file_node_without_input_sends_its_file_when_the_deployment_starts(tmp_path):
    (tmp_path / "in.txt").write_text("summarize me")
    team = agents(summarizer=["short"])
    flows = {"s": Flow(TomlParser().parse_flow_text("s", '[step.summarizer]\nagent = "summarizer"'), team)}
    config = TomlParser().parse_deployment_text("d", '''
[file.source]
path = "in.txt"

[flow.s]
input = "source"

[file.out]
path = "out/summary.txt"
input = "s"''')
    Deployment(config, flows, root=tmp_path).run_text_nodes()
    assert last_input(team["summarizer"]) == "summarize me"
    assert (tmp_path / "out/summary.txt").read_text() == "short"


@pytest.mark.parametrize("deployment, message", [
    ('[file.source]\n[flow.f]\ninput = "source"', "set its path"),
    ('[file.source]\npath = "missing.pdf"\n[flow.f]\ninput = "source"', "reads missing.pdf, which doesn't exist"),
    ('[file.source]\npath = "modulus.toml"', "no node takes it as input"),
    ('[text.t]\ntext = "x"\n[file.out]\ninput = "t"\n[flow.f]\ninput = "out"', "writes to its file and has no output"),
])
def test_verify_file_inputs(tmp_path, deployment, message):
    problems = project_problems(tmp_path, {"agents/x.toml": AGENT, "flows/f.toml": '[step.a]\nagent = "x"',
                                           "deployments/d.toml": deployment})
    assert any(message in p for p in problems), problems


def test_the_document_tools(tmp_path, monkeypatch):
    from modulus.cli.commands.init import init_home
    from modulus.core.build import load_function

    init_home(tmp_path / "home")
    monkeypatch.chdir(tmp_path / "home")
    read, find = (load_function(f"functions/documents.{n}") for n in ("read_document", "find_documents"))
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs/report.md").write_text("x" * 50000)
    (tmp_path / "docs/.hidden").mkdir()
    (tmp_path / "docs/.hidden/report.md").write_text("no")
    first = read(str(tmp_path / "docs/report.md"))
    assert first.startswith("report.md: characters 0 to 40000 of 50000 (call read_document again with start=40000")
    assert read(str(tmp_path / "docs/report.md"), start=40000).startswith("report.md: characters 40000 to 50000 of 50000 (this is the end)")
    assert find(str(tmp_path / "docs"), "REPORT").endswith("docs/report.md")
    assert "No documents" in find(str(tmp_path / "docs"), "budget")
