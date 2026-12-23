# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
Structured answers: `output_schema` on an agent, or on a flow node that runs one, is a JSON Schema its final
answer must match.

It works the same on every backend, because it relies on nothing a provider has to support: the system prompt
asks for a JSON answer matching the schema, the final answer is parsed (a ```json fence and text around the
value are tolerated) and checked with the same validator as tool arguments, and an answer that doesn't match is
sent back with what's wrong, up to RETRIES times. The answer then becomes the JSON text alone, so the next
step's templates can pick fields from it ({from.review.verdict}). An answer that still doesn't match fails the
step, so a flow's retries and on_error decide what happens next.

A schema is a TOML table in place, or `@file:schemas/review.json` (relative to the project).
"""

import json
import re
from pathlib import Path
from typing import Any

from modulus.core.resources.tool import ToolArgumentError, validate_value

RETRIES = 2
FENCE = re.compile(r"```(?:json)?\s*\n(.*?)\n\s*```", re.DOTALL)


class StructuredOutputError(ValueError):
    """A final answer that still didn't match the output schema after RETRIES corrections."""


def load_schema(value: Any, root: Path | None = None) -> dict[str, Any] | None:
    """
    A schema from its setting: a table as it is, or the JSON in the file after @file: (relative to `root`, the
    project, else the current folder, which the CLI makes the project). Raises ValueError.
    """
    if value is None or value == "":
        return None
    if isinstance(value, str) and value.startswith("@file:"):
        path = Path(value[len("@file:"):].strip()).expanduser()
        if root is not None and not path.is_absolute():
            path = root / path
        try:
            value = json.loads(path.read_text(encoding="utf-8"))
        except OSError as e:
            raise ValueError(f"output_schema: can't read {path}: {e.strerror or e}") from e
        except ValueError as e:
            raise ValueError(f"output_schema: {path} isn't valid JSON: {e}") from e
    if not isinstance(value, dict) or not ({"type", "properties", "anyOf", "enum"} & set(value)):
        raise ValueError("output_schema should be a JSON Schema (a table with a type, like type = \"object\"), "
                         "or @file:path.json")
    return value


def instructions(schema: dict[str, Any]) -> str:
    """What the system prompt says about the final answer."""
    return ("When you give your final answer, reply with only a JSON value that matches this JSON Schema, with "
            "no other text before or after it:\n" + json.dumps(schema, indent=2, ensure_ascii=False))


def _candidates(text: str) -> list[str]:
    """Where the JSON may be in an answer: all of it, a fenced block, or from the first { or [ to the last } or ]."""
    found = [text.strip()]
    found += [m.group(1).strip() for m in FENCE.finditer(text)]
    for opening, closing in (("{", "}"), ("[", "]")):
        start, end = text.find(opening), text.rfind(closing)
        if 0 <= start < end:
            found.append(text[start:end + 1])
    return found


def parse_answer(text: str, schema: dict[str, Any]) -> tuple[Any, str | None]:
    """The answer's JSON value checked against the schema: (value, None), or (None, what's wrong with it)."""
    problem = None
    for candidate in _candidates(text or ""):
        try:
            value = json.loads(candidate)
        except ValueError:
            continue
        try:
            return validate_value(value, schema, "answer"), None
        except ToolArgumentError as e:
            # The first value that parses is the fullest one: a list inside it parses too, but says less
            problem = problem or str(e)
    return None, problem or "the answer isn't JSON"


def correction(problem: str) -> str:
    """The message that sends an answer back."""
    return (f"Your answer doesn't match the required output schema ({problem}). Reply again with only the JSON "
            f"value, matching the schema in your instructions.")


def as_text(value: Any) -> str:
    """The answer as the step's output: its JSON text."""
    return json.dumps(value, ensure_ascii=False)
