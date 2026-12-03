# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
Choosing the deployment (the application) that `modulus run` and `modulus config` work on.
"""
import sys
from typing import Callable, Optional

from colorama import Fore, Style

from modulus.core.models.deployment import DeploymentConfig


def describe(config: DeploymentConfig) -> str:
    """What a deployment is, in a few words: how it's reached, and the flows it runs."""
    reached = []
    for node in config.nodes.values():
        if node.type == "web":
            reached.append(f"web :{config.port}" if config.port else "web")
        elif node.type == "api":
            reached.append(f"POST {node.path}")
        elif node.type in ("terminal", "text") or (node.type == "file" and not node.inputs):
            reached.append(node.type)
    flows = list(dict.fromkeys(n.flow for n in config.nodes.values() if n.type == "flow"))
    parts = [", ".join(dict.fromkeys(reached)), "→ " + ", ".join(flows) if flows else ""]
    description = str(config.params.get("description") or "")
    return " ".join(p for p in parts if p) + (f"  {description}" if description else "")


def choose_deployment(project, name: Optional[str], command: str,
                      ask: Callable[[str], str] = input, interactive: Optional[bool] = None) -> Optional[str]:
    """
    The deployment `name`, or one the user picks from a numbered list (the only one, if there's just
    one). Prints why and returns None when there's none to pick, or the user gives up.
    """
    if name is not None:
        if name in project.deployments:
            return name
        error = project.errors.get(f"deployments/{name}.toml")
        print(f"{Fore.RED}{error or f'There is no deployment called {name}'}{Style.RESET_ALL}")
        return None

    names = sorted(project.deployments)
    for path, error in project.errors.items():
        if path.startswith("deployments/"):
            print(f"{Fore.RED}Skipping {path}: {error}{Style.RESET_ALL}")
    if not names:
        print(f"{Fore.RED}{project.root} has no deployments yet. Add one to deployments/, or build one with "
              f"`modulus run builder`.{Style.RESET_ALL}")
        return None
    if len(names) == 1:
        return names[0]
    if interactive is None:
        interactive = sys.stdin.isatty()
    if not interactive:
        print(f"Say which deployment to {command}: modulus {command} <name>, with one of: {', '.join(names)}")
        return None

    default = "default" if "default" in names else None
    print(f"Which deployment? ({project.root})")
    width = max(len(n) for n in names)
    for i, n in enumerate(names, 1):
        print(f"  {Fore.CYAN}{i:>2}{Style.RESET_ALL}  {n:<{width}}  {Style.DIM}{describe(project.deployments[n])}{Style.RESET_ALL}")
    while True:
        try:
            answer = ask(f"Number or name{f' [{default}]' if default else ''}: ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            return None
        if not answer and default:
            return default
        if answer.isdigit() and 1 <= int(answer) <= len(names):
            return names[int(answer) - 1]
        if answer in names:
            return answer
        print(f"  Type a number from 1 to {len(names)}, or a deployment's name")
