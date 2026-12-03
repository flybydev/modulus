# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

from pathlib import Path

from modulus.core.documents import DocumentError, read_document
from modulus.core.nodes import NodeError


def run(input, config, ctx):
    written = str(ctx.written.get("path", config["path"]))
    if "{" in written.replace("{{", ""):
        # Built from the request: it stays inside the project, so a message can't read any file
        path = ctx.path(config["path"])
    else:
        # Written in the flow (or [vars]) as it is: any file, like ~/Documents/report.pdf
        path = Path(config["path"]).expanduser()
        path = path if path.is_absolute() else ctx.root / path
    if not path.is_file():
        if config.get("missing") == "empty":
            return ""
        raise NodeError(f"{config['path']} doesn't exist", retry=False)
    try:
        return read_document(path)
    except DocumentError as e:
        raise NodeError(str(e), retry=False) from None
