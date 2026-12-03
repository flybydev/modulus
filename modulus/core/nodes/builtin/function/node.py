# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Runs a Python function from the project, like a function tool but without a model choosing to call it."""
import inspect

from modulus.core.build import load_function


def run(input, config, ctx):
    fn = load_function(config["function"])
    takes = len(inspect.signature(fn).parameters)
    return fn(input, ctx) if takes >= 2 else fn(input)


def check(config):
    # Imported here: the CLI package imports the node types
    from modulus.cli.commands.verify import function_problem

    function = config.get("function")
    if isinstance(function, str):
        problem = function_problem(function)
        if problem:
            yield f"'function' {problem}"
