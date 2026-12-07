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
    """Replies with queued responses (text or tool calls) and records the system prompts it saw."""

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
        return response if isinstance(response, LLMResponse) else LLMResponse(text=response)


def tool_call(name, **arguments):
    return LLMResponse(text="", tool_calls=[ToolCall(id="1", name=name, arguments=arguments)])
