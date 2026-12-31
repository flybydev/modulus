# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Tools as a model is offered them, with the `purpose` every call has to state."""
from modulus.core.resources.tool import Function, Tool, ToolSpec, validate_arguments

PATH = {"path": {"type": "string", "description": "The file"}}
# A tool's own parameters, and the arguments of a call to it
SCHEMAS = {
    "normal": ({"type": "object", "properties": PATH, "required": ["path"]}, {"path": "a.py"}),
    "closed": ({"type": "object", "properties": PATH, "required": ["path"], "additionalProperties": False},
               {"path": "a.py"}),
    "empty": ({}, {}),
}


class RawTool(Tool):
    """A tool with exactly the parameters it's given, which checks its arguments against them."""

    def __init__(self, parameters):
        super().__init__("look")
        self.parameters = parameters
        self.ran = []

    def spec(self):
        return ToolSpec(self.name, "Look", self.parameters)

    def run(self, arguments):
        self.ran.append(validate_arguments(arguments, self.parameters))
        return "looked"


def check_offered(sent, own):
    """What a backend was sent for a tool: a valid object schema with the tool's own parameters and `purpose`."""
    assert sent["type"] == "object"
    assert set(sent["properties"]) == {*own.get("properties", {}), "purpose"}
    assert sent["properties"]["purpose"]["type"] == "string"
    assert sent.get("required", []) == own.get("required", [])
    assert sent.get("additionalProperties") == own.get("additionalProperties")
    # Nothing at the top that Gemini's subset of JSON Schema doesn't have
    assert set(sent) <= {"type", "properties", "required", "additionalProperties"}


def looker(ran, read_only=False, name="look"):
    def look(path: str, depth: int = 1) -> str:
        """Look at a file."""
        ran.append({"path": path, "depth": depth})
        return f"looked at {path}"
    look._tool_read_only = read_only  # type: ignore[attr-defined]
    return Function(name, look)
