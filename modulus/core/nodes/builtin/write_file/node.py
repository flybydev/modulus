# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.



def run(input, config, ctx):
    path = ctx.path(config["path"])
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a" if config.get("append") else "w", encoding="utf-8") as f:
        f.write(input + ("\n" if config.get("append") else ""))
    ctx.log(f"wrote {config['path']}")
    return input
