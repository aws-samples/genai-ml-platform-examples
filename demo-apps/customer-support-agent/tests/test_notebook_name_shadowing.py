"""Test: no notebook imports a name it later rebinds.

Credential-free and dependency-free. Run with:

    ./.venv/bin/python -m tests.test_notebook_name_shadowing

A notebook is one long module namespace, so an import at the top and an assignment two
hundred lines down are the same name. Notebook 05 imports from `reinvent_demo` in Step 0
and binds `governed` to a product dict in Step 1:

    governed = aws_run.read_governed_product(gp)

Adding `governed` to that import list therefore produced a module reference that was dead
from Step 1 onward, and the failure surfaced only when a cell in Step 7b read
`governed.EVAL_GATE_THRESHOLD` and got `AttributeError: 'dict' object has no attribute`.
Nothing caught it earlier: the import is legal, the assignment is legal, and the notebook
runs fine until the one cell that needs the module.

This is a whole class of bug rather than one mistake, and it costs a kernel restart and a
full AWS pass to find by running. `run_local_tests.py` cannot find it either, because the
clash was in an aws-only cell.

The rule: if a notebook imports a name from `reinvent_demo`, it may not assign that name
at module level. Either rename the local variable or do not import the module. Notebook 05
took the second option and reads `aws_run.EVAL_GATE_THRESHOLD` instead.
"""

from __future__ import annotations

import ast
import pathlib
import re
import sys

NBSRC = pathlib.Path(__file__).resolve().parent.parent / "nbsrc"

FAILURES: list[str] = []
CHECKS = 0


def check(cond: bool, msg: str) -> None:
    global CHECKS
    CHECKS += 1
    if cond:
        print(f"  ok    {msg}")
    else:
        FAILURES.append(msg)
        print(f"  FAIL  {msg}")


def _parse(path: pathlib.Path) -> ast.Module:
    """Parse a jupytext source. Blank out IPython magics, which are not Python."""
    src = "\n".join("" if re.match(r"\s*[%!]", line) else line
                    for line in path.read_text().split("\n"))
    return ast.parse(src)


def _imported_names(tree: ast.Module) -> dict[str, int]:
    """Names this notebook pulls in from the demo package, and where."""
    out: dict[str, int] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and (node.module or "").startswith("reinvent_demo"):
            for alias in node.names:
                out[alias.asname or alias.name] = node.lineno
    return out


def _module_level_assignments(tree: ast.Module) -> dict[str, int]:
    """Names bound at module level, which in a notebook means "in some cell"."""
    out: dict[str, int] = {}
    for node in tree.body:
        targets: list[ast.expr] = []
        if isinstance(node, ast.Assign):
            targets = list(node.targets)
        elif isinstance(node, (ast.AnnAssign, ast.AugAssign, ast.For)):
            targets = [node.target]
        for target in targets:
            for name in ast.walk(target):
                if isinstance(name, ast.Name):
                    out.setdefault(name.id, node.lineno)
    return out


def test_no_imported_name_is_rebound() -> None:
    sources = sorted(NBSRC.glob("*.py"))
    check(len(sources) >= 8, f"found the notebook sources ({len(sources)})")
    for path in sources:
        tree = _parse(path)
        imported = _imported_names(tree)
        assigned = _module_level_assignments(tree)
        clashes = {n: (imported[n], assigned[n]) for n in imported if n in assigned}
        detail = ", ".join(f"{n} (imported line {i}, rebound line {a})"
                           for n, (i, a) in sorted(clashes.items()))
        check(not clashes,
              f"{path.name} imports nothing it later rebinds"
              + (f" -- {detail}" if clashes else ""))


def test_the_detector_catches_the_bug_it_was_written_for() -> None:
    """Pin the detector against the real shape, so a refactor cannot neuter it.

    Without this, a change that stopped walking `ImportFrom` would leave every notebook
    reading "clean" and the suite would go green on a detector that checks nothing.
    """
    tmp = NBSRC.parent / ".shadowing_probe.py"
    tmp.write_text(
        "# %%\n"
        "from reinvent_demo import aws_run, governed  # noqa: E402\n"
        "\n# %%\n"
        "governed = aws_run.read_governed_product({})\n"
        "\n# %%\n"
        "print(governed.EVAL_GATE_THRESHOLD)\n")
    try:
        tree = _parse(tmp)
        imported = _imported_names(tree)
        assigned = _module_level_assignments(tree)
        check("governed" in imported, "the probe's import is seen")
        check("governed" in assigned, "and so is the assignment that shadows it")
        check(bool(set(imported) & set(assigned)),
              "so the detector reports the clash it was written for")
    finally:
        tmp.unlink(missing_ok=True)


def main() -> int:
    print("test_notebook_name_shadowing: an imported module stays the module")
    test_no_imported_name_is_rebound()
    test_the_detector_catches_the_bug_it_was_written_for()
    print(f"\n{CHECKS} checks, {len(FAILURES)} failed")
    if FAILURES:
        for m in FAILURES:
            print(f"  - {m}")
        return 1
    print("all notebook name-shadowing checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
