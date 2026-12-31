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
- A test still running after 300 seconds is ended as hung, with its name and every thread's stack in the output
  (`tests/support/time_limit.py`).

## Fakes

- A scripted LLM and a bag-of-words embedder in `tests/support/fakes.py`.
- A deployment written as TOML in `tests/support/deployments.py`.
- Fault-injecting fakes and bounded-execution helpers in `tests/support/faults.py`.
- Fake Gemini and Anthropic clients (and a local stand-in for the Anthropic API) in `tests/core/llm/test_gemini.py` and
  `tests/core/llm/test_anthropic.py`.
- A temporary git repository for the code agent in `tests/code_agent/test_code.py`.
- A temporary folder for run checkpoints (`tests/conftest.py`).

## Where the tests are

`tests/` mirrors the source: the tests of `modulus/core/sessions/reports.py` are in `tests/core/sessions/test_reports.py`, and
those of the code agent's tools (`modulus/templates/home/functions/code_tools/`) in `tests/code_agent/`, with a folder for each
of their packages. A file is named for its module, or for the behavior it checks when that takes several. Two folders mirror
nothing: `tests/support/` has the helpers and fakes that several test files use, and `tests/repository/` checks this repository
and its test suite.

The less obvious files:

- `core/test_faults.py`: fault injection, with `tests/support/faults.py`
- `core/test_resume_properties.py`: crash consistency
- `core/flow/test_flow_properties.py`: Hypothesis property tests
- `core/test_replays.py`: recorded replays, with `tests/support/replay.py` and `tests/replays/`
- `core/llm/test_llm_golden.py`: golden files, with `tests/golden/`
- `cli/test_home.py`: the home project and Flow
- `code_agent/test_code.py`: the code agent
- `core/agent/test_watchdog.py`: the stall watchdog
- `core/test_invariants.py`: runtime invariants (`modulus/core/invariants.py`, on in tests with `MODULUS_STRICT=1`)
