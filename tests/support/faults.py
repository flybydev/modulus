# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Fault-injection and bounded-execution helpers for concurrency and property tests."""

import subprocess
import sys
import threading
import time
import traceback
from collections.abc import Callable
from typing import Any, TypeVar

from modulus.core.resources.llm.messages import LLMResponse, ToolCall
from modulus.core.resources.tool import Function, Tool
from tests.support.python_process import start_python

T = TypeVar("T")


class _Faulty:
    """Can hang on an Event, raise, sleep, or return malformed output."""

    def __init__(self, *, hang: threading.Event | None = None, error: BaseException | None = None, delay: float = 0.0,
                 malformed: bool = False):
        self.hang = hang
        self.error = error
        self.delay = delay
        self.malformed = malformed
        self.started = threading.Event()
        self.calls = 0

    def _fail(self) -> None:
        self.calls += 1
        self.started.set()
        if self.hang is not None:
            self.hang.wait()
        if self.delay > 0:
            time.sleep(self.delay)
        if self.error is not None:
            raise self.error


class FaultyLLM(_Faulty):
    def __init__(self, response: LLMResponse | str = "ok", **faults: Any):
        super().__init__(**faults)
        self.response = response

    def get_model(self) -> str:
        return "faulty"

    def chat(
        self,
        messages: Any,
        system: str | None = None,
        tools: Any = None,
        on_delta: Any = None,
        timeout: float | None = None,
    ) -> Any:
        self._fail()
        if self.malformed:
            return LLMResponse(
                text="",
                tool_calls=[ToolCall(id="bad", name="__nonexistent__", arguments="not-a-dict")],  # type: ignore[arg-type]
                stop_reason="malformed",
            )
        if isinstance(self.response, LLMResponse):
            return self.response
        return LLMResponse(text=self.response)


class FaultyTool(_Faulty):
    def __init__(self, name: str = "faulty_tool", result: Any = "ok", *, read_only: bool = False, **faults: Any):
        super().__init__(**faults)
        self.name = name
        self.result = result
        self.read_only = read_only

    def __call__(self, text: str = "") -> Any:
        self._fail()
        if self.malformed:
            return object()
        return self.result

    def as_tool(self) -> Tool:
        def _run(text: str = "") -> Any:
            return self(text)

        if self.read_only:
            _run._tool_read_only = True  # type: ignore[attr-defined]
        return Function(name=self.name, fn=_run, description="Fault-injecting test tool.")


def cancel_after(event: threading.Event, seconds: float) -> threading.Timer:
    """Set `event` after `seconds` on a daemon timer thread."""
    timer = threading.Timer(seconds, event.set)
    timer.daemon = True
    timer.start()
    return timer


def _format_all_thread_stacks() -> str:
    frames = sys._current_frames()
    names = {t.ident: t.name for t in threading.enumerate()}
    parts: list[str] = []
    for tid, frame in frames.items():
        header = f"--- Thread {names.get(tid, 'unknown')} (id={tid}) ---"
        parts.append(header + "\n" + "".join(traceback.format_stack(frame)))
    return "\n".join(parts)


def assert_returns_within(fn: Callable[[], T], seconds: float) -> T:
    """Run `fn()` in a daemon thread and fail with all thread stacks if it does not return in time."""
    box: dict[str, Any] = {}

    def target():
        try:
            box["value"] = fn()
        except BaseException as exc:
            box["error"] = exc

    worker = threading.Thread(target=target, name="assert_returns_within", daemon=True)
    worker.start()
    worker.join(timeout=seconds)
    if worker.is_alive():
        stacks = _format_all_thread_stacks()
        raise AssertionError(
            f"Callable did not return within {seconds:.3f}s; active thread stacks:\n{stacks}"
        )
    if "error" in box:
        raise box["error"]
    return box["value"]


def assert_quits_within(script: str, seconds: float, setup: float = 120.0) -> None:
    """
    Run `script` in its own Python and fail unless it exits cleanly within `seconds` of printing "quitting".

    The script prints that line (flushed) just before it starts to quit. Starting Python and importing Modulus takes
    many seconds on a busy machine, so what comes before the line has its own, generous limit: `setup`.
    """
    with start_python("-c", script, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as proc:
        assert proc.stdout is not None and proc.stderr is not None
        try:
            try:
                line = assert_returns_within(proc.stdout.readline, setup)
            except AssertionError:
                proc.kill()
                raise AssertionError(f"Not ready to quit within {setup:.3f}s: {proc.stderr.read()}") from None
            try:
                _, stderr = proc.communicate(timeout=seconds)
            except subprocess.TimeoutExpired:
                raise AssertionError(f"Still running {seconds:.3f}s after it began to quit") from None
            assert proc.returncode == 0, stderr
            assert line == "quitting\n", f"Exited without beginning to quit: {line!r} {stderr}"
        finally:
            proc.kill()
