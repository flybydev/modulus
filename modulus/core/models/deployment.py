# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

# Node sections of a deployment file, and which of them take an input / produce an output
NODE_TYPES = ("text", "api", "web", "terminal", "flow", "console", "file")
# Earlier names of node types, still read: [chat.x] is a web node
NODE_ALIASES = {"chat": "web"}
INPUT_NODES = {"api", "web", "terminal", "flow", "console", "file"}
OUTPUT_NODES = {"text", "api", "web", "terminal", "flow", "file"}
# A file node with an input writes what arrives to its file; one without reads its file when the
# deployment starts, and sends the text on like a text node (a PDF's or Word file's text, too)
SOURCE_FILE_NODE = "file"
# Nodes that serve HTTP: a request is their output, and what reaches their input is the response.
# A web node is a chat page; a terminal node is a chat in the terminal
SERVER_NODES = {"api", "web"}
# Nodes a request comes in through, whose input is where its reply comes back: the HTTP ones, and
# the terminal chat `modulus run` shows when the deployment has a terminal node
REPLY_NODES = SERVER_NODES | {"terminal"}


@dataclass
class NodeConfig:
    name: str
    type: str
    inputs: List[str] = field(default_factory=list)   # each value that arrives at any of them is handled on its own
    params: Dict[str, Any] = field(default_factory=dict)

    def __post_init__(self):
        self.type = NODE_ALIASES.get(self.type, self.type)

    @property
    def path(self) -> str:
        """URL path of an api or web node."""
        path = str(self.params.get("path") or f"/{self.name}")
        return path if path.startswith("/") else "/" + path

    @property
    def flow(self) -> str:
        """Flow a flow node runs (defaults to the node's name)."""
        return str(self.params.get("flow") or self.name)


@dataclass
class DeploymentConfig:
    name: str
    port: Optional[int] = None
    host: str = "0.0.0.0"
    nodes: Dict[str, NodeConfig] = field(default_factory=dict)
    params: Dict[str, Any] = field(default_factory=dict)
