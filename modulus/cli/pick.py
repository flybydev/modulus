# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
Choosing the application `modulus run` and `modulus config` work on: a flow with triggers (a
terminal chat, a chat page, an API endpoint, a Discord command, ...).
"""
import sys
from collections.abc import Callable

from colorama import Fore, Style


def describe(project, name: str) -> str:
    """What a flow is, in a few words: how it's reached, and its description."""
    flow = project.flows[name]
    reached = []
    for trigger in project.flow_triggers(name):
        step = flow.steps[trigger]
        port = step.params.get("port")
        if step.type == "api.request":
            reached.append(f"POST {step.params.get('path') or '/' + trigger}" + (f" :{port}" if port else ""))
        elif step.type == "web.chat":
            reached.append(f"web :{port}" if port else "web")
        elif step.type == "terminal.chat":
            reached.append("terminal")
        else:
            reached.append(step.type + (f" :{port}" if port else ""))
    return ", ".join(dict.fromkeys(reached)) + (f"  {flow.description}" if flow.description else "")


def runnable_flows(project) -> list[str]:
    """The project's own flows that have triggers, so `modulus run` can serve them."""
    return sorted(n for n in project.flows if "." not in n and "@" not in n and project.flow_triggers(n))


def choose_flow(project, name: str | None, command: str,
                ask: Callable[[str], str] = input, interactive: bool | None = None) -> str | None:
    """
    The flow `name`, or one the user picks from a numbered list of flows with triggers (the only one,
    if there's just one). Prints why and returns None when there's none to pick, or the user gives up.
    """
    if name is not None:
        if name in project.flows:
            return name
        error = project.errors.get(f"flows/{name}.toml")
        print(f"{Fore.RED}{error or f'There is no flow called {name}'}{Style.RESET_ALL}")
        return None

    names = runnable_flows(project)
    for path, error in project.errors.items():
        if path.startswith(("flows/", "deployments/")):
            print(f"{Fore.RED}Skipping {path}: {error}{Style.RESET_ALL}")
    if not names:
        print(f"{Fore.RED}{project.root} has no flow with triggers yet, so there's nothing to {command}. Add a "
              f"trigger node (a terminal chat, a chat page, an API endpoint) to a flow, or build one with "
              f"`modulus flow`.{Style.RESET_ALL}")
        return None
    if len(names) == 1:
        return names[0]
    if interactive is None:
        interactive = sys.stdin.isatty()
    if not interactive:
        print(f"Say which flow to {command}: modulus {command} <name>, with one of: {', '.join(names)}")
        return None

    default = "default" if "default" in names else None
    print(f"Which flow? ({project.root})")
    width = max(len(n) for n in names)
    for i, n in enumerate(names, 1):
        print(f"  {Fore.CYAN}{i:>2}{Style.RESET_ALL}  {n:<{width}}  {Style.DIM}{describe(project, n)}{Style.RESET_ALL}")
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
        print(f"  Type a number from 1 to {len(names)}, or a flow's name")


# The name before 0.23, when `modulus run` served deployments
choose_deployment = choose_flow
