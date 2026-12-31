# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Image input: attachments, the saved conversation, the adapters' requests, `images = false`, `--image`."""
from __future__ import annotations

import base64
import json
import os
import time
from pathlib import Path

import pytest

from modulus.core.resources.attachments import ImageError, ImageStore, image_path, load_image, take_images, with_images
from modulus.core.resources.llm.messages import Image, Message, ToolCall, ToolResult
from modulus.core.resources.memory import LocalConversationMemory, Turn
from tests.support.fakes import ScriptedLLM, tool_call
from tests.support.llm_requests import capture_request

PNG = b"\x89PNG\r\n\x1a\n" + b"pixels"


@pytest.fixture
def png(tmp_path) -> Path:
    path = tmp_path / "shot one.png"
    path.write_bytes(PNG)
    return path


def test_image_path_forms(png):
    assert image_path(str(png)) == png
    assert image_path(f"'{png}'") == png
    assert image_path(f'"{png}"') == png
    assert image_path(str(png).replace(" ", "\\ ")) == png
    assert image_path("file://" + str(png).replace(" ", "%20")) == png
    assert image_path("shot one.png", png.parent) == png
    assert image_path(str(png.parent / "missing.png")) is None
    assert image_path("notes.txt") is None
    assert image_path(f"{png}\nmore") is None


def test_load_image_errors(tmp_path):
    (tmp_path / "a.txt").write_text("x")
    (tmp_path / "empty.png").write_bytes(b"")
    for name in ("a.txt", "empty.png", "missing.png"):
        with pytest.raises(ImageError):
            load_image(tmp_path / name)


def test_store_resolves_placeholders_at_files_and_held_images(png):
    store = ImageStore()
    first = store.paste(str(png))
    assert first.startswith("[image #1")
    text, images, problems = store.resolve(f"look {first} and @'{png.name}'", png.parent)
    assert [i.data for i in images] == [PNG, PNG] and not problems
    assert "[image #2" in text and "@" not in text

    held = store.hold(Image("image/png", b"held", "clip.png"))
    text, images, _ = store.resolve("what is this?")
    assert [i.data for i in images] == [b"held"] and held.split(":")[0] in text
    # Held once: the next request doesn't carry it
    assert store.resolve("again")[1] == []


def test_deleting_a_placeholder_drops_its_image(png):
    store = ImageStore()
    placeholder = store.paste(str(png))
    assert store.resolve("no image here")[1] == []
    assert len(store.resolve(placeholder)[1]) == 1


def test_take_images_hands_them_over_once():
    image = Image("image/png", PNG, "a.png")
    assert take_images() == []
    with with_images([image]):
        assert take_images() == [image]
        assert take_images() == []
    assert take_images() == []


def test_conversation_saves_reloads_and_prunes_images(tmp_path, monkeypatch):
    now = time.time()
    memory = LocalConversationMemory("m", path=str(tmp_path))
    memory.append("s", "a", Turn("hi", "ok", at=now - 10, images=[Image("image/png", PNG, "a.png")]))
    memory.append("s", "a", Turn("again", "ok", at=now, images=[Image("image/jpeg", b"\xff\xd8jpg", "b.jpg")]))
    assert len(list((tmp_path / "images").iterdir())) == 2

    reloaded = LocalConversationMemory("m", path=str(tmp_path))
    turns = reloaded.history("s", "a")
    assert [(i.media_type, i.data, i.name) for t in turns for i in t.images] == \
        [("image/png", PNG, "a.png"), ("image/jpeg", b"\xff\xd8jpg", "b.jpg")]

    def age():
        for file in (tmp_path / "images").iterdir():
            os.utime(file, (now - 7200, now - 7200))

    # Another session sends the forgotten image again, and this one prunes before that turn is saved
    assert reloaded.forget_since("s", now - 5) == 1
    age()
    other = LocalConversationMemory("m", path=str(tmp_path))
    write = other._write_turn

    def pruned_meanwhile(turn):
        entry = write(turn)
        reloaded._prune_images()
        return entry
    monkeypatch.setattr(other, "_write_turn", pruned_meanwhile)
    other.append("t", "a", Turn("mine", "ok", at=now, images=[Image("image/jpeg", b"\xff\xd8jpg", "b.jpg")]))
    [turn] = LocalConversationMemory("m", path=str(tmp_path)).history("t", "a")
    assert [i.data for i in turn.images] == [b"\xff\xd8jpg"]

    age()
    assert other.forget_since("t", 0) == 1
    assert [p.suffix for p in (tmp_path / "images").iterdir()] == [".png"]


MESSAGES = [Message(role="user", content="what is this?", images=[Image("image/png", PNG, "a.png")])]


@pytest.mark.parametrize("provider", ["openai", "anthropic", "gemini", "ollama"])
def test_adapters_send_the_image(provider):
    request = capture_request(provider, "", MESSAGES, None)
    text = json.dumps(request, default=repr)
    assert base64.b64encode(PNG).decode() in text or repr(PNG) in text or PNG.decode("latin-1") in text


@pytest.mark.parametrize("provider", ["openai", "anthropic", "gemini", "ollama"])
def test_images_false_leaves_images_out_and_warns_once(provider, capsys, monkeypatch):
    from modulus.core.resources.llm.llm import LLM

    monkeypatch.setattr(LLM, "accepts_images", lambda self: False)
    request = capture_request(provider, "", MESSAGES, None)
    assert base64.b64encode(PNG).decode() not in json.dumps(request, default=repr)
    assert "can't take images" in capsys.readouterr().out


def test_images_false_param_and_single_warning(capsys):
    from modulus.core.resources.llm.ollama_llm import OllamaLLM

    llm = OllamaLLM(None, "qwen3:8b", {"images": False})
    assert not llm.accepts_images()
    assert all(not m.images for m in llm.without_unsupported_images(MESSAGES))
    llm.without_unsupported_images(MESSAGES)
    assert capsys.readouterr().out.count("warning") == 1
    assert MESSAGES[0].images


def test_headless_image_errors_return_false(tmp_path, monkeypatch, capsys):
    import importlib

    run_module = importlib.import_module("modulus.cli.commands.run")
    for path, text in {"modulus.toml": "", "flows/echo.toml": '[node.say]\ntype = "template"\ntemplate = "heard {input}"\n',
                       "flows/app.toml": '[node.chat]\ntype = "terminal.chat"\nnext = ["f"]\n[node.f]\nflow = "echo"\nnext = ["r"]\n'
                                        '[node.r]\ntype = "terminal.reply"\n'}.items():
        (tmp_path / path).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / path).write_text(text)
    (tmp_path / "a.txt").write_text("x")
    monkeypatch.chdir(tmp_path)
    for bad in ("missing.png", "a.txt"):
        assert not run_module.headless_flow("app", "hi", "s", "text", None, images=[bad])
        assert capsys.readouterr().err.strip()


def test_headless_relative_image_resolves_against_modulus_cwd(tmp_path, monkeypatch):
    import importlib

    run_module = importlib.import_module("modulus.cli.commands.run")
    project, work = tmp_path / "project", tmp_path / "work"
    for path, text in {"modulus.toml": "", "flows/echo.toml": '[node.say]\ntype = "template"\ntemplate = "heard {input}"\n',
                       "flows/app.toml": '[node.chat]\ntype = "terminal.chat"\nnext = ["f"]\n[node.f]\nflow = "echo"\nnext = ["r"]\n'
                                        '[node.r]\ntype = "terminal.reply"\n'}.items():
        (project / path).parent.mkdir(parents=True, exist_ok=True)
        (project / path).write_text(text)
    work.mkdir()
    (work / "square.png").write_bytes(PNG)
    monkeypatch.setenv("MODULUS_CWD", str(work))
    monkeypatch.chdir(project)
    assert run_module.headless_flow("app", "hi", "s", "text", None, images=["square.png"])


def _fake_clipboard(monkeypatch, types: str, data: bytes, tools=("wl-paste",)):
    """Stand in for wl-paste: `types` is what --list-types prints, `data` what reading a type returns."""
    from modulus.core.resources import attachments
    calls = []

    def run(command):
        calls.append(command)
        return types.encode() if "--list-types" in command else data

    monkeypatch.setattr(attachments, "_run", run)
    monkeypatch.setattr(attachments.sys, "platform", "linux")
    monkeypatch.setattr(attachments.shutil, "which", lambda tool: f"/usr/bin/{tool}" if tool in tools else None)
    return calls


def test_clipboard_image_reads_the_best_type(monkeypatch):
    from modulus.core.resources import attachments
    calls = _fake_clipboard(monkeypatch, "text/plain\nimage/png\n", PNG)
    image = attachments.clipboard_image()
    assert image.data == PNG and image.media_type == "image/png"
    assert ["wl-paste", "--type", "image/png"] in calls


def test_clipboard_image_says_why_it_can_not_paste(monkeypatch):
    from modulus.core.resources import attachments
    _fake_clipboard(monkeypatch, "text/plain\n", b"")
    with pytest.raises(ImageError, match="no image on the clipboard"):
        attachments.clipboard_image()
    _fake_clipboard(monkeypatch, "", b"", tools=())
    with pytest.raises(ImageError, match="wl-clipboard"):
        attachments.clipboard_image()


def test_clipboard_image_on_a_mac_reads_the_file_osascript_writes(monkeypatch):
    from modulus.core.resources import attachments

    def run(command):
        Path(command[2].split('POSIX file "')[1].split('"')[0]).write_bytes(PNG)
        return b""

    monkeypatch.setattr(attachments, "_run", run)
    monkeypatch.setattr(attachments.sys, "platform", "darwin")
    assert attachments.clipboard_image().data == PNG
    monkeypatch.setattr(attachments, "_run", lambda command: None)
    with pytest.raises(ImageError):
        attachments.clipboard_image()


TOOL_TURNS = [
    Message(role="user", content="check the plot"),
    Message(role="assistant", content="", tool_calls=[ToolCall("c1", "read_file", {"path": "plot.png"})]),
    Message(role="tool", tool_results=[ToolResult("c1", "read_file", "plot.png (image)", images=[Image("image/png", PNG, "plot.png")])]),
]


@pytest.mark.parametrize("provider", ["openai", "anthropic", "gemini", "ollama"])
def test_images_false_also_leaves_out_a_tools_images_with_a_note(provider, monkeypatch, capsys):
    from modulus.core.resources.llm.llm import LLM

    monkeypatch.setattr(LLM, "accepts_images", lambda self: False)
    text = json.dumps(capture_request(provider, "", TOOL_TURNS, None), default=repr)
    assert base64.b64encode(PNG).decode() not in text
    assert "can't take images" in text
    assert TOOL_TURNS[2].tool_results[0].images


@pytest.mark.parametrize("provider", ["openai", "anthropic", "gemini", "ollama"])
def test_a_tools_images_reach_a_model_that_takes_them(provider):
    text = json.dumps(capture_request(provider, "", TOOL_TURNS, None), default=repr)
    assert base64.b64encode(PNG).decode() in text or repr(PNG) in text or PNG.decode("latin-1") in text


def test_an_image_from_a_tool_reaches_each_provider_in_its_own_format():
    from modulus.core.resources.agent import Agent
    from modulus.core.resources.llm.anthropic_llm import AnthropicLLM
    from modulus.core.resources.llm.gemini_llm import GeminiLLM
    from modulus.core.resources.llm.messages import Image, Message, ToolCall, ToolOutput, ToolResult
    from modulus.core.resources.llm.ollama_llm import OllamaLLM
    from modulus.core.resources.llm.openai_llm import OpenAILLM
    from modulus.core.resources.tool import Function

    image = Image("image/png", b"png-bytes")
    # The agent passes a tool's images on with its result
    agent = Agent("a", ScriptedLLM(tool_call("look"), "I see it"),
                  tools={"look": Function("look", lambda: ToolOutput("a screenshot", [image]))})
    assert agent.message("look") == "I see it"
    sent = agent.llm.messages[-1][-1].tool_results[0]
    assert sent.content == "a screenshot" and sent.images == [image]

    messages = [Message(role="user", content="look"),
                Message(role="assistant", tool_calls=[ToolCall("c1", "look", {})]),
                Message(role="tool", tool_results=[ToolResult("c1", "look", "a screenshot", images=[image])])]
    claude = AnthropicLLM._to_messages(messages)[-1]["content"][0]["content"]
    assert claude[1] == {"type": "image", "source": {"type": "base64", "media_type": "image/png",
                                                     "data": image.base64()}}
    openai = [i for i in OpenAILLM._to_input(messages) if i.get("type") == "function_call_output"][0]["output"]
    assert openai[1] == {"type": "input_image", "image_url": f"data:image/png;base64,{image.base64()}"}
    assert OllamaLLM._to_messages(messages, None)[-1]["images"] == [image.base64()]
    gemini = GeminiLLM._to_contents(messages)[-1].parts[0].function_response
    assert gemini.parts[0].inline_data.data == b"png-bytes" and gemini.parts[0].inline_data.mime_type == "image/png"
