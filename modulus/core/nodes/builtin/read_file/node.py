# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

from modulus.core.nodes import NodeError


def run(input, config, ctx):
    path = ctx.path(config["path"])
    if not path.is_file():
        if config.get("missing") == "empty":
            return ""
        raise NodeError(f"{config['path']} doesn't exist", retry=False)
    return path.read_text(encoding="utf-8")
