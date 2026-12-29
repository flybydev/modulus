# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Pure provider/credential detection, validation, and config helpers for setup."""

import os
import shutil
import stat
import tomllib
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import tomlkit

# Tiers when the [setup] table doesn't list its own
TIERS = (
    ("STRONG", "strong", "work that needs careful judgment"),
    ("MID", "mid", "most of the work"),
    ("CHEAP", "cheap", "routing and searching"),
)

PROVIDERS: dict[str, dict] = {
    "anthropic": {"label": "Anthropic (Claude)", "short": "Anthropic", "key_env": "ANTHROPIC_API_KEY",
                  "models": {"STRONG": "claude-opus-5-5", "MID": "claude-sonnet-5-5", "CHEAP": "claude-haiku-5-5"}},
    "vertex": {"label": "Google Gemini on Vertex AI (signs in with gcloud, no key)", "short": "Vertex AI", "key_env": None,
               "models": {"STRONG": "gemini-4-carbon", "MID": "gemini-4-hydrogen", "CHEAP": "gemini-4-hydrogen"}},
    "gemini": {"label": "Google Gemini API (a Google AI Studio key)", "short": "Gemini API", "key_env": "GEMINI_API_KEY",
               "models": {"STRONG": "gemini-4-carbon", "MID": "gemini-4-hydrogen", "CHEAP": "gemini-4-hydrogen"}},
    # Model names for OpenAI are asked for: which ones an account offers varies
    "openai": {"label": "OpenAI", "short": "OpenAI", "key_env": "OPENAI_API_KEY", "models": {}},
    "claude_code": {"label": "Claude Code on this machine (your Claude subscription; signs in with claude /login, no key)",
                    "short": "Claude Code", "key_env": None,
                    "models": {"STRONG": "claude-opus-5-5", "MID": "claude-sonnet-5-5", "CHEAP": "claude-haiku-5-5"}},
    # Models on this machine (or the local network): no key, no cost, nothing leaves the network. Their models
    # are listed from the server itself
    "ollama": {"label": "A local model with Ollama (free; nothing leaves your machine)", "short": "Ollama",
               "key_env": None, "models": {}, "local": True, "url": "http://localhost:11434"},
    "vllm": {"label": "A local OpenAI-compatible server (vLLM, LM Studio, llama.cpp)", "short": "local server",
             "key_env": None, "models": {}, "local": True, "url": "http://localhost:8000/v1"},
}


SECRETS_DIR = ".secrets"

# Provider types that can't be asked for their models, and why
UNLISTED = {"anthropic-vertex": "Vertex AI has no list of Claude models to ask for",
            "claude_code": "Claude Code has no command that lists them"}


def list_models(kind: str, provider: Any, timeout: float) -> Iterator[str]:
    """
    The models a provider (a new one, of a type that isn't in UNLISTED) lists, page by page as they're read. It costs
    nothing: no model runs. Gemini's and Vertex AI's clients take their timeout from the provider's own settings.
    """
    if kind == "ollama":
        yield from (m.model for m in provider.get_client(timeout=timeout).list().models if m.model)
        return
    # Not shared_client(): every provider's waits for its lock, so a sign-in that hangs here would stop the agents' calls
    provider.connect()
    client = provider._client
    if kind in ("gemini", "vertex"):
        # "models/gemini-x", "publishers/google/models/gemini-x"
        yield from (m.name.rsplit("/", 1)[-1] for m in client.models.list() if m.name)
    else:
        yield from (m.id for m in client.with_options(timeout=timeout, max_retries=0).models.list())


def local_models(provider: str, url: str, timeout: float = 2.0) -> list[str]:
    """The models a local server offers, [] when it doesn't answer."""
    from modulus.core.resources.registry import get_backend

    try:
        return list(list_models(provider, get_backend(provider).provider(None, {"base_url": url}), timeout))  # type: ignore[call-arg]  # backend.provider factory
    except Exception:
        return []


# ---------------------------------------------------------------------------
# Checks: does a key or sign-in work? (Listing models costs nothing.)
# ---------------------------------------------------------------------------

def _safe_error(error: Exception, *secrets: str | None) -> str:
    """An error's message in one line, with the key (or another secret) taken out if a library put it in."""
    from modulus.core.crash import scrub_secrets

    text = " ".join(f"{type(error).__name__}: {error}".split())
    for secret in secrets:
        text = text.replace(secret, "[key]") if secret else text
    # Cut last: half a key is no longer recognized as one
    return scrub_secrets(text)[:240]


def check_provider(provider: str, key: str | None, project: str | None = None,
                   location: str | None = None) -> str | None:
    """None when the provider answers with this key or sign-in, else what went wrong (without the key)."""
    from modulus.core.resources.registry import get_backend

    try:
        if provider == "claude_code":
            return _check_claude_code()
        settings = {"project": project, "location": location, "timeout": 20, "max_retries": 0}
        next(list_models(provider, get_backend(provider).provider(key, settings), 20), None)  # type: ignore[call-arg]  # backend.provider factory
        return None
    except Exception as e:
        return _safe_error(e, key)


def _check_claude_code() -> str | None:
    """What keeps Claude Code from answering here: not installed, or signed out. Asks the program; no model runs."""
    from modulus.core.resources.provider.claude_code_provider import BILLED_ENV, _ask_subscription

    program = shutil.which("claude")
    if program is None:
        return "`claude` isn't on PATH: install it from https://claude.com/claude-code"
    if not any(os.environ.get(name) for name in BILLED_ENV) and _ask_subscription(program) is None:
        return "it's signed out: run `claude /login`"
    return None


def google_signed_in() -> bool:
    try:
        import google.auth
        google.auth.default(scopes=["https://www.googleapis.com/auth/cloud-platform"])
        return True
    except Exception:
        return False


def anthropic_signed_in() -> bool:
    try:
        from anthropic._client import default_credentials  # type: ignore[reportPrivateImportUsage]  # private SDK helper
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


# ---------------------------------------------------------------------------
# Config and detection
# ---------------------------------------------------------------------------

def _current_vars(path: Path) -> dict[str, str]:
    try:
        return {k: str(v) for k, v in tomllib.loads(path.read_text(encoding="utf-8")).get("vars", {}).items()}
    except (OSError, ValueError):
        return {}


def detected_providers(
    anthropic_signed_in_fn: Callable[[], bool] | None = None,
    google_signed_in_fn: Callable[[], bool] | None = None,
) -> list[str]:
    check_anthropic = anthropic_signed_in_fn or anthropic_signed_in
    check_google = google_signed_in_fn or google_signed_in
    found = [p for p, info in PROVIDERS.items() if info["key_env"] and os.environ.get(info["key_env"])]
    if "anthropic" not in found and check_anthropic():
        found.append("anthropic")
    if check_google():
        found.append("vertex")
    # What this machine has, a quick look each: tests turn it off (MODULUS_SETUP_PROBE=off)
    if os.environ.get("MODULUS_SETUP_PROBE", "on") != "off":
        if shutil.which("claude"):
            found.append("claude_code")
        if local_models("ollama", PROVIDERS["ollama"]["url"], 0.5):     # answering on its usual address
            found.append("ollama")
    return found


def setup_config(root: Path) -> dict | None:
    """The project's [setup] table (None without one), with its tiers as (name, word, job)."""
    path = root / "modulus.toml"
    try:
        doc = tomllib.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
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


def write_vars(path: Path, values: dict[str, str]) -> None:
    """Set [vars] entries in modulus.toml, keeping its comments and everything else."""
    doc = tomlkit.parse(path.read_text(encoding="utf-8")) if path.is_file() else tomlkit.document()
    if "vars" not in doc:
        doc["vars"] = tomlkit.table()
    for name, value in values.items():
        doc["vars"][name] = value  # type: ignore[index]  # tomlkit table
    path.write_text(tomlkit.dumps(doc), encoding="utf-8")


def needs_setup(root: Path) -> bool:
    """Whether the project asks setup questions ([setup]) that haven't been answered yet."""
    config = setup_config(root)
    return config is not None and not _current_vars(root / "modulus.toml").get(config["done"])
