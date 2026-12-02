from typing import Dict, List, Optional
from modulus.core.resources.memory import Memory
from modulus.core.resources.task import Task
from abc import ABC, abstractmethod


class DeploymentRuntime(ABC):
    @abstractmethod
    def start(self, tasks: List[Task], port: int, memories: Optional[Dict[str, Memory]] = None):
        pass


class Deployment:
    def __init__(self, name: str, expose: List[Task], port: int, runtime: DeploymentRuntime,
                 memories: Optional[Dict[str, Memory]] = None):
        self.name = name
        self.expose = expose
        self.port = port
        self.runtime = runtime
        # Every memory in the config, so they can be inspected through the deployment
        self.memories = memories or {}

    def start(self):
        print(f"[modulus] Starting deployment: {self.name} on port {self.port}")
        self.runtime.start(self.expose, self.port, self.memories)
