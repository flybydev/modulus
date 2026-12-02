# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Runs a Python function from the project, like a function tool but without a model choosing to call it."""
import inspect
import os

from modulus.core.build import load_function


def run(input, config, ctx):
    fn = load_function(config["function"])
    takes = len(inspect.signature(fn).parameters)
    return fn(input, ctx) if takes >= 2 else fn(input)


def check(config):
    function = config.get("function")
    if isinstance(function, str):
        if "." not in function:
            yield "'function' should look like \"functions/file.fn\""
        elif not os.path.isfile(function.rsplit(".", 1)[0] + ".py"):
            yield f"'function' points to {function.rsplit('.', 1)[0]}.py, which doesn't exist"
