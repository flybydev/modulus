# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
Skills (modulus.core.skills): SKILL.md folders an agent sees by name and description, and loads when it needs one.
"""
import importlib.util
from pathlib import Path

import pytest

from modulus.core.project import HOME_ENV
from modulus.core.resources.agent import Agent
from modulus.core.skills import SkillError, SkillSet, available, read_skill

from modulus.core.resources.llm.messages import LLMResponse, ToolCall

from tests.test_memory import ScriptedLLM


def load(name):
    return LLMResponse(text="", tool_calls=[ToolCall(id="1", name="load_skill", arguments={"name": name})])

RELEASE = """---
name: release
description: Cut a release of this repository. Use when asked to release or publish.
---

1. Run `python {skill_dir}/bump.py patch`.
2. Add the changes since the last tag to CHANGELOG.md.
"""


def skill(folder: Path, name: str, text: str = None, files=()) -> Path:
    path = folder / name
    path.mkdir(parents=True, exist_ok=True)
    (path / "SKILL.md").write_text(text if text is not None else RELEASE.replace("release", name, 1))
    for extra in files:
        (path / extra).write_text("...")
    return path


@pytest.fixture
def home(tmp_path, monkeypatch):
    home = tmp_path / "home"
    (home / "skills").mkdir(parents=True)
    monkeypatch.setenv(HOME_ENV, str(home))
    return home


def test_a_skill_is_read_from_its_folder(tmp_path):
    folder = skill(tmp_path, "release", RELEASE, files=["bump.py"])
    found = read_skill(folder)
    assert found.name == "release" and found.description.startswith("Cut a release")
    assert found.body.startswith("1. Run") and found.files() == ["bump.py"]
    # Block scalars and quotes in the frontmatter
    skill(tmp_path, "notes", '---\nname: "notes"\ndescription: >\n  Keeps notes,\n  when asked.\nlicense: MIT\n---\nDo it.\n')
    assert read_skill(tmp_path / "notes").description == "Keeps notes, when asked."


@pytest.mark.parametrize("text, problem", [
    ("Just instructions", "doesn't start with frontmatter"),
    ("---\ndescription: d\n---\nbody", "has no name"),
    ("---\nname: x\n---\nbody", "has no description"),
    ("---\nname: Bad_Name\ndescription: d\n---\nbody", "lowercase letters, digits and hyphens"),
    ("---\nname: other\ndescription: d\n---\nbody", "isn't its folder's name"),
    ("---\nname: x\ndescription: d\n---\n", "no instructions"),
    ("---\nname: x\ndescription: " + "d" * 1100 + "\n---\nbody", "keep it under 1024"),
    pytest.param(
        "---\nname: [x\n---\nbody",
        "isn't valid YAML",
        marks=pytest.mark.skipif(importlib.util.find_spec("yaml") is None, reason="PyYAML not installed"),
    ),
])
def test_skills_that_cant_be_used_say_why(tmp_path, text, problem):
    folder = skill(tmp_path, "x", text)
    with pytest.raises(SkillError, match=problem.replace("(", r"\(")):
        read_skill(folder)


def test_a_project_skill_wins_over_the_home_ones_and_a_workspace_one_over_both(tmp_path, home, monkeypatch):
    project = tmp_path / "project"
    skill(home / "skills", "release", RELEASE.replace("Cut a release", "Home release"))
    skill(home / "skills", "pdf")
    skill(project / "skills", "release", RELEASE.replace("Cut a release", "Project release"))
    repo = tmp_path / "repo"
    skill(repo / ".modulus" / "skills", "release", RELEASE.replace("Cut a release", "Repo release"))
    monkeypatch.setenv("MODULUS_CWD", str(repo))
    assert available(project)["release"].description.startswith("Project release")
    assert set(available(project)) == {"release", "pdf"}
    assert available(project, ["@cwd/.modulus/skills"])["release"].description.startswith("Repo release")


def test_an_agent_sees_names_and_descriptions_and_loads_a_skill_when_it_needs_one(tmp_path, home, monkeypatch):
    project = tmp_path / "project"
    folder = skill(project / "skills", "release", RELEASE, files=["bump.py"])
    skill(project / "skills", "pdf")
    monkeypatch.chdir(project)
    agent = Agent("a", ScriptedLLM(load("release"), "Released 1.2.4"),
                  skills=SkillSet(Path("."), ["release"]))
    assert agent.message("release a patch") == "Released 1.2.4"
    system = agent.llm.systems[0]
    assert "## Skills" in system and "- release: Cut a release" in system
    assert "pdf" not in system and "1. Run" not in system           # only the chosen ones, and only their descriptions
    loaded = agent.last_tool_calls[0].result
    assert loaded.startswith("# Skill: release") and f"python {folder.resolve()}/bump.py patch" in loaded
    assert "- bump.py" in loaded

    # A new skill, or an edit, is picked up on the next request
    every = Agent("b", ScriptedLLM("ok", "ok"), skills=SkillSet(Path("."), "all"))
    every.message("hi")
    skill(project / "skills", "deploy")
    every.message("hi")
    assert "- deploy:" not in every.llm.systems[0] and "- deploy:" in every.llm.systems[1]
    unknown = Agent("c", ScriptedLLM(load("nope"), "fine"), skills=SkillSet(Path("."), "all"))
    unknown.message("go")
    assert "there's no skill 'nope'" in unknown.last_tool_calls[0].result


def test_verify_checks_skill_folders_and_the_agents_that_use_them(tmp_path, home, monkeypatch):
    from tests.test_flow import project_problems

    project = tmp_path / "project"
    skill(project / "skills", "release")
    (project / "skills" / "broken").mkdir(parents=True)
    (project / "skills" / "broken" / "SKILLS.md").write_text(RELEASE)
    skill(home / "skills", "bad", "---\nname: bad\n---\nbody")
    agent = ('[agent]\nllm = "m"\nskills = {}\n[provider.p]\ntype = "ollama"\n[llm.m]\nprovider = "p"\nmodel = "x"\n')
    monkeypatch.chdir(tmp_path)
    (project).mkdir(exist_ok=True)
    monkeypatch.chdir(project)
    problems = project_problems(project, {"agents/x.toml": agent.format('["release", "missing"]'),
                                          "agents/y.toml": agent.format('"some"'),
                                          "flows/f.toml": '[step.a]\nagent = "x"'})
    text = "\n".join(problems)
    assert "skills/broken/SKILL.md: has SKILLS.md instead of SKILL.md: rename it" in text
    assert "bad/SKILL.md: its frontmatter has no description" in text
    assert "Agent's skills names 'missing', which isn't a skill" in text and "'release'" not in text.split("missing")[0][-40:]
    assert "agents/y.toml: Agent's skills should be \"all\" or a list of skill names" in text


def test_an_agent_file_with_skills_builds_an_agent_that_can_load_them(tmp_path, home, monkeypatch):
    from modulus.core.build import build_flows
    from modulus.core.project import load_project

    skill(home / "skills", "release")
    for path, text in {"modulus.toml": "", "flows/f.toml": '[step.a]\nagent = "x"',
                       "agents/x.toml": '[agent]\nllm = "m"\nskills = "all"\n[provider.p]\ntype = "ollama"\n'
                                        '[llm.m]\nprovider = "p"\nmodel = "x"\n'}.items():
        (tmp_path / path).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / path).write_text(text)
    monkeypatch.chdir(tmp_path)
    flows, _, _ = build_flows(load_project(tmp_path), ["f"])
    agent = flows["f"].agents["x"]
    assert "load_skill" in agent.tools and "- release:" in agent._system_prompt(None)
