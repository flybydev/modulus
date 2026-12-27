# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

from typing import TYPE_CHECKING

from modulus.core.lazy import lazy_names

from .conversation import ConversationStore, LocalConversationMemory
from .memory import ConversationMemory, Memory, MemoryItem, Turn, VectorMemory
from .notes import NOTE_TYPES, Note, NotesMemory, resolve_repo_key

if TYPE_CHECKING:
    from .local import LocalMemory

# The vector store is the one part that needs numpy
__getattr__ = lazy_names(__name__, {"LocalMemory": "local"})

__all__ = [
    "ConversationMemory",
    "ConversationStore",
    "LocalConversationMemory",
    "LocalMemory",
    "Memory",
    "MemoryItem",
    "NOTE_TYPES",
    "Note",
    "NotesMemory",
    "Turn",
    "VectorMemory",
    "resolve_repo_key",
]
