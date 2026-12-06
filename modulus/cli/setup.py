# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
The questions `modulus run` asks the first time a project with a [setup] table runs (and with --setup):
which providers to use, how Modulus finds each one's key or sign-in, which model each of the project's
tiers runs, and how hard the models think. The answers go in the project's modulus.toml [vars], which
its agents read (`model = "@var:MODEL_STRONG"`). The home project's coder is set up this way:

    [setup]
    title = "the Modulus coder"
    done = "CODER_SETUP"                 # the var set once it's answered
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
import stat
from pathlib import Path
from typing import Callable, Dict, List, Optional

import tomlkit

# Tiers when the [setup] table doesn't list its own
TIERS = (
    ("STRONG", "strong", "work that needs careful judgment"),
    ("MID", "mid", "most of the work"),
    ("CHEAP", "cheap", "routing and searching"),
)

PROVIDERS: Dict[str, Dict] = {
    "anthropic": {"label": "Anthropic (Claude)", "short": "Anthropic", "key_env": "ANTHROPIC_API_KEY",
                  "models": {"STRONG": "claude-opus-5-5", "MID": "claude-sonnet-5-5", "CHEAP": "claude-haiku-5-5"}},
    "vertex": {"label": "Google Gemini on Vertex AI (signs in with gcloud, no key)", "short": "Vertex AI", "key_env": None,
               "models": {"STRONG": "gemini-4-carbon", "MID": "gemini-4-hydrogen", "CHEAP": "gemini-4-hydrogen"}},
    "gemini": {"label": "Google Gemini API (a Google AI Studio key)", "short": "Gemini API", "key_env": "GEMINI_API_KEY",
               "models": {"STRONG": "gemini-4-carbon", "MID": "gemini-4-hydrogen", "CHEAP": "gemini-4-hydrogen"}},
    # Model names for OpenAI are asked for: which ones an account offers varies
    "openai": {"label": "OpenAI", "short": "OpenAI", "key_env": "OPENAI_API_KEY", "models": {}},
}
SECRETS_DIR = ".secrets"


class Ask:
    """Questions in the terminal. `read` stands in for input() in tests, `secret` for getpass()."""

    def __init__(self, read: Callable[[str], str] = input, secret: Callable[[str], str] = getpass.getpass,
                 say: Callable[[str], None] = print):
        self.read, self.secret, self.say = read, secret, say

    def choice(self, question: str, options: List[str], default: int = 1) -> int:
        """One of the options, by number (1-based)."""
        self.say(question)
        for n, option in enumerate(options, 1):
            self.say(f"  {n}. {option}")
        while True:
            answer = self.read(f"  [{default}] ").strip()
            if not answer:
                return default
            if answer.isdigit() and 1 <= int(answer) <= len(options):
                return int(answer)
            self.say(f"  Type a number from 1 to {len(options)}")

    def choices(self, question: str, options: List[str], default: List[int]) -> List[int]:
        """Several of the options, by numbers separated by commas or spaces."""
        self.say(question)
        for n, option in enumerate(options, 1):
            self.say(f"  {n}. {option}")
        shown = ",".join(str(d) for d in default)
        while True:
            answer = self.read(f"  [{shown}] ").replace(",", " ").split()
            if not answer and default:
                return default
            if answer and all(a.isdigit() and 1 <= int(a) <= len(options) for a in answer):
                return list(dict.fromkeys(int(a) for a in answer))
            self.say(f"  Type one or more numbers from 1 to {len(options)}, like 1,3")

    def text(self, question: str, default: str = "") -> str:
        answer = self.read(f"{question}" + (f" [{default}] " if default else " ")).strip()
        return answer or default


# ---------------------------------------------------------------------------
# Checks: does a key or sign-in work? (Listing models costs nothing.)
# ---------------------------------------------------------------------------

def _safe_error(error: Exception, key: Optional[str]) -> str:
    """An error's message in one line, with the key taken out if a library put it in."""
    text = " ".join(f"{type(error).__name__}: {error}".split())
    return (text.replace(key, "[key]") if key else text)[:240]


def check_provider(provider: str, key: Optional[str], project: Optional[str] = None,
                   location: Optional[str] = None) -> Optional[str]:
    """None when the provider answers with this key or sign-in, else what went wrong (without the key)."""
    try:
        if provider == "anthropic":
            import anthropic
            anthropic.Anthropic(api_key=key or None, max_retries=0, timeout=20).models.list(limit=1)
        elif provider == "openai":
            from openai import OpenAI
            next(iter(OpenAI(api_key=key, max_retries=0, timeout=20).models.list()), None)
        elif provider in ("gemini", "vertex"):
            from google import genai
            client = genai.Client(api_key=key) if provider == "gemini" else \
                genai.Client(vertexai=True, project=project or None, location=location or None)
            next(iter(client.models.list(config={"page_size": 1})), None)
        return None
    except Exception as e:
        return _safe_error(e, key)


def google_signed_in() -> bool:
    try:
        import google.auth
        google.auth.default(scopes=["https://www.googleapis.com/auth/cloud-platform"])
        return True
    except Exception:
        return False


def anthropic_signed_in() -> bool:
    try:
        from anthropic._client import default_credentials
        return default_credentials() is not None
    except Exception:
        return False


# ---------------------------------------------------------------------------
# Where a key is
# ---------------------------------------------------------------------------

def save_secret(root: Path, provider: str, key: str) -> Path:
    """Write a typed key to <home>/.secrets/<provider>.key, readable only by this user."""
    folder = root / SECRETS_DIR
    folder.mkdir(mode=0o700, exist_ok=True)
    os.chmod(folder, 0o700)
    ignore = folder / ".gitignore"
    if not ignore.exists():
        ignore.write_text("# Keys: never commit them\n*\n", encoding="utf-8")
    path = folder / f"{provider}.key"
    # Created with owner-only permissions before the key is written, so it's never readable by others
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, stat.S_IRUSR | stat.S_IWUSR)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(key.strip() + "\n")
    os.chmod(path, 0o600)
    return path


def ask_key(ask: Ask, root: Path, provider: str) -> Optional[str]:
    """
    Ask where the provider's key is, check it works, and return the reference to record: "@env:NAME",
    "@file:path" or "@file:path#NAME" ("" for the provider's usual environment variable).
    """
    from modulus.core.build import read_secret_file

    info = PROVIDERS[provider]
    env = info["key_env"]
    found = bool(os.environ.get(env))
    cli_signed_in = provider == "anthropic" and anthropic_signed_in()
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
                ask.say("  Not signed in with `ant auth login` yet. Run `ant auth login` before running `modulus code`, or pick another way.")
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
            ask.say(f"  That isn't set in this shell. Set it before running `modulus code`, or pick another way.")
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


def ask_vertex(ask: Ask, current: Dict[str, str]) -> Dict[str, str]:
    from modulus.cli.commands.init import gcp_project

    if not google_signed_in():
        ask.say("\nVertex AI uses your Google Cloud sign-in, and you aren't signed in yet. In another terminal, run:\n"
                "  gcloud auth application-default login\n"
                "then answer the questions below (the check at the end will tell you if it works).")
    project = ask.text("\nGoogle Cloud project for Vertex AI:", current.get("GCP_PROJECT") or gcp_project() or "")
    location = ask.text("Vertex AI location:", current.get("GCP_LOCATION") or "global")
    ask.say("  Checking it works (listing models, which costs nothing)...")
    problem = check_provider("vertex", None, project, location)
    ask.say("  It works." if problem is None else f"  That didn't work yet: {problem}")
    return {"GCP_PROJECT": project, "GCP_LOCATION": location}


# ---------------------------------------------------------------------------
# The questions
# ---------------------------------------------------------------------------

def _current_vars(path: Path) -> Dict[str, str]:
    try:
        return {k: str(v) for k, v in tomlkit.parse(path.read_text(encoding="utf-8")).get("vars", {}).items()}
    except (OSError, ValueError):
        return {}


def detected_providers() -> List[str]:
    found = [p for p, info in PROVIDERS.items() if info["key_env"] and os.environ.get(info["key_env"])]
    if "anthropic" not in found and anthropic_signed_in():
        found.append("anthropic")
    if google_signed_in():
        found.append("vertex")
    return found


def setup_config(root: Path) -> Optional[Dict]:
    """The project's [setup] table (None without one), with its tiers as (name, word, job)."""
    path = root / "modulus.toml"
    try:
        doc = tomlkit.parse(path.read_text(encoding="utf-8")).unwrap() if path.is_file() else {}
    except Exception:
        return None
    setup = doc.get("setup")
    if not isinstance(setup, dict):
        return None
    tiers = [(str(t["name"]).upper(), str(t.get("word") or str(t["name"]).lower()), str(t.get("job", "")))
             for t in setup.get("tiers") or [] if isinstance(t, dict) and t.get("name")] or list(TIERS)
    # Which of a provider's suggested models (STRONG, MID, CHEAP) a tier starts from: its own name, or `like`
    like = {str(t["name"]).upper(): str(t.get("like") or t["name"]).upper()
            for t in setup.get("tiers") or [] if isinstance(t, dict) and t.get("name")}
    return {"title": str(setup.get("title") or "this project"), "done": str(setup.get("done") or "SETUP_DONE"),
            "tiers": tiers, "like": like, "efforts": [e for e in setup.get("efforts") or [] if isinstance(e, dict) and e.get("label")],
            "command": str(setup.get("command") or "modulus run --setup")}


def run_setup(root: Path, ask: Optional[Ask] = None) -> Dict[str, str]:
    """Ask the setup questions and write the answers to <root>/modulus.toml. Returns what was written."""
    ask = ask or Ask()
    path = root / "modulus.toml"
    config = setup_config(root) or {"title": "this project", "done": "SETUP_DONE", "tiers": list(TIERS),
                                    "efforts": [], "command": "modulus run --setup"}
    current = _current_vars(path)
    names = list(PROVIDERS)
    detected = detected_providers()

    ask.say(f"Setting up {config['title']}. Your answers go in {path} (`{config['command']}` changes them).")
    ask.say("Keys stay yours: Modulus records only where a key is, never shows it, and sends it only to its provider.\n")
    labels = [PROVIDERS[p]["label"] + ("  (found)" if p in detected else "") for p in names]
    default = [names.index(p) + 1 for p in detected] or [names.index("anthropic") + 1]
    picked = [names[n - 1] for n in ask.choices("Which providers do you want to use?", labels, default[:1])]

    values: Dict[str, str] = {}
    for provider in picked:
        if provider == "vertex":
            values.update(ask_vertex(ask, current))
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
        while not model:
            model = ask.text(f"  Model{' (Enter for the suggested one)' if suggested else ' name'}:", suggested)
        values[f"PROVIDER_{tier}"] = provider
        values[f"MODEL_{tier}"] = model
    efforts = config["efforts"]
    if efforts:
        speed = ask.choice(f"\nHow should {config['title']} trade speed for care? (EFFORT_* in modulus.toml; "
                           f"change any time)", [str(e["label"]) for e in efforts], 1)
        values.update({str(k): str(v) for k, v in (efforts[speed - 1].get("values") or {}).items()})
    # Apps the project's agents make share these; PROVIDER is the first tier's
    values["PROVIDER"] = values[f"PROVIDER_{tiers[0][0]}"]
    values[config["done"]] = "done"
    write_vars(path, values)

    ask.say(f"\nSaved. {config['title'][0].upper() + config['title'][1:]} uses:")
    for tier, word, _ in tiers:
        ask.say(f"  {word:7} {values[f'MODEL_{tier}']} on {PROVIDERS[values[f'PROVIDER_{tier}']]['short']}")
    for provider in picked:
        reference = values.get(f"{provider.upper()}_API_KEY")
        if reference is not None:
            if provider == "anthropic" and not reference and not os.environ.get("ANTHROPIC_API_KEY") and anthropic_signed_in():
                ask.say("  anthropic: signed in with `ant auth login`")
            else:
                where = reference or f"the {PROVIDERS[provider]['key_env']} environment variable"
                ask.say(f"  {provider} key: {where.replace('@env:', 'environment variable ').replace('@file:', 'file ')}")
    ask.say("")
    return values


def write_vars(path: Path, values: Dict[str, str]) -> None:
    """Set [vars] entries in modulus.toml, keeping its comments and everything else."""
    doc = tomlkit.parse(path.read_text(encoding="utf-8")) if path.is_file() else tomlkit.document()
    if "vars" not in doc:
        doc["vars"] = tomlkit.table()
    for name, value in values.items():
        doc["vars"][name] = value
    path.write_text(tomlkit.dumps(doc), encoding="utf-8")


def needs_setup(root: Path) -> bool:
    """Whether the project asks setup questions ([setup]) that haven't been answered yet."""
    config = setup_config(root)
    return config is not None and not _current_vars(root / "modulus.toml").get(config["done"])
