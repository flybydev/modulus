# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Check for multi_file_config_key: AgentConfig.strict works across parser, verify, kinds.js and docs."""
import shutil
import subprocess
import tempfile
from pathlib import Path

from modulus.core.project import load_project
from modulus.core.verify import verify_project

with tempfile.TemporaryDirectory() as tmp:
    root = Path(tmp)
    (root / "modulus.toml").write_text("[vars]\n")
    (root / "agents").mkdir()
    (root / "agents" / "a.toml").write_text(
        '[agent]\nllm = "m"\nstrict = true\n\n[provider.p]\ntype = "ollama"\n\n'
        '[llm.m]\nprovider = "p"\nmodel = "x"\n'
    )
    (root / "agents" / "b.toml").write_text(
        '[agent]\nllm = "m"\n\n[provider.p]\ntype = "ollama"\n\n'
        '[llm.m]\nprovider = "p"\nmodel = "x"\n'
    )
    project = load_project(root)
    assert not project.errors, f"project errors: {project.errors}"
    a_cfg = project.agents["a"]["agent"]
    b_cfg = project.agents["b"]["agent"]
    assert getattr(a_cfg, "strict", None) is True, f"expected strict=True, got {getattr(a_cfg, 'strict', None)!r}"
    assert getattr(b_cfg, "strict", None) is False, f"expected default strict=False, got {getattr(b_cfg, 'strict', None)!r}"

    (root / "agents" / "c.toml").write_text(
        '[agent]\nllm = "m"\nstrict = "yes"\n\n[provider.p]\ntype = "ollama"\n\n'
        '[llm.m]\nprovider = "p"\nmodel = "x"\n'
    )
    bad_project = load_project(root)
    issues = verify_project(bad_project)
    assert any("strict" in str(i).lower() for i in issues), f"verify did not flag non-bool strict: {issues}"

kinds_js = Path("modulus/editor/static/kinds.js")
assert "strict" in kinds_js.read_text(encoding="utf-8"), "kinds.js missing strict field"
if shutil.which("node"):
    node = subprocess.run(["node", "--check", str(kinds_js)], capture_output=True, text=True)
    assert node.returncode == 0, f"kinds.js syntax error:\n{node.stderr}"

docs = Path("docs/agents.md").read_text(encoding="utf-8")
assert "strict" in docs, "docs/agents.md missing strict"
print("ok")
