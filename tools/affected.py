"""Impacted-test selector for the fast inner loop (`poe affected`).

Use static imports to shorten the edit cycle. Dynamic edges can escape the graph.
The final gate also runs the independent package suites.

How it works:
  - `ruff analyze graph --direction dependents` gives a ONE-HOP `file → importers` map; we compute the
    reverse-transitive closure ourselves (BFS) — direct dependents alone would drop tests that reach a
    module through an intermediary.
  - A change touching a static-graph blind spot forces a FULL default-tier run: `conftest.py` (fixtures),
    test data, the `.lua` asset, a dynamic-import loader (`importlib`/`entry_points`), config/
    lockfiles, deinflect, or Python sources under a sibling package's src directory.
    A source module with no dependent test → FULL.
    `tools/**`, `tool_tests/**`, and `vibe/**` are outside application-test selection; `loop-tools-test`
    owns durable tool changes, while ignored `vibe/**` holds session-only scripts.
  - Residual, left to the pre-push full `poe all` (not chased here): a change to a module `conftest`
    *imports* can shift a fixture used by tests outside the closure. Escalating on that would collapse
    almost every selection to full (conftest pulls in the god-objects), so it is deliberately left out.

Runs pytest with `-p no:cacheprovider` so a subset run never overwrites `.pytest_cache` (`lastfailed`),
which the full pre-push run relies on.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from collections import deque
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

TIER = "not (slow or integration or requires_display or e2e or live)"  # mirror `poe test`'s fast universe
DYNAMIC_IMPORT = (
    "importlib.import_module",
    "importlib.util",
    "__import__(",
    "__subclasses__(",
    "entry_points",
    "pkgutil",
)  # runtime import/dispatch the static graph can't see → route the module to a full run (over-select, safe)
CLOSURE_CAP = 20  # above this, the serial subset loses to the parallel full suite — just run full


def _git_paths(*args: str) -> set[str]:
    out = subprocess.run(["git", *args], cwd=ROOT, capture_output=True, check=True)
    return {os.fsdecode(path) for path in out.stdout.split(b"\0") if path}


def changed_files(base: str) -> list[str]:
    """Root-relative paths changed vs `base` (HEAD = working tree) plus untracked files."""
    # Moving code out of a package must still invalidate the old path.
    changed = _git_paths(
        "diff", "-z", "--name-only", "--no-renames", "--end-of-options", base, "--"
    )
    return sorted(changed | _git_paths("ls-files", "-z", "--others", "--exclude-standard"))


def _is_dynamic(root_path: str) -> bool:
    """A changed overlay .py that does runtime import resolution — the graph can't see its edges."""
    try:
        src = (ROOT / root_path).read_text(encoding="utf-8")
    except OSError:
        return False
    return any(tok in src for tok in DYNAMIC_IMPORT)


def classify(changed: list[str]) -> tuple[list[str], set[str], set[str]]:
    """(full_run_reasons, overlay_py_relpaths, changed_test_relpaths). A non-empty first element means a
    static-graph blind spot was touched → run the full default tier."""
    full: list[str] = []
    overlay_py: set[str] = set()
    changed_tests: set[str] = set()
    for f in changed:
        name = f.rsplit("/", 1)[-1]
        root, _, relative = f.partition("/")
        package_source = (
            root not in {"tools", "tool_tests", "vibe", "tests", "src"}
            and relative.startswith("src/")
            and f.endswith(".py")
        )
        if package_source or f.startswith("deinflect/") or name in {"pyproject.toml", "uv.lock"}:
            full.append(f)  # code dep overlay imports, or a config/lock change
        elif not f.startswith(("src/", "tests/")):
            continue  # docs / tools / vibe / install / .github — outside the application suite
        elif (
            name == "conftest.py"
            or (root == "tests" and not f.endswith(".py"))
            or f.endswith(".lua")
        ):
            full.append(f)
        elif f.endswith(".py"):
            if f.startswith("tests/") and not (ROOT / f).exists():
                continue
            if f.startswith("src/") and _is_dynamic(f):
                full.append(f)
            else:
                overlay_py.add(f)
                if f.startswith("tests/"):
                    changed_tests.add(f)
    return full, overlay_py, changed_tests


def dependents_graph() -> dict[str, list[str]]:
    out = subprocess.run(
        ["ruff", "analyze", "graph", "--direction", "dependents"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=True,
    )
    return json.loads(out.stdout)  # overlay-relative keys


def closure_tests(seeds: set[str], graph: dict[str, list[str]]) -> set[str]:
    """Reverse-transitive closure over the one-hop dependents map → the test files it reaches.
    `conftest.py` is excluded: it isn't a test, and because it imports the god-objects it sits in almost
    every module's closure — escalating on it would collapse every selection to a full run. A change to
    conftest *itself* is caught earlier (`classify` → full); fixture-behaviour shifts from a change to a
    module conftest *imports* are a known residual the pre-push full `poe all` backstops."""
    seen: set[str] = set()
    q = deque(seeds)
    while q:
        for dep in graph.get(q.popleft(), []):
            if dep not in seen:
                seen.add(dep)
                q.append(dep)
    return {
        f
        for f in seen
        if f.startswith("tests/") and f.endswith(".py") and not f.endswith("conftest.py")
    }


def select(base: str) -> tuple[list[str] | None, str]:
    """Return (test files to run, reason), or (None, reason) to mean 'run the full default tier'."""
    changed = changed_files(base)
    if not changed:
        return [], "no changes"
    full, overlay_py, changed_tests = classify(changed)
    if full:
        return None, f"full run — blind-spot change: {full[:3]}"
    src_changed = {f for f in overlay_py if f.startswith("src/")}
    graph = dependents_graph()
    for source in sorted(src_changed):
        if not closure_tests({source}, graph):
            return None, f"full run — changed source has no dependent test: {source}"
    tests = closure_tests(overlay_py, graph) | changed_tests
    # Fixed per-run cost (heavy app import + worker startup) dominates wall-clock, and the full suite
    # parallelises across cores. A large closure run serially loses to that, so above the cap just run
    # full — TIA only wins for genuinely small closures (a leaf edit), where a single-process subset
    # skips the -n auto worker fan-out.
    if len(tests) > CLOSURE_CAP:
        return (
            None,
            f"full run — {len(tests)} impacted (> cap {CLOSURE_CAP}); parallel full is faster",
        )
    return sorted(tests), f"{len(tests)} impacted test file(s)"


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument(
        "--base",
        default="HEAD",
        help="git diff base (HEAD = working tree; or main / a merge-base ref)",
    )
    ap.add_argument(
        "--print",
        action="store_true",
        dest="print_only",
        help="print the selection, don't run pytest",
    )
    args = ap.parse_args()

    try:
        selected, reason = select(args.base)
    except subprocess.CalledProcessError as exc:
        ap.error(os.fsdecode(exc.stderr).strip() or str(exc))
    print(f"affected: {reason}", file=sys.stderr)
    if args.base == "HEAD" and reason == "no changes":
        # foot-gun: `--base HEAD` sees only the working tree, so after a commit it reports "no changes"
        # and runs 0 tests — reading as "all clear" though committed branch work went unchecked.
        ahead = subprocess.run(
            ["git", "rev-list", "--count", "origin/main..HEAD"],
            cwd=ROOT,
            capture_output=True,
            check=False,
        )
        n = int(ahead.stdout) if ahead.returncode == 0 else 0
        if n:
            print(
                f"  ⚠ working tree clean, but {n} commit(s) ahead of origin/main — run "
                f"`poe affected --base origin/main` to check committed work",
                file=sys.stderr,
            )
    if args.print_only:
        print("<FULL default tier>" if selected is None else "\n".join(selected))
        return 0
    if selected == []:
        return 0  # nothing impacted
    # `-p no:cacheprovider` keeps a subset from poisoning the failure cache. Full fallback parallelises
    # like `poe test`; a capped-small subset runs single-process (one app import beats -n auto's
    # per-worker import fan-out for a few files).
    pytest = [sys.executable, "-m", "pytest", "-p", "no:cacheprovider", "-q", "-m", TIER]
    cmd = [*pytest, "-n", "auto"] if selected is None else [*pytest, *selected]
    # `-m pytest` prepends cwd to sys.path; `poe test`'s pytest SCRIPT does not. The repo root holds
    # sibling package checkouts (taffylite/, resvglite/, libasslite/), so without this the optional-
    # extra probes (`find_spec("taffylite")`) hit those directories as empty namespace packages,
    # enable matrix axes whose module has no code, and fail ~30 tests the gate correctly skips.
    env = {**os.environ, "PYTHONSAFEPATH": "1"}
    return subprocess.run(cmd, cwd=ROOT, check=False, env=env).returncode


if __name__ == "__main__":
    sys.exit(main())
