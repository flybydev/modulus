# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

import os

from modulus.cli.pick import runnable_flows
from modulus.core.live import flow_files
from modulus.core.project import PROJECT_FILE, load_project, relative_path
from modulus.core.verify import (
    AGENT_CHECKS as AGENT_CHECKS,
)
from modulus.core.verify import (
    MEMORY_NUMBERS as MEMORY_NUMBERS,
)
from modulus.core.verify import (
    _setting as _setting,
)
from modulus.core.verify import (
    flow_path as flow_path,
)
from modulus.core.verify import (
    function_problem as function_problem,
)
from modulus.core.verify import (
    one_of as one_of,
)
from modulus.core.verify import (
    positive_number as positive_number,
)
from modulus.core.verify import (
    provider_key as provider_key,
)
from modulus.core.verify import (
    unresolved as unresolved,
)
from modulus.core.verify import (
    verify_agent as verify_agent,
)
from modulus.core.verify import (
    verify_agent_file as verify_agent_file,
)
from modulus.core.verify import (
    verify_agent_skills as verify_agent_skills,
)
from modulus.core.verify import (
    verify_agent_tools as verify_agent_tools,
)
from modulus.core.verify import (
    verify_condition as verify_condition,
)
from modulus.core.verify import (
    verify_embedding as verify_embedding,
)
from modulus.core.verify import (
    verify_flow as verify_flow,
)
from modulus.core.verify import (
    verify_flow_step as verify_flow_step,
)
from modulus.core.verify import (
    verify_llm as verify_llm,
)
from modulus.core.verify import (
    verify_memory as verify_memory,
)
from modulus.core.verify import (
    verify_ollama_online,
    verify_project,
)
from modulus.core.verify import (
    verify_prompt as verify_prompt,
)
from modulus.core.verify import (
    verify_provider as verify_provider,
)
from modulus.core.verify import (
    verify_skills as verify_skills,
)
from modulus.core.verify import (
    verify_tool as verify_tool,
)
from modulus.core.verify.approvals import ignored_in_workspace


def _stale(problem: str) -> bool:
    """A file from before 0.23 that nothing reads any more: worth saying, but it can't break a flow."""
    return problem.startswith("deployments/")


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
    elif runnable_flows(project):
        for problem in (p for p in problems if _stale(p)):
            print(f"Not used: {problem}")
        problems = [p for p in problems if not _stale(p)]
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
