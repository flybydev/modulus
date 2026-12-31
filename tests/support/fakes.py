# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Shared offline test fakes: deterministic embedders and a scripted LLM."""
from __future__ import annotations

import hashlib

import numpy as np

from modulus.core.resources.llm.messages import LLMResponse, ToolCall


class FakeEmbedder:
    """Each word lights up one of 256 dimensions, so texts sharing words are similar."""

    def __init__(self, model_name="fake-embed"):
        self.model_name = model_name
        self.calls = 0

    def embed(self, text):
        return self.embed_batch([text])[0]

    def embed_batch(self, texts):
        self.calls += 1
        out = []
        for text in texts:
            v = np.zeros(256)
            for word in text.lower().replace(":", " ").replace(",", " ").split():
                v[int(hashlib.md5(word.encode()).hexdigest(), 16) % 256] += 1
            out.append(v.tolist())
        return out


class BrokenEmbedder(FakeEmbedder):
    def embed_batch(self, texts):
        raise ConnectionError("embedding server is down")


class ScriptedLLM:
    """
    Replies with queued responses (text or tool calls) and records the system prompts it saw. A response may be a function,
    called for the reply when its turn comes: for what should happen meanwhile.
    """

    def __init__(self, *responses):
        self.responses = list(responses)
        self.systems = []
        self.messages = []

    def get_model(self):
        return "scripted"

    def chat(self, messages, system=None, tools=None, on_delta=None):
        self.systems.append(system or "")
        self.messages.append(list(messages))
        response = self.responses.pop(0) if self.responses else "ok"
        if callable(response):
            response = response()
        return response if isinstance(response, LLMResponse) else LLMResponse(text=response)


def tool_call(name, **arguments):
    return LLMResponse(text="", tool_calls=[ToolCall(id="1", name=name, arguments=arguments)])


def look(n):
    """A reply that calls the tool `look` with n, under an id of its own."""
    return LLMResponse(text="", tool_calls=[ToolCall(id=f"c{n}", name="look", arguments={"n": n})])


class RepliesToNewest:
    """A model whose replies are made from the newest message's text, which it keeps."""

    def __init__(self, *steps):
        self.steps, self.saw = list(steps), []

    def get_model(self):
        return "scripted"

    def chat(self, messages, system=None, tools=None, on_delta=None):
        newest = messages[-1]
        self.saw.append("".join(r.content for r in newest.tool_results) if newest.role == "tool" else newest.content)
        step = self.steps.pop(0)
        return step(self.saw[-1]) if callable(step) else step if isinstance(step, LLMResponse) else LLMResponse(text=step)


PRICE = {"input": 1.0, "output": 10.0, "cached_input": 0.1}


class PricedLLM(ScriptedLLM):
    """Every reply used 1M input tokens (half of them cached) and 100k output tokens: $0.55 + $1.00."""
    price = PRICE

    def chat(self, *args, **kwargs):
        response = super().chat(*args, **kwargs)
        response.input_tokens, response.cached_input_tokens, response.output_tokens = 1_000_000, 500_000, 100_000
        return response
