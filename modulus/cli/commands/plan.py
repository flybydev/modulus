# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

from colorama import Fore, Style
from colorama import init as colorama_init

from modulus.core.project import load_project

colorama_init()


def flatten_project(project):
    """Every resource in the project, keyed (type, name). An agent's blocks are named agent/<block>."""
    flat = {}
    for agent_name, config in project.agents.items():
        for section, blocks in config.items():
            if section == "agent":
                flat[("agent", agent_name)] = blocks
            else:
                for name, block in blocks.items():
                    flat[(section, f"{agent_name}/{name}")] = block
    for name, flow in project.flows.items():
        flat[("flow", name)] = flow
    for name, deployment in project.deployments.items():
        flat[("deployment", name)] = deployment
    return flat

def plan():
    print(f"{Fore.YELLOW}[modulus] note: 'modulus plan' is experimental (apply does not record state yet, so all resources are shown as new).{Style.RESET_ALL}")
    config_resources = flatten_project(load_project("."))

    if not config_resources:
        print(f"{Fore.GREEN}No changes to be made.{Style.RESET_ALL}")
    else:
        print("Planned changes:")
        for rt, name in config_resources:
            print(f"{Fore.GREEN}  + create {rt}.{name}{Style.RESET_ALL}")
