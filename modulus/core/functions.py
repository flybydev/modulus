# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Loads the Python functions a project's files name by path (`function = "functions/foo.foofn"`)."""

import hashlib
import importlib.util
import os
import sys
from typing import Any

# Loaded function files: real path -> (modification time, module)
_function_modules: dict[str, tuple[int, Any]] = {}


def load_function(function_path: str):
    """
    Load a function given a path like 'functions/foo.foofn' relative to the project directory,
    without requiring the directory to be in sys.path or a package. The path may be absolute, and its folders
    may have dots in their names; 'functions.foo.foofn', with dots between the folders, works too.
    """
    module_path_str, fn_name = function_path.rsplit('.', 1)
    module_file_path = module_path_str + ".py"
    dotted = module_path_str.replace('.', '/') + ".py"
    if not os.path.isfile(module_file_path) and ("/" not in module_path_str or os.path.isfile(dotted)):
        module_file_path = dotted

    if not os.path.isfile(module_file_path):
        raise FileNotFoundError(f"Module file not found at: {module_file_path}")

    # One module per file, loaded again only when the file changes: tools from the same file share
    # its module-level state (what a file-reading tool read, for the editing tool to check)
    key = os.path.realpath(module_file_path)
    stamp = os.stat(key).st_mtime_ns
    cached = _function_modules.get(key)
    if cached is not None and cached[0] == stamp:
        module = cached[1]
    else:
        mod_name = f"_modulus_fn_{hashlib.sha256(key.encode()).hexdigest()[:12]}"
        spec = importlib.util.spec_from_file_location(mod_name, module_file_path)
        if spec is None or spec.loader is None:
            raise ImportError(f"Could not load module spec for: {module_file_path}")
        module = importlib.util.module_from_spec(spec)
        parent_dir = os.path.dirname(key)
        added_path = parent_dir not in sys.path
        if added_path:
            sys.path.insert(0, parent_dir)
        try:
            spec.loader.exec_module(module)
        finally:
            if added_path:
                try:
                    sys.path.remove(parent_dir)
                except ValueError:
                    pass
        _function_modules[key] = (stamp, module)

    fn = getattr(module, fn_name, None)
    if fn is None:
        raise AttributeError(f"Function '{fn_name}' not found in module '{module_file_path}'")
    return fn
