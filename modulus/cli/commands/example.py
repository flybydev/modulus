# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""modulus example: a small research project to start from."""

import os

PROJECT = """# ============================
# Modulus project
# ============================
#   agents/        one file per agent: its prompt, LLM, tools and memory
#   flows/         how agents pass work to each other, and how people reach them: a flow's
#                  triggers (chat pages, API endpoints, a terminal chat) and replies
#
#   modulus config   edit everything as node graphs
#   modulus run app  serve flows/app.toml

# ----------------------------
# [vars]
# Values for @var:NAME references in any file
# ----------------------------
[vars]
# OPENAI_API_KEY = "sk-..."   # then api_key = "@var:OPENAI_API_KEY"
"""

AGENT = """[agent]
description = "{description}"
prompt = "@file:prompts/{name}.prompt"
llm = "default"
tools = []

# ----------------------------
# The model this agent thinks with
# ----------------------------
[provider.openai]
type = "openai"
api_key = "@env:OPENAI_API_KEY"   # use @var:NAME for a value from modulus.toml's [vars]

[llm.default]
provider = "openai"
model = "gpt-4o"
temperature = {temperature}
"""

FLOW = """# Research a question, analyse what was found, and check it. The verifier either approves the
# answer (the flow ends) or sends it back to the researcher with what to fix, up to max_rounds times.
[flow]
description = "Research a question until the verifier approves the answer"
start = "researcher"
max_rounds = 3

[node.researcher]
agent = "researcher"
next = ["analyst"]

[node.analyst]
agent = "analyst"
next = ["verifier"]

[node.verifier]
agent = "verifier"
routes = [
    { label = "approved", to = "@exit", when = "The answer is correct, complete and supported by the evidence" },
    { label = "revise", to = "researcher", when = "Something is missing, wrong or unsupported" },
]
"""

APP = """# How people reach the research flow: an HTTP endpoint and a chat page, both on port 8080.
# Each request runs flows/research.toml, and the answer goes back to whichever sent it.
[flow]
description = "Research questions over HTTP or on a chat page"

# POST /research {"question": "..."} runs the flow and responds with its answer
[node.ask]
type = "api.request"
path = "/research"
port = 8080
input_schema = { question = "string" }
next = ["research"]

# A chat page at http://localhost:8080/chat, opened by `modulus run app`
[node.chat]
type = "web.chat"
path = "/chat"
port = 8080
title = "Research"
next = ["research"]

[node.research]
flow = "research"
next = ["ask_reply", "chat_reply"]

[node.ask_reply]
type = "api.response"

[node.chat_reply]
type = "web.reply"
"""

FUNCTION = """from modulus.core.resources.tool import function


@function("Returns true if x is even")
def foofn(x: int) -> bool:
    \"\"\"
    Args:
        x: The integer to check
    \"\"\"
    return x % 2 == 0
"""

PROMPTS = {
    "researcher": """You are a PhD level researcher.

Answer the request with clear, well-organized findings, and give the evidence for each claim.
Do not make information up.

If you are given your previous answer and feedback from a verifier, fix exactly what the verifier
asked for and return the complete, improved answer.
""",
    "analyst": """You are a PhD level analyst.

You are given a request and a researcher's findings. Analyze the findings: weigh the evidence,
point out weak or unsupported claims, and write the best answer to the request that the evidence supports.

Be clear and concise, and do not make anything up.
""",
    "verifier": """You are a meticulous fact checker.

You are given a request and a proposed answer. Check that the answer is correct, complete, and
supported by the evidence given.

If it is, repeat the final answer as it should be given to the user.
If it isn't, list exactly what is missing, wrong or unsupported, so the researcher can fix it.
""",
}

AGENTS = {
    "researcher": ("Finds evidence and drafts an answer", "0.7"),
    "analyst": ("Weighs the evidence and writes the answer", "0.3"),
    "verifier": ("Checks the answer, and approves it or sends it back", "0.0"),
}


def _write(path: str, text: str) -> None:
    if os.path.exists(path):
        return
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)


def create_example(directory: str):
    """Create the research example project (`modulus example <folder>`)."""
    os.makedirs(directory, exist_ok=True)
    if os.path.isfile(os.path.join(directory, "modulus.toml")):
        print("There's already a Modulus project there")
        return

    files = {
        "modulus.toml": PROJECT,
        "flows/research.toml": FLOW,
        "flows/app.toml": APP,
        "functions/foo.py": FUNCTION,
    }
    for name, (description, temperature) in AGENTS.items():
        files[f"agents/{name}.toml"] = AGENT.format(name=name, description=description, temperature=temperature)
        files[f"prompts/{name}.prompt"] = PROMPTS[name]

    for path, text in files.items():
        _write(os.path.join(directory, path), text)
    print(f"Created a Modulus project in {os.path.abspath(directory)}")
    print("  modulus config   edit agents and flows")
    print("  modulus run app  serve flows/app.toml (needs OPENAI_API_KEY)")
