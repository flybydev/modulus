# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""A deployment for a test, written as TOML: a [deployment] table, and a block for each node ([terminal.t], [flow.f])."""

import tomllib

from modulus.core.models import DeploymentConfig, NodeConfig


def parse_deployment(name: str, text: str) -> DeploymentConfig:
    doc = tomllib.loads(text)
    settings = doc.pop("deployment", {})
    nodes = {}
    for kind, blocks in doc.items():
        for node, block in blocks.items():
            given = block.pop("input", [])
            nodes[node] = NodeConfig(node, kind, inputs=[given] if isinstance(given, str) else given, params=block)
    return DeploymentConfig(name=name, port=settings.pop("port", None), host=settings.pop("host", "0.0.0.0"), nodes=nodes,
                            params=settings)
