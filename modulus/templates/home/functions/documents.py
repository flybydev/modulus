# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
Tools for reading documents, for any agent: PDFs, Word files (.docx) and text files, anywhere on
this computer. Give an agent `functions/documents.read_document` (and `find_documents`) as tools.
"""
from pathlib import Path
from typing import Annotated

from modulus.core.documents import read_document as document_text
from modulus.core.resources.tool import function

# How much of a document one call returns (about 10,000 tokens); longer ones come in parts
PART = 40000
KINDS = {".pdf", ".docx", ".txt", ".md", ".csv", ".json", ".html", ".rtf"}


@function("Read a document's text: a PDF, a Word file (.docx) or a text file. A PDF's pages are marked "
          "[Page N]. A long document comes in parts: the reply says where to start the next one")
def read_document(path: Annotated[str, "The file, e.g. ~/Documents/report.pdf"],
                  start: Annotated[int, "Where to start reading, in characters: 0 for the beginning"] = 0) -> str:
    text = document_text(path)
    start = max(0, start)
    part = text[start:start + PART]
    end = start + len(part)
    name = Path(path).expanduser().name
    if start == 0 and end >= len(text):
        return f"{name} ({len(text)} characters):\n\n{part}"
    note = (f"call read_document again with start={end} for the rest" if end < len(text) else "this is the end")
    return f"{name}: characters {start} to {end} of {len(text)} ({note}):\n\n{part}"


@function("Find documents in a folder (and the folders inside it) whose name contains some text")
def find_documents(folder: Annotated[str, "Where to look, e.g. ~/Documents or ~/Downloads"] = "~",
                   name: Annotated[str, "Part of the file's name, e.g. report (any case); empty for all"] = "") -> str:
    root = Path(folder).expanduser()
    if not root.is_dir():
        raise ValueError(f"There's no folder {folder}")
    found = []
    for path in root.rglob("*"):
        if len(found) >= 50:
            break
        if any(part.startswith(".") for part in path.relative_to(root).parts):
            continue
        if path.suffix.lower() in KINDS and name.lower() in path.name.lower() and path.is_file():
            found.append(str(path).replace(str(Path.home()), "~", 1))
    if not found:
        return f"No documents in {folder}" + (f" with '{name}' in their name" if name else "")
    return "\n".join(found) + ("\n(there may be more: narrow it down with name)" if len(found) >= 50 else "")
