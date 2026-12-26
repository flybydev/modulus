# Agent orchestration

This guide is about putting agents together: which shapes work exist, what each is good for, and how to write each one in Modulus. The building blocks themselves (agents, flows, and the triggers and replies that connect flows to people) are described in full in [Agents](agents.md), [Flows](flows.md) and [Triggers and replies](triggers.md); here they're used.

Every example is a complete flow you can drop into a project's `flows/` folder, with agents of the names it uses in `agents/`.

## The mental model

- An **agent** is one model working on one request: it reads its instructions and what it was sent, calls tools as many rounds as it needs, and answers with text. It knows nothing about the flow it's in.
- A **flow** decides what each agent is sent and where its answer goes. Nodes pass text to each other: the first node gets the request, and every later node gets the request plus the answers that led to it (under `## From <node>`).
- **Nodes** are the parts of a flow. Besides agents and other flows, a node can run without a model: an HTTP call, a Python function, a template, reading or writing a file. Those are instant and free, and they're how a flow does what models shouldn't.
- **Triggers and replies** are the nodes where work comes into a flow (a terminal chat, a chat page, an HTTP endpoint, Discord) and where its answers go out. The examples here leave them out: keep the work in a flow without triggers, and reach it from a small flow that has them.
- An agent can also hand a task to another agent directly, as a tool. That's orchestration inside one node, decided by the model, as opposed to orchestration by the flow, decided by you.

The question to ask for each piece of work is: who should decide what happens next? If you know in advance, write it in the flow (edges, conditions, function nodes). If it depends on judgment about the content, let an agent decide (routes it picks, tools it calls).

## Pipelines

Nodes in a line, each building on the one before. Use it when the work splits into stages with different jobs, so each stage gets a focused prompt and the right model.

```toml
# flows/summarize.toml
[node.fetch]
type = "http"
url = "{input}"                      # the request is a URL; the output is the response body
next = ["clean"]

[node.clean]
type = "function"
function = "functions/text.strip_html"
next = ["summarize"]

[node.summarize]
agent = "summarizer"                 # a mid-tier model: the actual reading
next = ["headline"]

[node.headline]
agent = "headliner"                  # a cheap model: one line from the summary
```

Nodes without a model cost nothing and make the agents' jobs smaller. A template node can wrap an answer in instructions for the next agent:

```toml
[node.brief]
type = "template"
template = """Write a briefing for a pilot about {input.city}.

Research notes:
{from.researcher}"""
next = ["writer"]
```

## Fan-out and join

One node passes its answer to several; they run at the same time; a node they all lead to waits for every one and gets all their answers. Use it for independent views of the same input: several reviewers, several sources, several drafts to choose from.

```toml
# flows/second_opinions.toml
[node.question]
type = "template"
template = "{input}"
next = ["optimist", "skeptic", "historian"]

[node.optimist]
agent = "optimist"
next = ["judge"]

[node.skeptic]
agent = "skeptic"
next = ["judge"]

[node.historian]
agent = "historian"
next = ["judge"]

[node.judge]
agent = "judge"                      # gets the request and all three answers, in the file's order
```

The three middle nodes run in parallel, so the flow takes about as long as the slowest of them. The join gets their answers in the order of the file, whichever finished first, so results don't depend on timing. A join waits only for branches that were actually taken (see conditions below). `parallel = false` under `[flow]` runs ready nodes one at a time, for local models that can only serve one request anyway.

The same agent can appear in several nodes (`[node.second] agent = "skeptic"`): each node runs its own copy, so they can work at the same time.

## Critic loops

An author drafts, a critic approves or sends it back. Use it when quality matters more than speed and "good enough" can be judged: correctness of an answer, a document against requirements, code against tests.

```toml
# flows/draft.toml
[flow]
start = "writer"
max_rounds = 3                       # at most three drafts
on_max_rounds = "give_up"            # where to go if the critic still isn't satisfied

[node.writer]
agent = "writer"
keep_context = true                  # sent back, it carries on its own conversation
next = ["critic"]

[node.critic]
agent = "critic"
routes = [
    { label = "approved", to = "@exit", when = "The draft meets every requirement" },
    { label = "revise", to = "writer", when = "Something needs fixing: say exactly what" },
]

[node.give_up]
type = "template"
template = "{from.writer}\n\n---\nThe critic still had concerns after 3 rounds:\n{from.critic}"
```

Three things make critic loops work well:

- **A clear bar.** The critic's `when` descriptions and prompt should say what "done" means. A vague critic sends everything back.
- **What the author sees on the way back.** By default an agent in a loop gets the request, the critique, and its own previous answer. With `keep_context = true` it keeps its whole conversation instead (what it read, the tools it called), and is sent only the critique, which is cheaper and usually better for agents that did real work with tools.
- **A limit.** Every loop is capped by `max_rounds`. Without `on_max_rounds`, the flow ends with the last answer of the node that wanted to go round again.

A critic doesn't have to be a model. A function node that runs the tests, validates JSON or checks a number makes a loop that stops exactly when the work is right (see [checks without a model](#checks-without-a-model)).

## Routers

A cheap agent reads the request and picks who handles it. Use it when requests vary: most are simple and a few are hard, or they need different tools entirely.

```toml
# flows/assistant.toml
[node.router]
agent = "router"                     # a cheap model with no tools: it only picks
routes = [
    { label = "chat", to = "chat", when = "Small talk or a simple question" },
    { label = "research", to = "research", when = "Needs looking things up or careful reasoning" },
    { label = "code", to = "code", when = "A request to write or change code" },
]

[node.chat]
agent = "chatter"

[node.research]
flow = "research"                    # a whole flow as one node

[node.code]
flow = "code"
```

The agent picks a route by ending its reply with `ROUTE: <label>` (Modulus adds the instructions to its prompt and removes the line from its answer). If it doesn't name one, the first route without a condition is taken, so put the safe choice first.

Routes can also be decided without a model, by what the answer contains:

```toml
routes = [
    { label = "urgent", to = "pager", if = { json = "severity", op = ">=", value = 4 } },
    { label = "billing", to = "billing", contains = "invoice" },
    { label = "other", to = "triage" },          # no condition: the fallback
]
```

For a router that should be cheap and still safe, have it answer with a route and a confidence as JSON, and let a function node decide: take the router's choice when it's sure, and the most capable route otherwise. A misroute then costs a little money instead of a wrong answer. The coder does exactly this (`route` in its `functions/code.py`).

## A lead and its helpers

An agent can hand tasks to other agents as tools. The lead decides what to delegate and when, the helper starts from the task alone with its own model, prompt and tools, and its answer comes back as the tool's result. Use it for open-ended work where you can't draw the flow in advance: the lead plans as it goes.

```toml
# agents/lead.toml
[agent]
llm = "strong"
tools = ["explore", "delegate", "read_file", "edit_file"]
max_cost = 2.00                      # the lead and everything it hands out

[tool.explore]
type = "agent"
agent = "explorer"                   # cheap model, read-only tools
read_only = true                     # several explore tasks in one turn run at the same time
description = "Hand a search to a fast, cheap agent and get a short report with file:line references"

[tool.delegate]
type = "agent"
agent = "worker"                     # mid model, can edit files and run commands
description = "Hand a well-specified change to a cheaper agent: say exactly what, where, and how to check it"
```

Why it pays off: a model's cost is mostly its prompt times its turns, and everything the lead reads stays in its prompt for every later turn. A helper that reads twenty files and reports back three lines keeps the lead's prompt small and puts the reading on a cheaper model.

What Modulus takes care of:

- **Budgets** chain: what a helper spends counts toward the lead's `max_cost`, and toward the flow's.
- **Loops** are refused: an agent can't hand a task to an agent that's already working for it, however deep.
- **Parallelism**: with `read_only = true`, several tasks for the same helper in one turn run at the same time, each on its own copy of the agent.
- **Visibility**: the helper's model turns and tool calls show nested under the lead's, in the terminal, the chat page and the trace.

Write the tool's `description` like a brief for a capable colleague: what kind of task to hand over, and what to include. The helper sees nothing of the lead's conversation.

## Checks without a model

A function node is plain Python: it gets the text that arrived (and optionally a context with earlier nodes' answers, the session and `[vars]`), and returns text. Return JSON and the flow can branch on it.

```python
# functions/checks.py
import json, subprocess

def run_tests(text: str) -> str:
    done = subprocess.run(["pytest", "-q"], capture_output=True, text=True)
    return json.dumps({"passed": done.returncode == 0, "output": done.stdout[-3000:]})
```

```toml
# flows/fix.toml
[flow]
start = "fixer"
max_rounds = 4

[node.fixer]
agent = "fixer"
keep_context = true
next = ["tests"]

[node.tests]
type = "function"
function = "functions/checks.run_tests"
timeout = 600
next = [
    { to = "done", if = { json = "passed", value = true } },
    { to = "fixer", else = true },           # the failures go back to the fixer
]

[node.done]
type = "template"
template = "{from.fixer}"
```

Use checks for anything a model shouldn't be trusted to judge about itself: whether code compiles, tests pass, output parses, a value is in range, a file exists. They're instant, free and never wrong in the way a model can be. A good rule: let models do the work and the judgment calls, and let code verify.

Conditions work on any edge, not only after function nodes:

| Test | Passes when |
| --- | --- |
| `contains = "text"` | the answer contains the text (any case) |
| `regex = "^yes\\b"` | the answer matches |
| `json = "path", op = ">", value = 0.8` | a field of the answer, read as JSON, compares as asked |
| `function = "functions/checks.urgent"` | a Python function returns something truthy |
| `tool = "approve"` | the node's agent called this tool, and the call succeeded |
| `not = true` | flips the result |

## People in the loop

A tool can ask the person running the request and wait for the answer:

```python
# functions/ops.py
from modulus.core.resources.human import ask_user
from modulus.core.resources.tool import function

@function("Restart a service")
def restart(service: str) -> str:
    if ask_user(f"Restart {service}? It will drop current connections.", ["yes", "no"]) != "yes":
        return "The person said no"
    ...
```

The terminal chat pauses and asks; the answer goes back to the tool. Give an agent the `ask_user` tool itself (as the coder does) and it can ask clarifying questions when a request is ambiguous. A request from somewhere no one can answer (an API call, `-p` mode) gets an error the agent can work around, so the same flow runs unattended. A trigger can also hold the question for as long as it takes: the Discord pack posts it in the run's thread with a button per choice, and the run waits, without holding a thread, until someone answers (see [Triggers and replies: asking and waiting](triggers.md#asking-and-waiting)).

The coder's `@plan` route is a pattern worth copying: until the person approves the plan through `ask_user`, the tools that change files refuse. Enforcing an approval in a tool, rather than asking the model to wait for one, makes it hold.

## Reliability

Models and services fail. Each node can say what happens then:

```toml
[node.lookup]
type = "http"
url = "https://api.example.com/search?q={input|url}"
timeout = 10
retries = 2                          # try again, waiting 1s then 2s
retry_delay = 1
on_error = "apology"                 # then send the error to this node (or "@exit")
next = ["answer"]
```

And each model can have a fallback, used for a turn when the first is overloaded, rate limited or down:

```toml
[llm.main]
provider = "vertex"
model = "gemini-4-carbon"
fallback = "backup"

[llm.backup]
provider = "anthropic"
model = "claude-sonnet-5-5"
```

Every run is checkpointed after each node, so one that fails can be resumed from the failed node once the cause is fixed (`modulus resume`), without repeating the nodes that worked. An agent node that stopped or crashed carries on from the round of tool calls it reached, with its spending carried over, so nothing is charged twice.

## Choosing a shape

| You want | Use |
| --- | --- |
| Separate stages with different jobs | A pipeline, with nodes between agents |
| Independent views of the same input | Fan-out and join |
| Quality you can judge | A critic loop, with a model or code as the critic |
| Requests that vary in difficulty or kind | A router, cheap model first, safe fallback |
| Open-ended work you can't plan in advance | A lead with helpers as tools |
| Certainty about something checkable | A function node, and route on its answer |
| A person's say on risky actions | `ask_user` in the tool that takes the action |

And for cost and speed, in rough order of impact:

1. **Fewer turns** beat cheaper tokens: every turn resends the whole prompt. Batch tool calls, give agents tools that find before they read, and use checks instead of extra model reviews.
2. **Smaller prompts**: hand reading-heavy work to helpers, set `compact_at`, keep changing text out of the system prompt (`turn_context`).
3. **Cheaper models where they're enough**: routing, searching and formatting rarely need the strongest model. Set tiers in `[vars]` and pick per agent.
4. **Budgets everywhere**: `max_cost` on agents and flows, so a runaway loop costs dollars, not hundreds.

## Measuring

A change to a prompt, a model or a flow should be judged on evidence. An eval file lists requests and checks; `modulus eval` runs them through a flow, scores them, and compares with the last run:

```toml
# evals/support.toml
flow = "support"

[[case]]
name = "refund_policy"
input = "Can I get a refund after 30 days?"
expect_contains = [["no", "not"], "30 days"]

[[case]]
name = "routing"
input = "My invoice is wrong"
expect_regex = "billing"
```

```bash
modulus eval evals/support.toml --runs 3
```

Every run is also kept with its full trace (`modulus runs`), and `modulus replay <id>` runs a past request again after a change, showing both answers side by side. See [Running](running.md#evals).

## A worked example: the code agent

`modulus` (running the `code` flow) combines most of these patterns, and its files are in your home project to read. `flows/code.toml` is only a terminal chat, the `coding` flow and a reply; the patterns are in `flows/coding.toml`, the work itself:

| Pattern | In the code agent |
| --- | --- |
| Router with a safe fallback | `rules` (prefixes, no model), `triage` (cheap model, JSON with a confidence), `route` (a function: unsure goes to the lead) |
| Lead and helpers | The lead hands searches to `explore` (cheap, parallel), changes to `delegate`, second opinions to `review` |
| Checks without a model | `baseline` snapshots the files; `check` runs the tests and counts only new failures |
| Critic loops | Failed checks and the reviewer's findings send the lead back, with `keep_context` |
| People in the loop | `ask_user`, command approvals, and `@plan`, enforced in the editing tools |
| Reliability and cost | Budgets on every agent and the flow, compaction by a cheaper model, tiers from `[vars]` |
| Measuring | `evals/code.toml` in this repository |

`modulus config code` opens it as node graphs.
