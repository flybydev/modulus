# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
Tools an agent can call.

Every tool is described to the model by a provider-neutral `ToolSpec`:

    {
      "name": "is_even",                       # ^[a-zA-Z0-9_-]{1,64}$
      "description": "Returns true if x is even",
      "parameters": {                          # JSON Schema (object)
        "type": "object",
        "properties": {"x": {"type": "integer", "description": "Number to check"}},
        "required": ["x"],
        "additionalProperties": false
      }
    }

This is the shape OpenAI, Anthropic, and Ollama all use (each LLM adapter wraps it in
its provider's envelope). For Python functions the schema is generated from the
signature, type hints, `Annotated[...]` metadata, and Google-style docstrings.
"""
import contextvars
import enum
import inspect
import json
import re
import types
import typing
from abc import ABC, abstractmethod
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any, Union

TOOL_NAME_PATTERN = re.compile(r"^[a-zA-Z0-9_-]{1,64}$")

_PRIMITIVES = {
    str: "string",
    int: "integer",
    float: "number",
    bool: "boolean",
    type(None): "null",
}

_UNION_TYPES = (Union, getattr(types, "UnionType", Union))


class ToolArgumentError(ValueError):
    """Raised when a model calls a tool with arguments that don't match its schema."""


@dataclass
class ToolSpec:
    name: str
    description: str
    parameters: dict[str, Any] = field(
        default_factory=lambda: {"type": "object", "properties": {}, "required": [], "additionalProperties": False}
    )

    def to_dict(self) -> dict[str, Any]:
        return {"name": self.name, "description": self.description, "parameters": self.parameters}


# ---------------------------------------------------------------------------
# The purpose of a call, for the person watching
# ---------------------------------------------------------------------------

PURPOSE = "purpose"
# Longer ones are cut: it's one line on a screen
PURPOSE_CHARS = 120
PURPOSE_DESCRIPTION = (
    "Always: what this call is for, in the person's language, under 60 characters (\"See what the commit changed\")")


def _own_purpose(spec: ToolSpec) -> bool:
    """Whether the tool has a parameter of its own called `purpose`, which is then left to it."""
    return PURPOSE in (spec.parameters.get("properties") or {}) or PURPOSE in (spec.parameters.get("required") or [])


def with_purpose(spec: ToolSpec) -> ToolSpec:
    """
    A tool as a model sees it: with an optional `purpose` argument, which the agent shows to the person and
    takes out before the tool runs (see split_purpose). The tool's own spec stays as it is.
    """
    if _own_purpose(spec):
        return spec
    properties = {**(spec.parameters.get("properties") or {}),
                  PURPOSE: {"type": "string", "description": PURPOSE_DESCRIPTION}}
    # A tool that takes nothing may have no schema at all ({}), and providers refuse one that isn't an object's
    return ToolSpec(spec.name, spec.description, {"type": "object", **spec.parameters, "properties": properties})


def split_purpose(arguments: dict[str, Any] | None, spec: ToolSpec | None) -> tuple[dict[str, Any] | None, str | None]:
    """
    A call's arguments without the purpose with_purpose added, and that purpose as one line of printable text (None
    when the model gave none, or something other than text). `spec` is the tool's own, None for an unknown tool.
    """
    if not isinstance(arguments, dict) or PURPOSE not in arguments or (spec is not None and _own_purpose(spec)):
        return arguments, None
    given = arguments[PURPOSE]
    text = given if isinstance(given, str) else ""
    text = " ".join("".join(c for c in text if c.isprintable() or c.isspace()).split())
    # Shown among the terminal's own lines, so it ends as they do ("…"), and with no space before that
    if len(text) > PURPOSE_CHARS:
        text = text[:PURPOSE_CHARS - 1].rstrip() + "…"
    return {k: v for k, v in arguments.items() if k != PURPOSE}, text or None


_purpose: contextvars.ContextVar[str | None] = contextvars.ContextVar("modulus_call_purpose", default=None)


@contextmanager
def calling_for(purpose: str | None) -> Iterator[None]:
    """The tool call that runs inside was made for `purpose` (None: the model didn't say)."""
    token = _purpose.set(purpose)
    try:
        yield
    finally:
        _purpose.reset(token)


def call_purpose() -> str | None:
    """
    What the model says the running tool call is for, as split_purpose gives it: for a question to the person. It's the
    model's claim, so nothing may be decided by it.
    """
    return _purpose.get()


# ---------------------------------------------------------------------------
# @function decorator
# ---------------------------------------------------------------------------

def function(description: str | Callable | None = None, *, name: str | None = None,
             params: dict[str, str] | None = None, read_only: bool = False):
    """
    Mark a Python function as a tool. All of these work:

        @function
        @function("Returns true if x is even")
        @function(description="...", params={"x": "Number to check"})

    Parameter descriptions can also come from `Annotated[int, "Number to check"]`
    or from an `Args:` section in the docstring.

    `read_only=True` says the tool only looks (reads a file, searches): when a model asks for several
    such calls in one turn, they run at the same time.
    """
    def decorator(fn):
        fn._tool_description = description if isinstance(description, str) else None
        fn._tool_name = name
        fn._tool_param_descriptions = params or {}
        fn._tool_read_only = read_only
        return fn

    if callable(description):  # used as bare @function
        return decorator(description)
    return decorator


# ---------------------------------------------------------------------------
# JSON Schema generation from Python type hints
# ---------------------------------------------------------------------------

def type_to_schema(tp: Any) -> dict[str, Any]:
    """Convert a Python type hint into a JSON Schema fragment."""
    if tp is inspect.Parameter.empty or tp is Any:
        return {}

    origin = typing.get_origin(tp)
    args = typing.get_args(tp)

    if origin is typing.Annotated:
        schema = type_to_schema(args[0])
        for meta in args[1:]:
            if isinstance(meta, str):
                schema["description"] = meta
            elif isinstance(meta, dict):
                schema.update(meta)
        return schema

    if origin in _UNION_TYPES:
        non_null = [a for a in args if a is not type(None)]
        if len(non_null) == 1:
            schema = type_to_schema(non_null[0])
            if type(None) in args and "type" in schema and isinstance(schema["type"], str):
                schema["type"] = [schema["type"], "null"]
            return schema
        return {"anyOf": [type_to_schema(a) for a in args]}

    if origin is typing.Literal:
        schema: dict[str, Any] = {"enum": list(args)}
        arg_types = {type(a) for a in args}
        if len(arg_types) == 1 and next(iter(arg_types)) in _PRIMITIVES:
            schema["type"] = _PRIMITIVES[next(iter(arg_types))]
        return schema

    if origin in (list, list, tuple, set, frozenset) or tp in (list, tuple, set, frozenset):
        schema = {"type": "array"}
        if args:  # list[T], set[T], tuple[T, ...] -> items: T
            schema["items"] = type_to_schema(args[0])
        return schema

    if origin in (dict, dict) or tp is dict:
        schema = {"type": "object"}
        if len(args) == 2:
            schema["additionalProperties"] = type_to_schema(args[1])
        return schema

    if inspect.isclass(tp) and issubclass(tp, enum.Enum):
        values = [m.value for m in tp]
        schema = {"enum": values}
        value_types = {type(v) for v in values}
        if len(value_types) == 1 and next(iter(value_types)) in _PRIMITIVES:
            schema["type"] = _PRIMITIVES[next(iter(value_types))]
        return schema

    if tp in _PRIMITIVES:
        return {"type": _PRIMITIVES[tp]}

    # Unknown / custom class: leave unconstrained rather than guessing
    return {}


def _parse_docstring(doc: str | None):
    """Split a Google-style docstring into (summary, {param: description})."""
    if not doc:
        return "", {}

    doc = inspect.cleandoc(doc)
    sections = re.split(r"^\s*(Args|Arguments|Parameters|Returns|Raises|Yields|Examples?):\s*$", doc, flags=re.M)
    summary = sections[0].strip()

    param_docs: dict[str, str] = {}
    for i in range(1, len(sections) - 1, 2):
        if sections[i] not in ("Args", "Arguments", "Parameters"):
            continue
        current = None
        for line in sections[i + 1].splitlines():
            match = re.match(r"^\s*(\*{0,2}\w+)\s*(?:\([^)]*\))?\s*:\s*(.*)$", line)
            if match:
                current = match.group(1).lstrip("*")
                param_docs[current] = match.group(2).strip()
            elif current and line.strip():
                param_docs[current] += " " + line.strip()

    return summary, param_docs


def function_spec(fn: Callable, name: str | None = None, description: str | None = None) -> ToolSpec:
    """Build a ToolSpec from a Python function's signature, type hints, and docstring."""
    doc_summary, doc_params = _parse_docstring(fn.__doc__)
    decorator_params = getattr(fn, "_tool_param_descriptions", {}) or {}

    try:
        hints = typing.get_type_hints(fn, include_extras=True)
    except Exception:
        hints = getattr(fn, "__annotations__", {})

    properties: dict[str, Any] = {}
    required: list[str] = []

    for param in inspect.signature(fn).parameters.values():
        if param.kind in (inspect.Parameter.VAR_POSITIONAL, inspect.Parameter.VAR_KEYWORD):
            continue
        if param.name in ("self", "cls"):
            continue

        schema = type_to_schema(hints.get(param.name, param.annotation))

        param_description = decorator_params.get(param.name) or doc_params.get(param.name)
        if param_description and "description" not in schema:
            schema["description"] = param_description

        if param.default is inspect.Parameter.empty:
            required.append(param.name)
        else:
            default = param.default.value if isinstance(param.default, enum.Enum) else param.default
            try:
                json.dumps(default)
                schema["default"] = default
            except TypeError:
                pass

        properties[param.name] = schema

    return ToolSpec(
        name=name or getattr(fn, "_tool_name", None) or fn.__name__,
        description=description or getattr(fn, "_tool_description", None) or doc_summary or "",
        parameters={
            "type": "object",
            "properties": properties,
            "required": required,
            "additionalProperties": False,
        },
    )


# ---------------------------------------------------------------------------
# Argument validation
# ---------------------------------------------------------------------------

_JSON_TYPE_CHECKS = {
    "string": lambda v: isinstance(v, str),
    "integer": lambda v: isinstance(v, int) and not isinstance(v, bool),
    "number": lambda v: isinstance(v, (int, float)) and not isinstance(v, bool),
    "boolean": lambda v: isinstance(v, bool),
    "array": lambda v: isinstance(v, list),
    "object": lambda v: isinstance(v, dict),
    "null": lambda v: v is None,
}


def _validate(value: Any, schema: dict[str, Any], path: str) -> Any:
    """Validate (and lightly coerce) `value` against a schema fragment. Returns the value to use."""
    if "anyOf" in schema:
        for option in schema["anyOf"]:
            try:
                return _validate(value, option, path)
            except ToolArgumentError:
                continue
        raise ToolArgumentError(f"{path}: value {value!r} matches none of the allowed types")

    expected = schema.get("type")
    if expected is not None:
        allowed = expected if isinstance(expected, list) else [expected]
        if not any(_JSON_TYPE_CHECKS[t](value) for t in allowed if t in _JSON_TYPE_CHECKS):
            # Models sometimes send numbers as strings; coerce when unambiguous
            if isinstance(value, str) and ("integer" in allowed or "number" in allowed):
                try:
                    coerced = int(value) if "integer" in allowed else float(value)
                    return _validate(coerced, schema, path)
                except ValueError:
                    pass
            # ...and booleans as words ("True" for true: the local model in the eval did it in most calls)
            if isinstance(value, str) and "boolean" in allowed:
                word = value.strip().lower()
                if word in ("true", "yes", "1", "on"):
                    return True
                if word in ("false", "no", "0", "off"):
                    return False
            # ...and lists or objects as their JSON text (["a.py"] sent as the string '["a.py"]'), and a lone
            # value where a list is expected: both are unambiguous, and smaller models do them often
            if isinstance(value, str) and ("array" in allowed or "object" in allowed):
                text = value.strip()
                if text[:1] in "[{":
                    try:
                        parsed = json.loads(text)
                    except ValueError:
                        parsed = None
                    if parsed is not None and not isinstance(parsed, str):
                        return _validate(parsed, schema, path)
                if "array" in allowed and text and text[:1] not in "[{":
                    return _validate([value], schema, path)
            raise ToolArgumentError(f"{path}: expected {' or '.join(allowed)}, got {type(value).__name__} ({value!r})")

    if "enum" in schema and value not in schema["enum"]:
        raise ToolArgumentError(f"{path}: {value!r} is not one of {schema['enum']}")

    if isinstance(value, list) and "items" in schema:
        return [_validate(v, schema["items"], f"{path}[{i}]") for i, v in enumerate(value)]

    if isinstance(value, dict) and schema.get("type") == "object":
        return validate_arguments(value, schema, path)

    return value


def validate_value(value: Any, schema: dict[str, Any], path: str = "value") -> Any:
    """Check any JSON value against a schema (raises ToolArgumentError), lightly coerced the way arguments are."""
    return _validate(value, schema, path)


def validate_arguments(arguments: Any, schema: dict[str, Any], path: str = "arguments") -> dict[str, Any]:
    if not isinstance(arguments, dict):
        raise ToolArgumentError(f"{path}: expected an object, got {type(arguments).__name__}")

    properties = schema.get("properties", {})
    missing = [k for k in schema.get("required", []) if k not in arguments]
    if missing:
        raise ToolArgumentError(f"{path}: missing required argument(s): {', '.join(missing)}")

    extra_allowed = schema.get("additionalProperties", True)
    result = {}
    for key, value in arguments.items():
        if key in properties:
            result[key] = _validate(value, properties[key], f"{path}.{key}")
        elif extra_allowed is False:
            raise ToolArgumentError(f"{path}: unexpected argument '{key}' (allowed: {', '.join(properties) or 'none'})")
        elif isinstance(extra_allowed, dict):
            result[key] = _validate(value, extra_allowed, f"{path}.{key}")
        else:
            result[key] = value
    return result


def serialize_result(result: Any) -> str:
    """Turn a tool's return value into the string sent back to the model."""
    if isinstance(result, str):
        return result
    try:
        return json.dumps(result, default=str)
    except (TypeError, ValueError):
        return str(result)


# ---------------------------------------------------------------------------
# Tool classes
# ---------------------------------------------------------------------------

class Tool(ABC):
    def __init__(self, name: str):
        self.name = name

    @abstractmethod
    def spec(self) -> ToolSpec:
        """Describe this tool to the model."""

    @abstractmethod
    def run(self, arguments: dict[str, Any]) -> Any:
        """Execute the tool with already-validated arguments."""

    def call(self, arguments: dict[str, Any]) -> str:
        """Validate model-supplied arguments, run the tool, and serialize the result."""
        validated = validate_arguments(arguments, self.spec().parameters)
        return serialize_result(self.run(validated))


def _enum_class(tp: Any) -> type | None:
    """Return the Enum class inside a hint like `Unit`, `Optional[Unit]`, or `Annotated[Unit, ...]`."""
    origin = typing.get_origin(tp)
    if origin is typing.Annotated:
        return _enum_class(typing.get_args(tp)[0])
    if origin in _UNION_TYPES:
        candidates = [_enum_class(a) for a in typing.get_args(tp) if a is not type(None)]
        return candidates[0] if len(candidates) == 1 else None
    return tp if inspect.isclass(tp) and issubclass(tp, enum.Enum) else None


class Function(Tool):
    def __init__(self, name: str, fn: Callable, description: str | None = None):
        super().__init__(name)
        self.fn = fn
        self._spec = function_spec(fn, name=name, description=description)

        try:
            hints = typing.get_type_hints(fn, include_extras=True)
        except Exception:
            hints = {}
        self._enum_params = {k: cls for k, v in hints.items() if (cls := _enum_class(v)) is not None}

    def spec(self) -> ToolSpec:
        return self._spec

    @property
    def read_only(self) -> bool:
        return bool(getattr(self.fn, "_tool_read_only", False))

    def run(self, arguments: dict[str, Any]) -> Any:
        # The model sends enum *values*; hand the function real Enum members
        kwargs = {
            k: self._enum_params[k](v) if k in self._enum_params and v is not None else v
            for k, v in arguments.items()
        }
        return self.fn(**kwargs)
