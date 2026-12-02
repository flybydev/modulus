from dataclasses import dataclass, field
from typing import Dict, List, Any, Optional


@dataclass
class AgentConfig:
    name: str
    prompt: str
    llm: str
    tools: List[str]
    memory: List[str] = field(default_factory=list)
    params: Dict[str, Any] = field(default_factory=dict)
