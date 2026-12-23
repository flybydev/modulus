# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

from collections.abc import Iterable
from pathlib import Path

from colorama import Fore, Style
from colorama import init as colorama_init

from modulus.core.build import ollama_servers
from modulus.core.live import apply_running, flow_files, running_deployments
from modulus.core.project import PROJECT_FILE, load_project, relative_path

colorama_init()


def apply_ollama_models(project, agent_names: Iterable[str]) -> bool:
    """Pull any Ollama models the agents use that aren't on their server yet."""
    ok = True
    for provider, models, users in ollama_servers(project, agent_names):
        where = ", ".join(users)
        try:
            available = provider.list_models()
        except Exception as e:
            print(f"{Fore.RED}  ! cannot reach Ollama at {provider.host} ({where}): {e}{Style.RESET_ALL}")
            ok = False
            continue

        for model in sorted(models):
            if model in available:
                print(f"  = ollama model {model} ({provider.host}) already present")
                continue

            print(f"{Fore.GREEN}  + pulling ollama model {model} ({provider.host})...{Style.RESET_ALL}")
            try:
                provider.pull(model, progress=_progress_printer())
            except Exception as e:
                print(f"{Fore.RED}  ! failed to pull {model}: {e}{Style.RESET_ALL}")
                ok = False

    return ok


def _progress_printer():
    """Print a pull's progress as it goes: each new step, and every 10% of a download."""
    last = {"status": None, "step": -1}

    def progress(status, completed, total):
        if total:
            step = int(completed * 10 / total) if completed else 0
            if status == last["status"] and step == last["step"]:
                return
            last["status"], last["step"] = status, step
            print(f"    {status}: {step * 10}% of {total / 1e9:.1f} GB", flush=True)
        elif status != last["status"]:
            last["status"] = status
            print(f"    {status}", flush=True)

    return progress


def apply(deployment_name: str | None = None) -> bool:
    """
    Update running deployments (`modulus run`) from the files on disk, without restarting them;
    they pull any new models themselves. With no deployment running, pull the models every agent
    (or the named deployment's agents) uses. Returns False if anything failed.
    """
    if running_deployments(Path(".")):
        ok = True
        print("Updating the running deployments...", flush=True)
        for result in apply_running(Path("."), deployment_name):
            if result.get("started"):
                if result.get("ok"):
                    port = f" on port {result['port']}" if result.get("port") else ""
                    print(f"{Fore.GREEN}Started {result['deployment']}{port}{Style.RESET_ALL}")
                else:
                    ok = False
                    print(f"{Fore.RED}{result['deployment']} isn't running, and couldn't start:{Style.RESET_ALL}")
                    for problem in result.get("problems", []):
                        print(f"{Fore.RED}    {problem}{Style.RESET_ALL}")
                continue
            print(f"{result['deployment']} (port {result['port']}):", flush=True)
            if not result.get("ok"):
                ok = False
                print(f"{Fore.RED}  Not updated; it keeps running the previous version:{Style.RESET_ALL}")
                for problem in result.get("problems", []):
                    print(f"{Fore.RED}    {problem}{Style.RESET_ALL}")
                continue
            changed = result.get("changed", [])
            print(f"{Fore.GREEN}  Updated: {', '.join(changed)}{Style.RESET_ALL}" if changed else "  Already up to date")
            for note in result.get("notes", []):
                print(f"{Fore.YELLOW}  {note}{Style.RESET_ALL}")
        return ok

    project = load_project(".")
    if deployment_name is None:
        # A file that can't be read is left out: it can't keep the others from being applied
        agents, used = list(project.agents), None
    elif deployment_name in project.flows:
        agents, used = project.flow_agents([deployment_name]), flow_files(project, deployment_name)
    else:
        error = project.errors.get(relative_path("flow", deployment_name))
        print(f"{Fore.RED}{error or f'There is no flow called {deployment_name}'}{Style.RESET_ALL}")
        return False
    errors = {path: error for path, error in project.errors.items() if used is None or path in used}
    for path, error in errors.items():
        print(f"{Fore.YELLOW}Skipping {path}: {error}{Style.RESET_ALL}")
    if PROJECT_FILE in errors:
        return False

    # TODO: write .modulus.state.toml so `plan` can diff against applied state
    ok = apply_ollama_models(project, agents) and not any(not p.startswith("deployments/") for p in errors)
    print(f"{Fore.GREEN}Apply complete.{Style.RESET_ALL}" if ok else f"{Fore.RED}Apply finished with errors.{Style.RESET_ALL}")
    print("No flow is serving HTTP to update (`modulus run <flow>` starts one). A terminal chat picks up changed "
          "files by itself, with its next request.")
    return ok
