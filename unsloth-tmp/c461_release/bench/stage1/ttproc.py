"""Run a real proto entry point with ttlog JSONL configured (issue #69).

The product entry points log through ``proto.ttlog``, which is OFF until
``configure`` is called. This wrapper is the Stage-1 evidence-collection
seam: it turns ttlog ON (DEBUG level, JSONL at the given path) and then
delegates to the REAL module via ``runpy`` — no product code is altered,
and the process is a genuine ``python -m proto.cli`` /
``python -m proto.transport`` run with structured logging attached.

Usage::

    python bench/stage1/ttproc.py HUB.jsonl proto.transport --port 0
    python bench/stage1/ttproc.py ALICE.jsonl proto.cli --hub HOST:PORT \
        run join cfg.json "send hi" exit
    python bench/stage1/ttproc.py ALICE.jsonl proto.cli --hub HOST:PORT

The ready line, exit codes, and stdout/stderr contracts are the wrapped
module's own — the wrapper only prepends ``ttlog.configure``.
"""
from __future__ import annotations

import runpy
import sys
from pathlib import Path

# repo root on sys.path so this runs from any cwd without an install
_REPO = Path(__file__).resolve().parents[2]
if str(_REPO) not in sys.path:
    sys.path.insert(0, str(_REPO))

from proto import ttlog  # noqa: E402  (bootstrap must run first)


def main(argv):
    """Configure ttlog to ``argv[0]``, then run ``argv[1]`` as ``__main__``."""
    if len(argv) < 2:
        print("usage: ttproc.py LOG.jsonl MODULE [module-args...]",
              file=sys.stderr)
        return 2
    log_path, module = argv[0], argv[1]
    ttlog.configure("DEBUG", log_path)
    sys.argv = [module, *argv[2:]]
    runpy.run_module(module, run_name="__main__")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
