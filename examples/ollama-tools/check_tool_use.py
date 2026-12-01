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

from modulus.cli.commands.run import load_function
from modulus.core.build import build_providers, build_llms
from modulus.core.parser import TomlParser
from modulus.core.resources.agent import Agent
from modulus.core.resources.tool import Function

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


def build_agent(model_override=None) -> Agent:
    config = TomlParser().parse("modulus.toml")
    if model_override:
        config["llm"]["qwen"].model = model_override

    llm = build_llms(config, build_providers(config))["qwen"]
    agent_config = config["agent"]["greeter"]
    with open(agent_config.prompt[len("@file:"):]) as f:
        prompt = f.read()

    tool_config = config["tool"]["foo"]
    foo = Function("foo", load_function(tool_config.params["function"]))
    return Agent("greeter", llm, prompt, tools={"foo": foo},
                 max_iter=agent_config.params.get("max_tool_iterations", 5))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--runs", type=int, default=3)
    parser.add_argument("--model", help="override the model in modulus.toml, e.g. llama3.1:8b")
    args = parser.parse_args()

    agent = build_agent(args.model)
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
