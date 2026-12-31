# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Check for the java task: methods the index has to find at their line, and calls and fields it must not."""

import importlib
import os
import sys

sys.path.insert(0, "modulus/templates/home/functions")
sys.path.insert(0, os.getcwd())
# By name: the task's commit has this module, and today's code_tools doesn't
rm = importlib.import_module("code_tools.repomap")


def loc(body, kind="class"):
    return [(name, line) for _, _, name, line, _ in rm._extract_located("Demo.java", f"{kind} Demo {{\n    {body}\n}}\n")]


YES = [
    ("int target(int a) { return a; }", "class", 2),
    ("int target(int a) {\n        return a;\n    }", "class", 2),
    ("int target(int a)\n    {\n        return a;\n    }", "class", 2),
    ("@Override public int target(int a) { return a; }", "class", 2),
    ("@Override\n    public int target(int a) { return a; }", "class", 3),
    ("protected abstract int target(int a);", "class", 2),
    ("int target(int a);", "interface", 2),
    ("public int target(int a) throws IOException;", "interface", 2),
    ("default int target(int a) { return a; }", "interface", 2),
    ("public int target(int a) { return a; }", "class", 2),
    ("<T> T target(T a) { return a; }", "class", 2),
]
NO = [
    "void run() {\n        target(1);\n    }",
    "int run() {\n        return target(1);\n    }",
    "void run() {\n        int x = target(1);\n    }",
    "void run() {\n        if (target(1)) { go(); }\n    }",
    "Box run() {\n        return target(1) {\n        };\n    }",
]
bad = [(b, loc(b, k)) for b, k, line in YES if ("target", line) not in loc(b, k)]
bad += [(b, loc(b)) for b in NO if any(n == "target" for n, _ in loc(b))]
bad += [
    (b, loc(b))
    for b in ["private final int x = target(1);", "int x = target(1);"]
    if any(n in ("target", "x") for n, _ in loc(b))
]
assert not bad, bad
print("ok")
