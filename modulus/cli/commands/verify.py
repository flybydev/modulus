# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

import os

from modulus.core.project import PROJECT_FILE, load_project, relative_path
from modulus.core.serving.live import flow_files
from modulus.core.verify import one_of, verify_ollama_online, verify_project
from modulus.core.verify.approvals import ignored_in_workspace


def verify(online: bool = False, flow: str | None = None) -> bool:
    """Check the whole project, or with `flow` only the files that flow uses."""
    if not os.path.isfile(PROJECT_FILE):
        print(f"No {PROJECT_FILE} in this directory. Run `modulus example <folder>` to create a project.")
        return False
    project = load_project(".")
    problems = verify_project(project)
    if flow is not None:
        if flow not in project.flows:
            # A flow file that didn't parse isn't in project.flows: say why, else that there's none
            print(project.errors.get(relative_path("flow", flow)) or f"There is no flow called {flow}{one_of(project.flows)}")
            return False
        used = set(flow_files(project, flow))
        problems = [p for p in problems if p.split(": ", 1)[0] in used]
    if flow is None and (warning := ignored_in_workspace(project)):
        print(f"Warning: {warning}")

    if not problems and online:
        problems = verify_ollama_online(project)
        if flow is not None:
            problems = [p for p in problems if p.split(": ", 1)[0] in used]

    for problem in problems:
        print(problem)
    if problems and flow is not None:
        print(f"\nThe flow {flow} is not valid")
        return False
    if flow is not None:
        print(f"\nThe flow {flow} is valid")
        return True
    if problems:
        print("\nThe Modulus project is not valid")
        return False
    print(f"\nThe Modulus project is valid ({len(project.agents)} agents, {len(project.flows)} flows)")
    return True
