from dataclasses import dataclass, field
from typing import Optional, Dict, Any


@dataclass
class MemoryConfig:
    name: str
    type: str
    persist: Optional[bool]          # None: the type's default (vector memories persist)
    namespace: Optional[str] = None
    embedding: Optional[str] = None
    params: Dict[str, Any] = field(default_factory=dict)