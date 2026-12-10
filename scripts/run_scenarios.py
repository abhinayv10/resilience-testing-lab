r"""PLAN.md task 7: run the never-run fault scenarios, 5 repeats each, with fixed settings.

Usage (Docker Desktop running, sandbox up and seeded):
    .venv\Scripts\python scripts\run_scenarios.py [--out results/task7/<date>] [--check-only]

Writes results/task7/<date>/manifest.json and runs.csv. Ctrl-C triggers the kill switch.
"""
from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from chaos import batch, catalog  # noqa: E402
from chaos.docker_ops import Docker  # noqa: E402
from chaos.engine import Engine  # noqa: E402
from chaos.paperless_client import PaperlessClient  # noqa: E402
from chaos.storage import Store  # noqa: E402


def main(argv=None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default=str(ROOT / "results" / "task7" / time.strftime("%Y-%m-%d")))
    ap.add_argument("--check-only", action="store_true", help="only compare the scenario list with the catalog")
    ap.add_argument("--rebuild", action="store_true",
                    help="recompute runs.csv and the summary in --out from the database; runs nothing")
    a = ap.parse_args(argv)
    store = Store()
    if a.rebuild:
        m = batch.rebuild(store, Path(a.out))
        print(batch.markdown_table(m["summary"]))
        return 0
    configs = [r["config"] for r in store.list_runs(kind="experiment", limit=100000)
               if r["state"] != "rejected" and r.get("config")]
    missing = batch.untested(catalog.scenarios(), configs)
    print("catalog scenarios with no recorded run:", missing)
    if sorted(missing) != sorted(batch.SCENARIOS):
        print("NOTE: the fixed scenario list differs from the catalog's untested list; using the catalog's list")
    scenarios = [s for s in batch.SCENARIOS if s in missing] + [s for s in missing if s not in batch.SCENARIOS]
    if a.check_only:
        return 0
    if not scenarios:
        print("nothing to run")
        return 0
    engine = Engine(store, Docker(), PaperlessClient)
    try:
        m = batch.run_batch(engine, Path(a.out), scenarios)
    except KeyboardInterrupt:
        print("\nCtrl-C: kill switch")
        engine.kill("Ctrl-C in batch")
        engine.wait(180)
        return 130
    print("results in", a.out)
    return 1 if m.get("stopped_early") else 0


if __name__ == "__main__":
    sys.exit(main())
