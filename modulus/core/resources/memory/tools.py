# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
Tools that give the model direct access to a vector memory:

    [tool.search_notes]
    type = "vector_lookup"     # search(query, k)
    memory = "field_notes"

    [tool.save_note]
    type = "memory_write"      # save(text)
    memory = "field_notes"
"""
from typing import Any

from modulus.core.resources.memory.memory import VectorMemory
from modulus.core.resources.memory.notes import NOTE_TYPES, NotesMemory
from modulus.core.resources.tool import Tool, ToolSpec

RESULT_CHARS = 1500


class VectorLookupTool(Tool):
    def __init__(self, name: str, memory: VectorMemory, description: str | None = None):
        super().__init__(name)
        self.memory = memory
        self._spec = ToolSpec(
            name=name,
            description=description or (
                f"Search the `{memory.name}` memory for notes related to a query, by meaning rather than "
                "exact words. Returns the closest matches with a score from 0 to 1 (higher is closer)."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "What to look for, in plain words"},
                    "k": {"type": "integer", "description": "How many results to return", "default": memory.top_k},
                },
                "required": ["query"],
                "additionalProperties": False,
            },
        )

    def spec(self) -> ToolSpec:
        return self._spec

    def run(self, arguments: dict[str, Any]) -> Any:
        k = max(1, min(20, arguments.get("k") or self.memory.top_k))
        hits = self.memory.search(arguments["query"], k=k)
        if not hits:
            return {"results": [], "note": "Nothing relevant found."}
        return {"results": [{"text": h.text[:RESULT_CHARS], "score": round(h.score, 2) if h.score is not None else None} for h in hits]}


class MemoryWriteTool(Tool):
    def __init__(self, name: str, memory: VectorMemory, description: str | None = None):
        super().__init__(name)
        self.memory = memory
        self._spec = ToolSpec(
            name=name,
            description=description or (
                f"Save a note to the `{memory.name}` memory so it can be recalled in later conversations. "
                "Write short, self-contained facts (who, what, where), not the whole conversation."
            ),
            parameters={
                "type": "object",
                "properties": {"text": {"type": "string", "description": "The note to save"}},
                "required": ["text"],
                "additionalProperties": False,
            },
        )

    def spec(self) -> ToolSpec:
        return self._spec

    def run(self, arguments: dict[str, Any]) -> Any:
        text = arguments["text"].strip()
        if not text:
            raise ValueError("text is empty; nothing to save")
        return {"saved": self.memory.add(text, {"kind": "note"})}


class NoteSaveTool(Tool):
    def __init__(self, name: str, memory: NotesMemory, description: str | None = None):
        super().__init__(name)
        self.memory = memory
        self._spec = ToolSpec(
            name=name,
            description=description or (
                f"Save or update a persistent note in `{memory.name}` by name (updating an existing name "
                "replaces it rather than duplicating). Secrets are scrubbed automatically."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "name": {"type": "string", "description": "Short unique identifier for the note"},
                    "description": {"type": "string", "description": "One-line summary shown in the memory index"},
                    "type": {
                        "type": "string",
                        "enum": list(NOTE_TYPES),
                        "description": "Category: user, feedback, project, or reference",
                    },
                    "content": {"type": "string", "description": "Full Markdown body of the note"},
                },
                "required": ["name", "description", "type", "content"],
                "additionalProperties": False,
            },
        )

    def spec(self) -> ToolSpec:
        return self._spec

    def run(self, arguments: dict[str, Any]) -> Any:
        note = self.memory.save(
            arguments["name"],
            arguments["description"],
            arguments["type"],
            arguments["content"],
        )
        return {"saved": note.name, "filename": note.filename, "type": note.type}


class NoteReadTool(Tool):
    def __init__(self, name: str, memory: NotesMemory, description: str | None = None):
        super().__init__(name)
        self.memory = memory
        self._spec = ToolSpec(
            name=name,
            description=description or f"Read the full contents of a saved note from `{memory.name}` by name.",
            parameters={
                "type": "object",
                "properties": {
                    "name": {"type": "string", "description": "Name of the note to read"},
                },
                "required": ["name"],
                "additionalProperties": False,
            },
        )

    def spec(self) -> ToolSpec:
        return self._spec

    def run(self, arguments: dict[str, Any]) -> Any:
        note = self.memory.read(arguments["name"])
        if note is None:
            return {"found": False, "error": f"No note named {arguments['name']!r}"}
        return {
            "found": True,
            "name": note.name,
            "description": note.description,
            "type": note.type,
            "content": note.content,
        }


class NoteDeleteTool(Tool):
    def __init__(self, name: str, memory: NotesMemory, description: str | None = None):
        super().__init__(name)
        self.memory = memory
        self._spec = ToolSpec(
            name=name,
            description=description or f"Delete a saved note from `{memory.name}` by name.",
            parameters={
                "type": "object",
                "properties": {
                    "name": {"type": "string", "description": "Name of the note to delete"},
                },
                "required": ["name"],
                "additionalProperties": False,
            },
        )

    def spec(self) -> ToolSpec:
        return self._spec

    def run(self, arguments: dict[str, Any]) -> Any:
        deleted = self.memory.delete(arguments["name"])
        return {"deleted": deleted, "name": arguments["name"]}


def notes_tools(memory: NotesMemory) -> dict[str, Tool]:
    """Return the read/save/delete tools for a NotesMemory."""
    tools: dict[str, Tool] = {"read_note": NoteReadTool("read_note", memory)}
    if not memory.read_only:
        tools["save_note"] = NoteSaveTool("save_note", memory)
        tools["delete_note"] = NoteDeleteTool("delete_note", memory)
    return tools
