"""
Checks whether the greeter agent calls `foo` only when it should.

Run from this folder, with Ollama running:
    python check_tool_use.py              # 3 runs per message
    python check_tool_use.py --runs 10
    python check_tool_use.py --model llama3.1:8b   # compare another model

Models are not deterministic, so each message runs several times.
"""
import argparse
import contextlib
import io
import json

from modulus.core.build import build_agent
from modulus.core.project import load_project
from modulus.core.resources.agent import Agent

# (message, should foo be called?)
CASES = [
    ("say hi to foo", True),
    ("greet foo for me", True),
    ("can you say hello to foo?", True),
    ("say goodbye to foo", False),
    ("who is foo?", False),
    ("tell foo I'm running late", False),
    ("say hi to bar", False),
    ("what's 2 + 2?", False),
]


def greeter(model_override=None) -> Agent:
    """agents/greeter.toml, optionally with another model."""
    config = load_project(".", strict=True).agent_resources("greeter")
    if model_override:
        config["llm"]["qwen"].model = model_override
    agent, _ = build_agent("greeter", config)
    return agent


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--runs", type=int, default=3)
    parser.add_argument("--model", help="override the model in agents/greeter.toml, e.g. llama3.1:8b")
    args = parser.parse_args()

    agent = greeter(args.model)
    print(f"model: {agent.llm.get_model()}, {args.runs} runs per message\n")

    total = passed = 0
    for message, should_call in CASES:
        results = []
        for _ in range(args.runs):
            with contextlib.redirect_stdout(io.StringIO()):  # hide foo's own print
                reply = agent.message(json.dumps({"message": message}))
            called = any(r.name == "foo" for r in agent.last_tool_calls)
            results.append(called == should_call)

        ok = sum(results)
        total += args.runs
        passed += ok
        expected = "call foo" if should_call else "no tool"
        mark = "PASS" if ok == args.runs else "FAIL"
        print(f"[{mark}] {ok}/{args.runs}  {message!r:34} expected: {expected:9}  last reply: {reply.strip()[:60]!r}")

    print(f"\n{passed}/{total} correct")


if __name__ == "__main__":
    main()
