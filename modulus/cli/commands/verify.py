# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

import os

from modulus.core.project import PROJECT_FILE, load_project
from modulus.core.verify import (
    AGENT_CHECKS,
    MEMORY_NUMBERS,
    _setting,
    flow_path,
    function_problem,
    one_of,
    positive_number,
    provider_key,
    unresolved,
    verify_agent,
    verify_agent_file,
    verify_agent_skills,
    verify_agent_tools,
    verify_condition,
    verify_deployment,
    verify_embedding,
    verify_flow,
    verify_flow_step,
    verify_llm,
    verify_memory,
    verify_ollama_online,
    verify_project,
    verify_prompt,
    verify_provider,
    verify_skills,
    verify_tool,
)


def verify(online: bool = False) -> bool:
    if not os.path.isfile(PROJECT_FILE):
        print(f"No {PROJECT_FILE} in this directory. Run `modulus init` first.")
        return False
    project = load_project(".")
    problems = verify_project(project)

    if not problems and online:
        problems = verify_ollama_online(project)

    for problem in problems:
        print(problem)
    if problems:
        print("\nThe Modulus project is not valid")
        return False
    print(f"\nThe Modulus project is valid ({len(project.agents)} agents, {len(project.flows)} flows, "
          f"{len(project.deployments)} deployments)")
    return True
