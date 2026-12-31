# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Which tests a change can affect (code_tools/checks/impact.py): by imports, and by the data and recorded text they read."""
import json
import subprocess

import pytest
from code_tools.checks import impact

from tests.support.tool_parts import code, git_and_checks


def test_the_import_graph_finds_tests_that_reach_a_module_through_others(tmp_path):
    import subprocess as sp

    files = {"src/app/__init__.py": "", "src/app/models.py": "X = 1\n",
             "src/app/api.py": "from .models import X\n", "src/app/cli.py": "from app import api\n",
             "src/app/loose.py": "Y = 2\n", "tests/test_models.py": "from app.models import X\n",
             "tests/test_cli.py": "import app.cli\n", "tests/test_other.py": "import json\n"}
    for name, body in files.items():
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_text(body)
    sp.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    assert impact.module_name("src/app/__init__.py") == "app" and impact.module_name("README.md") is None
    found, uncovered = impact.affected_tests(tmp_path, ["src/app/models.py", "src/app/loose.py"])
    # test_models imports it, test_cli through cli -> api -> models; test_other doesn't reach it
    assert found == ["tests/test_models.py", "tests/test_cli.py"] and uncovered == ["src/app/loose.py"]


def test_the_import_graph_puts_the_tests_nearest_to_any_changed_module_first(tmp_path):
    files = {"app/a.py": "", "app/b.py": "", "app/uses_a.py": "import app.a\n",
             "tests/test_a.py": "import app.a\n", "tests/test_far.py": "import app.uses_a\n",
             "tests/test_b.py": "import app.b\n\n\ndef test_x():\n    pass\n\n\nclass TestB:\n    async def test_y(self):\n"
                                "        pass\n\n    def helper(self):\n        pass\n"}
    for name, body in files.items():
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_text(body)
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    # Not everything the first module reaches before what the second does
    assert impact.affected_tests(tmp_path, ["app/a.py", "app/b.py"]) == \
        (["tests/test_a.py", "tests/test_b.py", "tests/test_far.py"], [])
    assert impact.test_counts(tmp_path) == {"tests/test_a.py": 0, "tests/test_b.py": 2, "tests/test_far.py": 0}


def test_a_new_worktree_parses_only_files_no_worktree_before_it_had(tmp_path, monkeypatch):
    from modulus.core.project import home
    from modulus.core.resources.agent import ORIGIN_WORKSPACE

    files = {"app/a.py": "X = 1\n", "app/uses.py": "from .a import X\n", "tests/test_a.py": "from app import a\n",
             "tests/test_uses.py": "import app.uses\n\n\ndef test_x():\n    pass\n"}
    parsed: list[str] = []
    parse = impact._parse
    monkeypatch.setattr(impact, "_parse", lambda path, data: parsed.append(path) or parse(path, data))

    def tree(name, **changes):
        """What a worktree with these files parses, and the tests a change to app/a.py reaches there."""
        for path, body in {**files, **{k.replace("__", "/") + ".py": v for k, v in changes.items()}}.items():
            (tmp_path / name / path).parent.mkdir(parents=True, exist_ok=True)
            (tmp_path / name / path).write_text(body)
        subprocess.run(["git", "init", "-q"], cwd=tmp_path / name, check=True)
        parsed.clear()
        impact._parsed.clear()      # as in another session
        found = impact.affected_tests(tmp_path / name, ["app/a.py"])
        return sorted(parsed), sorted(found[0])

    both, everything = ["tests/test_a.py", "tests/test_uses.py"], sorted(files)
    token = ORIGIN_WORKSPACE.set(str(tmp_path / "checkout"))
    try:
        assert tree("one") == (everything, both)
        assert tree("two") == ([], both)
        # Another content is another answer; the same content under another path is one too (its relative imports)
        assert tree("three", app__uses="Y = 1\n") == (["app/uses.py"], ["tests/test_a.py"])
        assert tree("four", other__uses="from .a import X\n")[0] == ["app/uses.py", "other/uses.py"]
        [kept] = (home() / ".modulus" / "python-imports").iterdir()
        # Damaged in a way that's still JSON, or cut off: none of it is believed
        for damage in (lambda data: data.replace(b"app.a", b"app.b"), lambda data: data[:-20], lambda data: b""):
            tree("one")
            kept.write_bytes(damage(kept.read_bytes()))
            assert tree("two") == (everything, both)
        # So is nothing that another version of the parsing code kept
        monkeypatch.setattr(impact, "_READER", b"newer")
        assert tree("two") == (everything, both)
        # What can't be parsed isn't kept, and other checkouts' files don't pile up
        assert tree("five", app__uses="def (\n")[0] == tree("five", app__uses="def (\n")[0] == ["app/uses.py"]
        monkeypatch.setattr(impact, "KEEP_SAVED", 1)
        ORIGIN_WORKSPACE.set(str(tmp_path / "another"))
        tree("one")
        assert [f.name for f in kept.parent.iterdir()] != [kept.name] and len(list(kept.parent.iterdir())) == 1
    finally:
        ORIGIN_WORKSPACE.reset(token)


TOOLS = '''from registry import function


@function("Bring your branch up to date, "
          "and say \\"done\\".")
def update(action):
    """Not told to anyone."""
    return action
'''


@pytest.mark.parametrize("old, new, affected", [
    ("Bring your branch up to date", "Bring the branch up to date", True),      # its description, in the golden file
    ("def update(action)", "def update(action, force=False)", True),            # its parameters
    ("def update(action)", "def renew(action)", True),
    ("Not told to anyone.", "Told to no one at all.", False),                    # a text no data file has
    ("return action", "return action or None", False),                          # how it works
])
def test_tests_that_read_a_data_file_naming_what_changed_are_related(repo, old, new, affected):
    """No import leads from the tests to the tools: they are loaded by path, as plugins and an agent's tools are."""
    from types import SimpleNamespace

    golden = {"tools": [{"name": "update", "description": 'Bring your branch up to date, and say "done".'}]}
    files = {"plugins/tools.py": TOOLS, "tests/golden/ui/surface.json": json.dumps(golden),
             "tests/golden/llm/other.json": '{"text": "nothing of it"}',
             "tests/test_surface.py": "GOLDEN = 'surface.json'\n", "tests/test_llm.py": "GOLDEN = 'other.json'\n"}
    for name, body in files.items():
        (repo / name).parent.mkdir(parents=True, exist_ok=True)
        (repo / name).write_text(body)
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-qm", "tools"], cwd=repo, check=True)
    code("baseline")("change the tool", SimpleNamespace(outputs={}, step="baseline"))
    (repo / "plugins/tools.py").write_text(TOOLS.replace(old, new))
    found, gap = git_and_checks.related_selection(["plugins/tools.py"])
    assert found == (["tests/test_surface.py"] if affected else [])
    assert gap == "no test imports plugins/tools.py"       # they don't vouch for the rest of the module


@pytest.mark.parametrize("data, test", [
    ("tests/golden/ui/screen_80x24.txt", "DIR = Path('golden') / 'ui'\n"),       # the name is put together
    ("tests/__snapshots__/test_it.ambr", "def test_it(snapshot): ...\n"),        # syrupy
    ("tests/test_it/test_menu.yml", "def test_menu(data_regression): ...\n"),    # pytest-regressions
])
def test_the_tests_that_read_a_snapshot_are_found_by_its_folder_or_their_own_name(repo, data, test):
    for name, body in {"pkg/menu.py": "TITLE = 'Choose a colour now'\n", data: "> Choose a colour now <\n",
                       "tests/test_it.py": test}.items():
        (repo / name).parent.mkdir(parents=True, exist_ok=True)
        (repo / name).write_text(body)
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-qm", "menu"], cwd=repo, check=True)
    (repo / "pkg/menu.py").write_text("TITLE = 'Choose a color now'\n")
    assert list(impact.recorded_tests(repo, "HEAD", ["pkg/menu.py"])) == ["tests/test_it.py"]
    # Moved to another module, the text is still there
    (repo / "pkg/menu.py").write_text("")
    (repo / "pkg/titles.py").write_text("TITLE = 'Choose a colour now'\n")
    assert list(impact.recorded_tests(repo, "HEAD", ["pkg/menu.py", "pkg/titles.py"])) == []


@pytest.mark.parametrize("old, new, related", [
    # An argument's description: only the file that has the text, not each one with a tool of that name
    ("Regular expression to look for", "What to look for", ["tests/test_surface.py"]),
    # Its type: those too, but of the tests that name a folder of the file, only the ones that name the most
    ("Annotated[str,", "Annotated[bytes,", ["tests/test_llm.py", "tests/test_surface.py"]),
])
def test_data_files_with_a_common_name_in_them_do_not_make_every_test_related(repo, old, new, related):
    tool = 'def find(pattern: Annotated[str, "Regular expression to look for"]):\n    return pattern\n'
    files = {"plugins/tools.py": tool,
             "tests/golden/ui/surface.json": '{"name": "find", "pattern": "Regular expression to look for"}',
             "tests/golden/llm/openai/call.json": '{"call": "find"}',
             "tests/test_surface.py": "GOLDEN = 'surface.json'\n",
             "tests/test_llm.py": "DIR = Path('golden') / 'llm' / 'openai'\n",
             "tests/test_models.py": "PROVIDER = 'openai'\n"}
    for name, body in files.items():
        (repo / name).parent.mkdir(parents=True, exist_ok=True)
        (repo / name).write_text(body)
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-qm", "tools"], cwd=repo, check=True)
    (repo / "plugins/tools.py").write_text(tool.replace(old, new))
    assert sorted(impact.recorded_tests(repo, "HEAD", ["plugins/tools.py"])) == related


HELP = 'Hand a \\"well-defined\\" change to a cheaper agent'
SAID = 'Hand a "well-defined" change to a cheaper agent'
READS_IT = ("def test_other():\n    pass\n\n\nclass TestSurface:\n    def test_tools(self):\n"
            "        assert open('tests/golden/surface.json')\n")


@pytest.mark.parametrize("name, body, new", [
    ("agents/lead.toml", f'[tool.delegate]\ndescription = "{HELP}"\n', "Give"),
    ("agents/lead.toml", 'help = """Hand a "well-defined" change \\\n    to a cheaper agent"""\n', "Give"),
    ("agents/lead.toml", f'help = """{SAID}\n\nMore of it."""\n', "Give"),
    ("agents/lead.json", f'{{"tools": [{{"name": "delegate", "description": "{HELP}"}}]}}', "Give"),
    ("agents/lead.yaml", f"tools:\n  - description: {SAID}\n", "Give"),
    ("agents/lead.yml", f'help: "{HELP}"  # said to the model\n', "Give"),
    ("agents/lead.prompt", f"# Tools\n\n  {SAID}\n", "Give"),
    ("app/prompts/lead.md", f"{SAID}\n", "Give"),
])
def test_a_changed_text_of_a_settings_or_prompt_file_finds_the_tests_of_what_recorded_it(repo, name, body, new):
    _commit_files(repo, {name: body, "tests/golden/surface.json": json.dumps({"help": SAID}),
                   "tests/golden/other.json": '{"help": "nothing of it"}', "tests/test_surface.py": READS_IT,
                   "tests/test_other.py": "def test_it():\n    open('other.json')\n"})
    assert impact.recorded_tests(repo, "HEAD", [name]) == {}
    (repo / name).write_text(body + "\n")
    assert impact.recorded_tests(repo, "HEAD", [name]) == {}        # the text is still there
    (repo / name).write_text(body.replace("Hand", new))
    # Only the function that names the recorded file
    assert impact.recorded_tests(repo, "HEAD", [name]) == {"tests/test_surface.py": ["tests/test_surface.py::TestSurface::test_tools"]}
    (repo / name).unlink()
    assert list(impact.recorded_tests(repo, "HEAD", [name])) == ["tests/test_surface.py"]


@pytest.mark.parametrize("reader", [
    "GOLDEN = 'surface.json'\n\n\ndef test_tools():\n    assert GOLDEN\n",          # named outside the test functions
    "class Tools:\n    def test_tools(self):\n        open('surface.json')\n",       # not a class pytest collects
    "@pytest.fixture\ndef test_data():\n    return open('surface.json')\n",         # nor a test
])
def test_the_whole_test_file_reads_what_none_of_its_functions_names(repo, reader):
    _commit_files(repo, {"lead.toml": f'help = "{HELP}"\n', "tests/golden/surface.json": json.dumps(SAID),
                   "tests/test_surface.py": reader})
    (repo / "lead.toml").write_text("")
    assert impact.recorded_tests(repo, "HEAD", ["lead.toml"]) == {"tests/test_surface.py": []}


def test_a_short_text_finds_no_recorded_file_and_a_rare_one_comes_before_a_common_one(repo):
    common = "The same words in every record"
    records = {f"tests/golden/r{i}.txt": f"on\nquick\n{common}\n" for i in range(5)}
    readers = {f"tests/test_r{i}.py": f"def test_it():\n    open('r{i}.txt')\n" for i in range(5)}
    before = f'mode = "quick"\non = "on"\nsaid = "{common}"\nhelp = "{HELP}"\n'
    _commit_files(repo, {**records, **readers, "lead.toml": before, "tests/golden/z.txt": f"{common}\n{SAID}\n",
                   "tests/test_z.py": "def test_it():\n    open('z.txt')\n"})
    (repo / "lead.toml").write_text(before.replace("quick", "slow").replace('"on"', '"off"'))
    assert impact.recorded_tests(repo, "HEAD", ["lead.toml"]) == {}
    (repo / "lead.toml").write_text("")
    found = list(impact.recorded_tests(repo, "HEAD", ["lead.toml"]))
    assert found[0] == "tests/test_z.py" and sorted(found[1:]) == sorted(readers)


def test_of_too_many_changed_texts_the_values_are_looked_for_before_the_lines(repo, monkeypatch):
    monkeypatch.setattr(impact, "MAX_TEXTS", 1)
    _commit_files(repo, {"lead.toml": f'help = "{HELP}"\n', "tests/golden/surface.json": json.dumps(SAID),
                   "tests/test_surface.py": READS_IT})
    (repo / "lead.toml").write_text("")
    assert list(impact.recorded_tests(repo, "HEAD", ["lead.toml"])) == ["tests/test_surface.py"]


def test_a_changed_record_does_not_hide_a_text_it_still_has(repo):
    _commit_files(repo, {"lead.toml": f'help = "{HELP}"\n', "golden/surface.json": json.dumps({"help": SAID, "n": 1}),
                   "tests/test_surface.py": READS_IT})
    (repo / "lead.toml").write_text("")
    (repo / "golden/surface.json").write_text(json.dumps({"help": SAID, "n": 2}))
    assert list(impact.recorded_tests(repo, "HEAD", ["lead.toml", "golden/surface.json"])) == ["tests/test_surface.py"]


def test_unreadable_and_huge_files_are_passed_over(repo, monkeypatch):
    reads = "def test_it():\n    open('{}')\n"
    _commit_files(repo, {"lead.toml": f'help = "{HELP}"\n', "broken.toml": "x = 1\n", "huge.json": f'"{SAID * 40}"',
                   "tests/golden/good.txt": SAID, "tests/golden/huge.txt": SAID + " " * 900,
                   "tests/golden/broken.txt": "", "tests/golden/gone.txt": SAID,
                   **{f"tests/test_{n}.py": reads.format(f"{n}.txt") for n in ("good", "huge", "broken", "gone")}})
    monkeypatch.setattr(impact, "DATA_FILE_BYTES", 500)
    (repo / "tests/golden/broken.txt").write_bytes(b"\xff\xfe" + SAID.encode())
    (repo / "tests/golden/gone.txt").unlink()
    (repo / "broken.toml").write_bytes(b"\xff\xfe\x00")
    (repo / "lead.toml").write_text("")
    changed = ["broken.toml", "huge.json", "lead.toml", "never/was.toml"]
    assert list(impact.recorded_tests(repo, "HEAD", changed)) == ["tests/test_good.py"]


def _commit_files(repo, files):
    for name, body in files.items():
        (repo / name).parent.mkdir(parents=True, exist_ok=True)
        (repo / name).write_text(body)
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-qm", "files"], cwd=repo, check=True)
