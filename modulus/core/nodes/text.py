# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
Text helpers shared by node types and edge conditions: reading JSON out of model output, picking
a field by path, and filling in templates.

Templates use {name} placeholders, nothing more (no expressions, no code):

    {input}             what arrived at the step
    {request}           the flow's input
    {from.<step>}       the latest output of a step in this run ("" if it hasn't run)
    {vars.<NAME>}       a value from [vars] in modulus.toml
    {env.<NAME>}        an environment variable
    {session_id}        the conversation, if there is one

`input`, `request` and `from.<step>` take a JSON path after them: {input.items.0.title}.
A filter after "|" encodes the value: {input|url} for URLs, {input|json} inside JSON text.
{{ and }} are literal braces.
"""
import json
import re
import urllib.parse
from collections.abc import Callable
from typing import Any

PLACEHOLDER = re.compile(r"\{\{|\}\}|\{([A-Za-z_][\w.\-]*)(?:\|([a-z0-9]+))?\}")
ROOTS = ("input", "request", "from", "vars", "env", "session_id", "reply_to")
FILTERS = ("url", "json")
_MISSING = object()


class TemplateError(ValueError):
    pass


def loads_loose(text: str) -> Any:
    """
    JSON in `text`: all of it, a ```json fenced block, or the first {...} or [...] in it (models
    like to wrap JSON in prose). Raises ValueError if there's none.
    """
    text = text.strip()
    try:
        return json.loads(text)
    except ValueError:
        pass
    fence = re.search(r"```(?:json)?\s*\n(.*?)```", text, re.DOTALL)
    if fence:
        try:
            return json.loads(fence.group(1))
        except ValueError:
            pass
    decoder = json.JSONDecoder()
    for match in re.finditer(r"[\[{]", text):
        try:
            return decoder.raw_decode(text, match.start())[0]
        except ValueError:
            continue
    raise ValueError("no JSON found")


def json_path(data: Any, path: str, default: Any = _MISSING) -> Any:
    """data["a"]["b"][0] for "a.b.0". Raises KeyError if it isn't there and no default is given."""
    current = data
    for part in [p for p in path.split(".") if p]:
        if isinstance(current, dict) and part in current:
            current = current[part]
        elif isinstance(current, list) and re.fullmatch(r"-?\d+", part) and -len(current) <= int(part) < len(current):
            current = current[int(part)]
        else:
            if default is not _MISSING:
                return default
            raise KeyError(path)
    return current


def as_text(value: Any) -> str:
    """How a value reads in text: strings as they are, None as nothing, everything else as JSON."""
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    return json.dumps(value, ensure_ascii=False, default=str)


def check_template(template: str) -> str | None:
    """A problem with a template's placeholders, or None."""
    for match in PLACEHOLDER.finditer(template):
        name, flt = match.group(1), match.group(2)
        if name is None:
            continue
        root = name.split(".", 1)[0]
        if root not in ROOTS:
            return f"unknown placeholder {{{name}}} (use {', '.join('{' + r + '}' for r in ROOTS)})"
        if root in ("from", "vars", "env") and "." not in name:
            return f"{{{name}}} needs a name after it, like {{{root}.something}}"
        if flt and flt not in FILTERS:
            return f"unknown filter |{flt} in {{{name}|{flt}}} (use |url or |json)"
    unbalanced = re.sub(r"\{\{|\}\}", "", PLACEHOLDER.sub("", template))
    if "{" in unbalanced or "}" in unbalanced:
        return "has a { or } that isn't part of a placeholder (write {{ or }} for a literal brace)"
    return None


def render(template: str, lookup: Callable[[str], Any]) -> str:
    """Fill in a template. `lookup(name)` returns a placeholder's value (see TemplateContext)."""
    problem = check_template(template)
    if problem:
        raise TemplateError(problem)

    def replace(match: "re.Match[str]") -> str:
        token = match.group(0)
        if token in ("{{", "}}"):
            return token[0]
        text = as_text(lookup(match.group(1)))
        if match.group(2) == "url":
            return urllib.parse.quote(text, safe="")
        if match.group(2) == "json":
            return json.dumps(text, ensure_ascii=False)[1:-1]
        return text

    return PLACEHOLDER.sub(replace, template)


def lookup_in(values: dict[str, Any], env: dict[str, str], vars: dict[str, Any]) -> Callable[[str], Any]:
    """
    A lookup for render(). `values` has "input", "request", "session_id" and "from" (step -> text).
    Text read with a JSON path is parsed as JSON first.
    """
    def lookup(name: str) -> Any:
        root, _, rest = name.partition(".")
        if root == "vars":
            return vars.get(rest, "")
        if root == "env":
            return env.get(rest, "")
        if root == "reply_to":
            data = values.get("reply_to")
            if data is None:
                return ""
            if not rest:
                return data
            if not isinstance(data, (dict, list)):
                return ""
            try:
                return json_path(data, rest)
            except (ValueError, KeyError, TemplateError):
                return ""
        if root == "from":
            step, _, rest = rest.partition(".")
            text = values.get("from", {}).get(step, "")
        else:
            text = values.get(root, "")
        if not rest:
            return text
        try:
            return json_path(loads_loose(text), rest)
        except (ValueError, KeyError):
            raise TemplateError(f"{{{name}}}: no '{rest}' in the JSON of {root if root != 'from' else step}") from None

    return lookup
