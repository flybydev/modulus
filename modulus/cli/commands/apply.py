# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

from typing import Iterable, Optional

from colorama import Fore, Style, init as colorama_init

from modulus.core.build import ollama_servers
from modulus.core.project import load_project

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


def apply(deployment_name: Optional[str] = None) -> bool:
    """Pull models for every agent, or for the agents a deployment uses. Returns False if anything failed."""
    try:
        project = load_project(".", strict=True)
        if deployment_name is None:
            agents = list(project.agents)
        else:
            agents = project.flow_agents(project.deployment_flows(project.deployment(deployment_name)))
    except ValueError as e:
        print(f"{Fore.RED}{e}{Style.RESET_ALL}")
        return False

    # TODO: write .modulus.state.toml so `plan` can diff against applied state
    if apply_ollama_models(project, agents):
        print(f"{Fore.GREEN}Apply complete.{Style.RESET_ALL}")
        return True
    print(f"{Fore.RED}Apply finished with errors.{Style.RESET_ALL}")
    return False
