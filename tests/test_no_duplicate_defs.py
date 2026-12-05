"""No module defines the same top-level function or class twice: the second one silently replaces the first.

FUNK-146: a new `_say(msg)` in server.py replaced the existing `_say(symbol, text)`, and 287 tests failed far
away from the change. ruff's F811 does not catch a redefinition of a name that is used.
"""
import ast
import collections
import glob
import os

ROOT = os.path.join(os.path.dirname(__file__), "..")


def test_every_top_level_name_is_defined_once():
    twice = {}
    for path in sorted(glob.glob(os.path.join(ROOT, "*.py")) + glob.glob(os.path.join(ROOT, "scripts", "*.py"))):
        with open(path, encoding="utf-8") as f:
            tree = ast.parse(f.read(), path)
        names = collections.Counter(n.name for n in tree.body
                                    if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)))
        for name, n in names.items():
            if n > 1:
                twice[f"{os.path.basename(path)}:{name}"] = n
    assert twice == {}
