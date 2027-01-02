# Testing in detail

[AGENTS.md](../../AGENTS.md) has the commands and the rules for tests. This page has what you need less often.

## Before tagging a release

Also run the full suite in a CI-like environment: without Rex on `PATH` or in the environment, and without your credentials (an empty home folder, outside `/tmp`, which the sandbox lets commands write to), to catch machine-dependent tests such as one that passes only because you're signed in with `ant auth login`:

```bash
ci_home=$(mktemp -d "$HOME/.cache/modulus-ci.XXXX")
env -u REX_BLOCK -u REX_SERVER -u ANTHROPIC_API_KEY CI=1 HOME="$ci_home" \
    PATH="<PATH without the folder containing rex>" .venv/bin/python -m pytest -q -p no:cacheprovider -n auto
rm -rf "$ci_home"
```

Pushing the tag starts `.github/workflows/publish.yml`, which asserts that the tag matches the version in `pyproject.toml` and waits for CI's result on the same commit of `main`: it runs the checks itself only when none passed.

## How the suite runs

- `tests/conftest.py` keeps the suite fast: test runs that a test starts itself get no parallel workers and skip plugins
  they don't use (`inner_test_runs_start_fast`), git is the real one rather than Apple's `/usr/bin/git` stub, and an idle
  pytest-xdist worker takes tests from a busy one.
- A run of the whole suite, from `scripts/check.sh` or plain pytest, takes its turn with every other full run on the
  machine, the code agent's included, and says so when it waits (`tests/support/suite_lock.py`). Runs of some tests (paths,
  `-k`) don't. The lock is in `~/.modulus`, so the CI-like run above, with a home folder of its own, waits for nobody:
  start it when no other full run is going.
- A test written as `async def` runs in an event loop of its own (`pytest_pyfunc_call` in `tests/conftest.py`), so it needs
  no `asyncio.run` and no plugin. One that calls `asyncio.run` itself stays a plain function.
- A test still running after 300 seconds is ended as hung, with its name and every thread's stack in the output
  (`tests/support/time_limit.py`).

## Fakes and helpers

What several test files use is in `tests/support/`, in modules named for what they give. No test module imports another one
(tested). Those needed most often:

- `fakes.py`: a scripted LLM, one with a price, and a bag-of-words embedder.
- `projects.py` and `deployments.py`: a project written as files, and a deployment of it or one written as TOML.
- `git_repos.py`: git, and commits in a temporary repository. The `repo` fixture (`tests/conftest.py`) is such a repository
  for the code agent.
- `coding_flow.py` and `working_flow.py`: the home project's flows with scripted models.
- `approvals.py`: a scripted classifier, and a person who answers.
- `sessions.py` and `tui.py`: live sessions, and the terminal chat's screen.
- `waiting.py`: waiting, with a deadline, for what a thread or an app does.
- `faults.py`: fakes that inject faults, and running something with a time limit.
- `python_process.py`: another Python that imports this checkout. Start one with it, never with `sys.executable` alone:
  that takes whichever `modulus` is installed.
- `tool_parts.py`: patching a name in every module of the code agent's tools that has it. Patch the names of its git and
  check modules through `git_and_checks`, and those of its shell modules through `shell`.

Fake Gemini and Anthropic clients (and a local stand-in for the Anthropic API) are in `tests/core/llm/test_gemini.py` and
`tests/core/llm/test_anthropic.py`, their only users. A fixture is in the `conftest.py` of the nearest folder that covers its
users, or in a support module that `tests/conftest.py` loads (`pytest_plugins`) when they're in several folders.

## Where the tests are

`tests/` mirrors the source: the tests of `modulus/core/sessions/reports.py` are in `tests/core/sessions/test_reports.py`, and
those of the code agent's tools (`modulus/templates/home/functions/code_tools/`) in `tests/code_agent/`, with a folder for each
of their packages (`approvals`, `checks`, `coordination`, `editing`, `git`, `shell`). A file is named for its module, or for the behavior it checks when that takes several. Two folders mirror
nothing: `tests/support/` has the helpers and fakes that several test files use, and `tests/repository/` checks this repository
and its test suite.

The less obvious files:

- `core/test_faults.py`: fault injection, with `tests/support/faults.py`
- `core/test_resume_properties.py`: crash consistency
- `core/flow/test_flow_properties.py`: Hypothesis property tests
- `core/test_replays.py`: recorded replays, with `tests/support/replay.py` and `tests/replays/`
- `core/llm/test_llm_golden.py`: golden files, with `tests/golden/`
- `cli/test_home.py`: which project a command uses, the home template and the terminal chat. `cli/test_home_updates.py`: a home
  from an earlier version. `cli/test_flow_agent.py`: Modulus Flow
- `code_agent/test_routing.py`: the code flow, from a request to the agent that does it. The tests that run the flow around a
  temporary git repository, here and in `code_agent/checks/` and `code_agent/git/`, share `tests/support/coding_flow.py`
- `core/agent/test_watchdog.py`: the stall watchdog
- `core/test_invariants.py`: runtime invariants (`modulus/core/invariants.py`, on in tests with `MODULUS_STRICT=1`)
