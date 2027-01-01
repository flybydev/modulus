# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
The questions `modulus run` asks the first time a project with a [setup] table runs (and with --setup):
which providers to use, how Modulus finds each one's key or sign-in, which model each of the project's
tiers runs, and how hard the models think. The answers go in the project's modulus.toml [vars], which
its agents read (`model = "@var:MODEL_STRONG"`). The home project's code is set up this way:

    [setup]
    title = "Modulus code"
    done = "CODE_SETUP"                  # the var set once it's answered
    tiers = [{ name = "STRONG", job = "the reviewer: careful judgment" }, { name = "FAST", like = "CHEAP", job = "routing" }]
    efforts = [{ label = "Balanced", values = { EFFORT_STRONG = "", EFFORT_CHEAP = "low" } }]

Keys stay private. modulus.toml only records where a key is: an environment variable, a file the
user already has (a key file, or one variable of a .env file), or a file setup writes when the user
types the key (hidden as they type) to .secrets/ in the home project, readable only by them. A key
is never printed, and goes only to its provider, for the check that it works (listing models, which
costs nothing) and for the agents' requests.
"""
import getpass
import os
import tomllib
from collections.abc import Callable
from pathlib import Path

from modulus.core import setup_detect
from modulus.core.setup_detect import (
    PROVIDERS,
    SECRETS_DIR,
    TIERS,
    _current_vars,
    check_provider,
    local_models,
    save_secret,
    setup_config,
)
from modulus.core.text import numbered


class Ask:
    """Questions in the terminal. `read` stands in for input() in tests, `secret` for getpass()."""

    def __init__(self, read: Callable[[str], str] = input, secret: Callable[[str], str] = getpass.getpass,
                 say: Callable[[str], None] = print):
        self.read, self.secret, self.say = read, secret, say

    def choice(self, question: str, options: list[str], default: int = 1) -> int:
        """One of the options, by number (1-based)."""
        self.say(question)
        for n, option in enumerate(options, 1):
            self.say(f"  {n}. {option}")
        while True:
            answer = self.read(f"  [{default}] ").strip()
            if not answer:
                return default
            if numbered(answer, options) is not None:
                return int(answer)
            self.say(f"  Type a number from 1 to {len(options)}")

    def choices(self, question: str, options: list[str], default: list[int]) -> list[int]:
        """Several of the options, by numbers separated by commas or spaces."""
        self.say(question)
        for n, option in enumerate(options, 1):
            self.say(f"  {n}. {option}")
        shown = ",".join(str(d) for d in default)
        while True:
            answer = self.read(f"  [{shown}] ").replace(",", " ").split()
            if not answer and default:
                return default
            if answer and all(numbered(a, options) is not None for a in answer):
                return list(dict.fromkeys(int(a) for a in answer))
            self.say(f"  Type one or more numbers from 1 to {len(options)}, like 1,3")

    def text(self, question: str, default: str = "") -> str:
        answer = self.read(f"{question}" + (f" [{default}] " if default else " ")).strip()
        return answer or default


# ---------------------------------------------------------------------------
# Where a key is
# ---------------------------------------------------------------------------


def ask_key(ask: Ask, root: Path, provider: str) -> str | None:
    """
    Ask where the provider's key is, check it works, and return the reference to record: "@env:NAME",
    "@file:path" or "@file:path#NAME" ("" for the provider's usual environment variable).
    """
    from modulus.core.build import read_secret_file

    info = PROVIDERS[provider]
    env = info["key_env"]
    found = bool(os.environ.get(env))
    cli_signed_in = provider == "anthropic" and setup_detect.anthropic_signed_in()
    while True:
        options = [
            f"The {env} environment variable ({'set now' if found else 'not set in this shell'})",
            "Another environment variable",
            "A file I already have: one holding only the key, or a .env file",
            f"Type it now: hidden as you type, saved to {root / SECRETS_DIR / (provider + '.key')} (only you can read it)",
        ]
        if provider == "anthropic":
            options.append(f"Your Anthropic CLI sign-in (`ant auth login`: {'signed in' if cli_signed_in else 'not signed in'})")
        default = 1 if found else (5 if cli_signed_in else 4)
        how = ask.choice(
            f"\nHow should Modulus find your {info['label']} key? It records only where the key is, never the key.",
            options,
            default=default)
        if how == 1:
            reference, key = "", os.environ.get(env)
        elif how == 2:
            name = ask.text("  Variable name:").strip().lstrip("$")
            reference, key = f"@env:{name}", os.environ.get(name)
        elif how == 3:
            path = ask.text("  Path to the file:")
            name = ask.text("  For a .env file, the variable's name (empty for a file holding only the key):")
            reference = f"@file:{path}" + (f"#{name}" if name else "")
            key = read_secret_file(reference[len("@file:"):])
            if key is None:
                ask.say("  Couldn't read a key there. Check the path" + (" and the name" if name else "") + ".")
                continue
        elif how == 4:
            typed = ask.secret("  Paste or type the key (it won't show): ").strip()
            if not typed:
                continue
            path = save_secret(root, provider, typed)
            reference, key = f"@file:{path}", typed
        else:
            reference, key = "", None
            if not cli_signed_in:
                ask.say("  Not signed in with `ant auth login` yet. Run `ant auth login` before running `modulus`, or pick another way.")
                if ask.choice("  Keep it anyway?", ["No, choose again", "Yes, I'll sign in"], 1) == 1:
                    continue
                return reference
            ask.say("  Checking it works (listing models, which costs nothing)...")
            problem = check_provider(provider, None)
            if problem is None:
                ask.say("  It works.")
                return reference
            ask.say(f"  That didn't work: {problem}")
            if ask.choice("  Keep it anyway?", ["No, choose again", "Yes, keep it"], 1) == 2:
                return reference
            continue
        if not key:
            ask.say("  That isn't set in this shell. Set it before running `modulus`, or pick another way.")
            if ask.choice("  Keep it anyway?", ["No, choose again", "Yes, I'll set it"], 1) == 1:
                continue
            return reference
        ask.say("  Checking it works (listing models, which costs nothing)...")
        problem = check_provider(provider, key)
        if problem is None:
            ask.say("  It works.")
            return reference
        ask.say(f"  That didn't work: {problem}")
        if ask.choice("  Keep it anyway?", ["No, choose again", "Yes, keep it"], 1) == 2:
            return reference


def ask_vertex(ask: Ask, current: dict[str, str]) -> dict[str, str]:
    from modulus.cli.commands.init import gcp_project

    if not setup_detect.google_signed_in():
        ask.say("\nVertex AI uses your Google Cloud sign-in, and you aren't signed in yet. In another terminal, run:\n"
                "  gcloud auth application-default login\n"
                "then answer the questions below (the check at the end will tell you if it works).")
    project = ask.text("\nGoogle Cloud project for Vertex AI:", current.get("GCP_PROJECT") or gcp_project() or "")
    location = ask.text("Vertex AI location:", current.get("GCP_LOCATION") or "global")
    ask.say("  Checking it works (listing models, which costs nothing)...")
    problem = check_provider("vertex", None, project, location)
    ask.say("  It works." if problem is None else f"  That didn't work yet: {problem}")
    return {"GCP_PROJECT": project, "GCP_LOCATION": location}


def check_claude_code(ask: Ask) -> None:
    """Claude Code has a login of its own, so there's nothing to ask: say whether it works, and who pays."""
    ask.say("\nChecking Claude Code is installed and signed in (no model runs)...")
    problem = check_provider("claude_code", None)
    ask.say("  It works." if problem is None else f"  That didn't work yet: {problem}. Do that before running `modulus`.")
    if os.environ.get("ANTHROPIC_API_KEY"):
        ask.say("  ANTHROPIC_API_KEY is set in this shell: Claude Code uses it, and bills it, instead of your subscription.")


# ---------------------------------------------------------------------------
# The questions
# ---------------------------------------------------------------------------

def ask_local(ask: Ask, provider: str, current: dict[str, str]) -> tuple[str, list[str]]:
    """Where a local server is, and the models it offers (asked for by name when it doesn't answer)."""
    info = PROVIDERS[provider]
    known = next((current.get(f"PROVIDER_BASE_URL_{t}", "") for t, _, _ in TIERS
                  if current.get(f"PROVIDER_{t}") == provider), "")
    default = known if known and not known.startswith("@var:") else info["url"]
    url = (ask.text(f"\n  Its address (Enter for {default}):", default) or default).strip()
    models = local_models(provider, url)
    if models:
        ask.say(f"  {len(models)} model{'s' if len(models) != 1 else ''} there: {', '.join(models[:8])}"
                + (" and more" if len(models) > 8 else ""))
    else:
        ask.say(f"  Nothing answered at {url}, so its models are asked for by name; start the server before "
                f"modulus runs" + (" (ollama serve, then ollama pull <model>)" if provider == "ollama" else ""))
    return url, models


def _write_vars(path: Path, values: dict[str, str]) -> None:
    """Set these [vars] in modulus.toml, keeping its other ones, its comments and everything else."""
    from modulus.editor.document import update_table
    text = path.read_text(encoding="utf-8") if path.is_file() else ""
    path.write_text(update_table(text, "vars", {**tomllib.loads(text).get("vars", {}), **values}), encoding="utf-8")


def run_setup(root: Path, ask: Ask | None = None) -> dict[str, str]:
    """Ask the setup questions and write the answers to <root>/modulus.toml. Returns what was written."""
    ask = ask or Ask()
    path = root / "modulus.toml"
    config = setup_config(root) or {"title": "this project", "done": "SETUP_DONE", "tiers": list(TIERS),
                                    "efforts": [], "command": "modulus run --setup"}
    current = _current_vars(path)
    names = list(PROVIDERS)
    detected = setup_detect.detected_providers()

    ask.say(f"Setting up {config['title']}. Your answers go in {path} (`{config['command']}` changes them).")
    ask.say("Keys stay yours: Modulus records only where a key is, never shows it, and sends it only to its provider.\n")
    labels = [PROVIDERS[p]["label"] + ("  (found)" if p in detected else "") for p in names]
    default = [names.index(p) + 1 for p in detected] or [names.index("anthropic") + 1]
    picked = [names[n - 1] for n in ask.choices("Which providers do you want to use?", labels, default[:1])]

    values: dict[str, str] = {}
    local: dict[str, tuple[str, list[str]]] = {}
    for provider in picked:
        if provider == "vertex":
            values.update(ask_vertex(ask, current))
        elif provider == "claude_code":
            check_claude_code(ask)
        elif PROVIDERS[provider].get("local"):
            local[provider] = ask_local(ask, provider, current)
        else:
            reference = ask_key(ask, root, provider)
            values[f"{provider.upper()}_API_KEY"] = reference or ""

    tiers = config["tiers"]
    ask.say(f"\nModels: {len(tiers)} tier{'s' if len(tiers) != 1 else ''}, each with its own job, so simple work "
            f"runs on cheaper models.")
    for tier, word, job in tiers:
        if len(picked) > 1:
            n = ask.choice(f"\nWhich provider for the {word} tier ({job})?", [PROVIDERS[p]["label"] for p in picked], 1)
            provider = picked[n - 1]
        else:
            provider = picked[0]
            ask.say(f"\nThe {word} tier: {job}.")
        suggested = PROVIDERS[provider]["models"].get(config.get("like", {}).get(tier, tier), "")
        if current.get(f"PROVIDER_{tier}") == provider or (current.get("PROVIDER") == provider and
                                                           current.get(f"PROVIDER_{tier}", "").startswith("@var:")):
            suggested = current.get(f"MODEL_{tier}") or suggested
        model = ""
        offered = local.get(provider, ("", []))[1]
        if offered:
            first = offered.index(suggested) + 1 if suggested in offered else 1
            model = offered[ask.choice("  Which model?", offered, first) - 1]
        while not model:
            model = ask.text(f"  Model{' (Enter for the suggested one)' if suggested else ' name'}:", suggested)
        values[f"PROVIDER_{tier}"] = provider
        values[f"MODEL_{tier}"] = model
        # A local server's address for this tier; a hosted provider's tier goes back to the shared setting
        values[f"PROVIDER_BASE_URL_{tier}"] = local[provider][0] if provider in local else "@var:PROVIDER_BASE_URL"
    efforts = config["efforts"]
    if efforts:
        speed = ask.choice(f"\nHow should {config['title']} trade speed for care? (EFFORT_* in modulus.toml; "
                           f"change any time)", [str(e["label"]) for e in efforts], 1)
        values.update({str(k): str(v) for k, v in (efforts[speed - 1].get("values") or {}).items()})
    # Apps the project's agents make share these; PROVIDER is the first tier's
    values["PROVIDER"] = values[f"PROVIDER_{tiers[0][0]}"]
    values[config["done"]] = "done"
    _write_vars(path, values)

    ask.say(f"\nSaved. {config['title'][0].upper() + config['title'][1:]} uses:")
    for tier, word, _ in tiers:
        ask.say(f"  {word:7} {values[f'MODEL_{tier}']} on {PROVIDERS[values[f'PROVIDER_{tier}']]['short']}")
    for provider in picked:
        reference = values.get(f"{provider.upper()}_API_KEY")
        if reference is not None:
            if provider == "anthropic" and not reference and not os.environ.get("ANTHROPIC_API_KEY") \
                    and setup_detect.anthropic_signed_in():
                ask.say("  anthropic: signed in with `ant auth login`")
            else:
                where = reference or f"the {PROVIDERS[provider]['key_env']} environment variable"
                ask.say(f"  {provider} key: {where.replace('@env:', 'environment variable ').replace('@file:', 'file ')}")
    ask.say("")
    return values
