from dataclasses import dataclass, field
from typing import Dict, List, Any


@dataclass
class AgentConfig:
    name: str
    llm: str
    prompt: str = ""
    tools: List[str] = field(default_factory=list)
    memory: List[str] = field(default_factory=list)
    description: str = ""
    params: Dict[str, Any] = field(default_factory=dict)
