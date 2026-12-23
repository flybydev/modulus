# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""A provider's type and a model taken from [vars] or the environment, and the folder a command started in."""
import os

from typer.testing import CliRunner

from modulus.cli.commands.verify import verify_project
from modulus.cli.main import app
from modulus.core.project import load_project

AGENT = """[agent]
llm = "main"

[provider.p]
type = "@var:PROVIDER"
api_key = "x"

[llm.main]
provider = "p"
model = "@var:MODEL_STRONG"

[embedding.e]
provider = "p"
model = "@env:TEST_EMBED_MODEL"
"""


def project(tmp_path, vars_text):
    (tmp_path / "modulus.toml").write_text(f"[vars]\n{vars_text}")
    (tmp_path / "agents").mkdir()
    (tmp_path / "agents" / "lead.toml").write_text(AGENT)
    return load_project(tmp_path)


def test_type_and_models_come_from_vars_and_the_environment(tmp_path, monkeypatch):
    monkeypatch.setenv("TEST_EMBED_MODEL", "gemini-embedding-001")
    p = project(tmp_path, 'PROVIDER = "gemini"\nMODEL_STRONG = "gemini-3.1-pro-preview"\n')
    blocks = p.agents["lead"]
    assert blocks["provider"]["p"].type == "gemini"
    assert blocks["llm"]["main"].model == "gemini-3.1-pro-preview"
    assert blocks["embedding"]["e"].model == "gemini-embedding-001"
    assert verify_project(p) == []


def test_missing_references_are_reported_by_name(tmp_path, monkeypatch):
    monkeypatch.delenv("TEST_EMBED_MODEL", raising=False)
    problems = "\n".join(verify_project(project(tmp_path, "")))
    assert "type = \"@var:PROVIDER\", but modulus.toml's [vars] has no PROVIDER" in problems
    assert "model = \"@var:MODEL_STRONG\", but modulus.toml's [vars] has no MODEL_STRONG" in problems
    assert "the environment variable TEST_EMBED_MODEL isn't set" in problems


def test_commands_remember_the_folder_they_started_in(tmp_path, monkeypatch):
    (tmp_path / "proj").mkdir()
    (tmp_path / "proj" / "modulus.toml").write_text("[vars]\n")
    (tmp_path / "repo").mkdir()
    monkeypatch.chdir(tmp_path / "repo")
    monkeypatch.delenv("MODULUS_CWD", raising=False)
    CliRunner().invoke(app, ["--project", str(tmp_path / "proj"), "verify"])
    assert os.environ["MODULUS_CWD"] == str(tmp_path / "repo")
    assert os.getcwd() == str(tmp_path / "proj")


def test_vertex_without_a_project_is_caught_before_anything_runs(tmp_path, monkeypatch):
    monkeypatch.delenv("GOOGLE_CLOUD_PROJECT", raising=False)
    agent = AGENT.replace('api_key = "x"\n', 'project = "@var:GCP_PROJECT"\n').replace("[embedding.e]", "[embedding.unused]")
    (tmp_path / "modulus.toml").write_text('[vars]\nPROVIDER = "vertex"\nMODEL_STRONG = "m"\nGCP_PROJECT = ""\n')
    (tmp_path / "agents").mkdir()
    (tmp_path / "agents" / "lead.toml").write_text(agent)
    monkeypatch.setenv("TEST_EMBED_MODEL", "e")
    problems = "\n".join(verify_project(load_project(tmp_path)))
    assert "needs a Google Cloud project: set project (GCP_PROJECT in modulus.toml)" in problems

    (tmp_path / "modulus.toml").write_text('[vars]\nPROVIDER = "vertex"\nMODEL_STRONG = "m"\nGCP_PROJECT = "p"\n')
    assert not any("Google Cloud project" in p for p in verify_project(load_project(tmp_path)))


def test_init_takes_the_google_cloud_project_from_the_credentials(tmp_path, monkeypatch):
    import json

    from modulus.cli.commands.init import init_home

    monkeypatch.delenv("GOOGLE_CLOUD_PROJECT", raising=False)
    gcloud = tmp_path / "gcloud"
    gcloud.mkdir()
    (gcloud / "application_default_credentials.json").write_text(json.dumps({"quota_project_id": "my-proj"}))
    monkeypatch.setenv("CLOUDSDK_CONFIG", str(gcloud))
    init_home(tmp_path / "home")
    assert 'GCP_PROJECT = "my-proj"' in (tmp_path / "home" / "modulus.toml").read_text()


def test_profile_overlays_vars_and_chained_references(tmp_path, monkeypatch):
    monkeypatch.setenv("TEST_EMBED_MODEL", "embed-1")
    (tmp_path / "modulus.toml").write_text(
        '[vars]\n'
        'PROVIDER = "openai"\n'
        'PROVIDER_STRONG = "@var:PROVIDER"\n'
        'MODEL_STRONG = "gpt-5"\n'
        '\n'
        '[profile.gemini]\n'
        'PROVIDER = "gemini"\n'
        'MODEL_STRONG = "gemini-4-carbon"\n'
        '\n'
        '[profile.mix]\n'
        'PROVIDER_STRONG = "anthropic"\n'
        'MODEL_STRONG = "claude-opus-5-5"\n'
    )
    (tmp_path / "agents").mkdir()
    (tmp_path / "agents" / "lead.toml").write_text(
        AGENT.replace('type = "@var:PROVIDER"', 'type = "@var:PROVIDER_STRONG"')
    )

    default = load_project(tmp_path)
    assert default.active_profile is None
    assert default.agents["lead"]["provider"]["p"].type == "openai"
    assert default.agents["lead"]["llm"]["main"].model == "gpt-5"

    gemini = load_project(tmp_path, profile="gemini")
    assert gemini.active_profile == "gemini"
    assert gemini.agents["lead"]["provider"]["p"].type == "gemini"
    assert gemini.agents["lead"]["llm"]["main"].model == "gemini-4-carbon"

    mix = load_project(tmp_path, profile="mix")
    assert mix.active_profile == "mix"
    assert mix.agents["lead"]["provider"]["p"].type == "anthropic"
    assert mix.agents["lead"]["llm"]["main"].model == "claude-opus-5-5"


def test_unknown_profile_raises_with_available_names(tmp_path):
    import pytest
    (tmp_path / "modulus.toml").write_text('[vars]\nX = "1"\n[profile.fast]\nX = "2"\n')
    with pytest.raises(ValueError, match="Unknown profile 'missing'.*available: fast"):
        load_project(tmp_path, profile="missing")


def test_live_deployment_and_terminal_profile_switching(tmp_path):
    from io import StringIO

    from rich.console import Console

    from modulus.core.live import LiveDeployment
    from modulus.core.resources.runtime.terminal import TerminalChat

    (tmp_path / "modulus.toml").write_text(
        '[vars]\n'
        'GREETING = "hi"\n'
        '\n'
        '[profile.formal]\n'
        'GREETING = "hello"\n'
    )
    (tmp_path / "flows").mkdir()
    (tmp_path / "flows" / "main.toml").write_text(
        '[flow]\n'
        'description = "echo"\n'
        '[node.say]\n'
        'type = "template"\n'
        'template = "{input}"\n'
    )
    (tmp_path / "flows" / "app.toml").write_text(
        '[node.chat]\n'
        'type = "terminal.chat"\n'
        'next = ["main"]\n'
        '[node.main]\n'
        'flow = "main"\n'
        'next = ["answer"]\n'
        '[node.answer]\n'
        'type = "terminal.reply"\n'
    )

    live = LiveDeployment("app", tmp_path)
    live.start()
    assert live.profile is None
    assert "formal" in live.profiles()

    out = StringIO()
    chat = TerminalChat(live, "chat", session_id="s1")
    chat.console = Console(file=out, force_terminal=False, color_system=None)

    assert chat.handle("/profile") is True
    assert "Active profile: default" in out.getvalue()
    assert "formal" in out.getvalue()

    assert chat.handle("/profile formal") is True
    assert live.profile == "formal"
    assert "Switched to profile 'formal'" in out.getvalue()

    assert chat.handle("/profile missing") is True
    assert live.profile == "formal"
    assert "Unknown profile 'missing'" in out.getvalue()

    assert chat.handle("/profile default") is True
    assert live.profile is None
    assert "Switched to default profile" in out.getvalue()


def test_cli_run_rejects_unknown_profile(tmp_path):
    (tmp_path / "modulus.toml").write_text('[vars]\nX = "1"\n')
    result = CliRunner().invoke(app, ["--project", str(tmp_path), "run", "--profile", "nope"])
    assert result.exit_code == 1
    assert "Unknown profile 'nope'" in result.output


def test_profile_reports_modulus_toml_parse_error_instead_of_unknown_profile(tmp_path):
    import pytest
    (tmp_path / "modulus.toml").write_text('[vars]\nX = "1"\n[profile.bad]\nNUM = 123\n')
    with pytest.raises(ValueError, match=r"modulus\.toml:.*\[profile\.bad\]"):
        load_project(tmp_path, profile="bad")


def test_home_profiles_override_explicit_tier_providers(tmp_path):
    from modulus.cli.commands.init import init_home

    home = tmp_path / "home"
    init_home(home)
    # Simulate run_setup having written literal provider names for each tier
    settings = (home / "modulus.toml").read_text()
    for tier in ("PROVIDER_CHEAP", "PROVIDER_MID", "PROVIDER_STRONG"):
        settings = settings.replace(f'{tier} = "@var:PROVIDER"', f'{tier} = "anthropic"')
    (home / "modulus.toml").write_text(settings)

    project = load_project(home, profile="gemini")
    for name in ("code", "code_quick", "code_ask", "code_explore", "code_worker", "code_review"):
        provider = next(iter(project.agents[name]["provider"].values()))
        assert provider.type == "vertex", f"{name} kept provider {provider.type}"


def test_merge_settings_adds_profile_tables_to_existing_home(tmp_path):
    from modulus.cli.commands.init import HOME_TEMPLATE, merge_settings

    template = (HOME_TEMPLATE / "modulus.toml").read_text()
    old = '[vars]\nPROVIDER = "anthropic"\n\n[prices]\n"m" = { input = 1.0, output = 2.0 }\n\n[setup]\ntitle = "t"\n'
    merged, added = merge_settings(old, template)
    assert "[profile.*]" in added
    assert "[profile.gemini]" in merged
    assert "[profile.claude]" in merged


def test_terminal_profile_masks_raw_secrets(tmp_path):
    from io import StringIO

    from rich.console import Console

    from modulus.core.live import LiveDeployment
    from modulus.core.resources.runtime.terminal import TerminalChat

    (tmp_path / "modulus.toml").write_text(
        '[vars]\nX = "1"\n'
        '[profile.secret]\n'
        'OPENAI_API_KEY = "sk-super-secret"\n'
        'ANTHROPIC_API_KEY = "@env:ANTHROPIC_API_KEY"\n'
    )
    (tmp_path / "flows").mkdir()
    (tmp_path / "flows" / "main.toml").write_text('[node.say]\ntype = "template"\ntemplate = "{input}"\n')
    (tmp_path / "flows" / "app.toml").write_text(
        '[node.chat]\ntype = "terminal.chat"\nnext = ["main"]\n[node.main]\nflow = "main"\nnext = ["answer"]\n'
        '[node.answer]\ntype = "terminal.reply"\n'
    )

    live = LiveDeployment("app", tmp_path)
    live.start()
    out = StringIO()
    chat = TerminalChat(live, "chat", session_id="s1")
    chat.console = Console(file=out, force_terminal=False, color_system=None)

    chat.handle("/profile")
    text = out.getvalue()
    assert "sk-super-secret" not in text
    assert "OPENAI_API_KEY=***" in text
    assert "ANTHROPIC_API_KEY=@env:ANTHROPIC_API_KEY" in text


def test_home_profile_provider_base_url_reaches_built_providers(tmp_path):
    from modulus.cli.commands.init import init_home
    from modulus.core.build import build_providers

    home = tmp_path / "home"
    init_home(home)
    settings = (home / "modulus.toml").read_text()
    settings += (
        "\n[profile.internal]\n"
        'PROVIDER = "vllm"\n'
        'PROVIDER_CHEAP = "vllm"\n'
        'PROVIDER_MID = "vllm"\n'
        'PROVIDER_STRONG = "vllm"\n'
        'PROVIDER_BASE_URL = "http://gpu-box:8000/v1"\n'
        'VLLM_API_KEY = "test-key"\n'
    )
    (home / "modulus.toml").write_text(settings)

    project = load_project(home, profile="internal")
    agents = (
        "code",
        "code_quick",
        "code_ask",
        "code_explore",
        "code_worker",
        "code_review",
        "code_triage",
        "flow",
        "flow_review",
    )
    for name in agents:
        providers = build_providers({**project.agents[name], "vars": {"vars": project.vars}})
        assert providers, f"{name} has no providers"
        for pname, provider in providers.items():
            assert provider.base_url == "http://gpu-box:8000/v1", f"{name}.{pname} got {provider.base_url!r}"


def test_build_providers_drops_empty_base_url(tmp_path):
    from modulus.cli.commands.init import init_home
    from modulus.core.build import build_providers

    home = tmp_path / "home"
    init_home(home)
    settings = (home / "modulus.toml").read_text()
    settings += (
        "\n[profile.openai_default]\n"
        'PROVIDER = "openai"\n'
        'PROVIDER_CHEAP = "openai"\n'
        'PROVIDER_MID = "openai"\n'
        'PROVIDER_STRONG = "openai"\n'
        'OPENAI_API_KEY = "sk-test"\n'
    )
    (home / "modulus.toml").write_text(settings)

    project = load_project(home, profile="openai_default")
    providers = build_providers({**project.agents["code"], "vars": {"vars": project.vars}})
    for pname, provider in providers.items():
        assert "base_url" not in provider.params, f"code.{pname} kept empty base_url: {provider.params!r}"


def test_home_profile_per_tier_base_url_keeps_hosted_tiers_on_their_own_address(tmp_path):
    # A mixed profile: the cheap tier on a local vLLM server, the others on a hosted provider
    from modulus.cli.commands.init import init_home
    from modulus.core.build import build_providers

    home = tmp_path / "home"
    init_home(home)
    settings = (home / "modulus.toml").read_text()
    settings += (
        "\n[profile.mixed]\n"
        'PROVIDER_CHEAP = "vllm"\n'
        'PROVIDER_MID = "openai"\n'
        'PROVIDER_STRONG = "openai"\n'
        'PROVIDER_BASE_URL_CHEAP = "http://gpu-box:8000/v1"\n'
        'VLLM_API_KEY = "test-key"\n'
        'OPENAI_API_KEY = "sk-test"\n'
    )
    (home / "modulus.toml").write_text(settings)

    project = load_project(home, profile="mixed")
    seen = set()
    for name in ("code", "code_quick", "code_ask", "code_explore", "code_worker", "code_review",
                 "code_triage", "flow", "flow_review"):
        providers = build_providers({**project.agents[name], "vars": {"vars": project.vars}})
        for pname, provider in providers.items():
            kind = type(provider).__name__
            seen.add(kind)
            if kind == "VLLMProvider":
                assert provider.base_url == "http://gpu-box:8000/v1", f"{name}.{pname} got {provider.base_url!r}"
            else:
                assert "base_url" not in provider.params, f"{name}.{pname} kept a base_url: {provider.params!r}"
    assert seen == {"VLLMProvider", "OpenAIProvider"}


def test_a_prompt_gets_its_model_familys_addendum(tmp_path, monkeypatch):
    from modulus.core.build import load_prompt, model_family

    monkeypatch.chdir(tmp_path)
    (tmp_path / "prompts").mkdir()
    (tmp_path / "prompts/code.prompt").write_text("You change code.\n")
    (tmp_path / "prompts/code.gemini.prompt").write_text("Read a file before you edit it.\n")
    assert model_family("gemini-4-neon") == "gemini" and model_family("claude-opus-5-6") == "claude"
    assert model_family("qwen4-35b-a3b") == "qwen" and model_family("gpt-5.2") == "gpt"
    assert model_family("models/llama-4:70b") == "llama"
    with_addendum = load_prompt("@file:prompts/code.prompt", model="gemini-4-neon")
    assert with_addendum.startswith("You change code.") and with_addendum.rstrip().endswith("before you edit it.")
    assert load_prompt("@file:prompts/code.prompt", model="claude-opus-5-6") == "You change code.\n"
    assert load_prompt("Inline prompt", model="gemini-4-neon") == "Inline prompt"
