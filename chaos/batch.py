"""Fixed-settings batch of repeated experiments (PLAN.md task 7).

Runs each (fault, target) scenario N times in a row through the same
Engine.start path the `python -m chaos run` command uses (engine
remediation, rules only, no LLM), and records one row per run.

Measurement definitions (all read back from the run record and the
`samples` / `events` tables of data/chaos.sqlite3):

* first_failure_s: seconds from fault start to the *start* of the first
  user-facing request (safety.CRITICAL_PROBES) in the fault phase that
  failed; a sample's ts is when its request was sent, so a request that
  timed out is counted from when it began, not when it gave up. Empty if no
  user-facing probe failed while the fault was active.
* threshold_abort_s: seconds from fault start to the engine's automatic
  abort (the `threshold_breach` event). Empty if the run was not aborted.
* recovery_time_s: the engine's own verified recovery time (first of the
  consecutive good app probes after fault removal).
* <phase>_err_<probe>: error rate of that probe's samples in that phase,
  with <phase>_n_<probe> the number of samples it is based on.
"""
from __future__ import annotations

import csv
import json
import subprocess
import time
from dataclasses import asdict
from pathlib import Path
from typing import Callable, Iterable, Optional

from . import config
from .engine import ExperimentRejected
from .models import ExperimentConfig, Thresholds
from .safety import CRITICAL_PROBES

PROBES = ("web_root", "api_documents", "api_status", "doc_upload", "doc_processing")
PHASES = ("baseline", "fault", "recovery")

# The fixed settings approved for task 7. Thresholds not listed use the defaults.
SETTINGS = {
    "duration_s": 30,
    "max_error_rate": 0.5,
    "max_p95_latency_ms": 4000,
    "params": {
        config.FAULT_LOSS: {"loss_pct": 30},
        config.FAULT_CPU: {"cpu_limit": 0.05},
        config.FAULT_MEMORY: {"memory_mb": 64},
    },
    "repeats": 5,
    "remediation": "engine",
    "llm": "none (deterministic rules only)",
}

SCENARIOS: list[tuple[str, str]] = [
    (config.FAULT_LOSS, "db"), (config.FAULT_LOSS, "broker"),
    (config.FAULT_CPU, "db"), (config.FAULT_CPU, "broker"),
    (config.FAULT_REFUSE, "db"), (config.FAULT_REFUSE, "broker"),
    (config.FAULT_MEMORY, "db"), (config.FAULT_MEMORY, "broker"),
    (config.FAULT_DISK, "webserver"),
]


def make_config(fault: str, target: str, settings: dict = SETTINGS, repeat: int | None = None) -> ExperimentConfig:
    name = f"task7 {fault} on {target}" + (f" #{repeat}" if repeat else "")
    return ExperimentConfig(
        name=name, fault_type=fault, target=target, duration_s=settings["duration_s"],
        thresholds=Thresholds(max_error_rate=settings["max_error_rate"],
                              max_p95_latency_ms=settings["max_p95_latency_ms"]),
        remediation=settings["remediation"], **settings["params"].get(fault, {}),
    )


def untested(catalog: Iterable[tuple[str, str]], experiment_configs: Iterable[dict]) -> list[tuple[str, str]]:
    """Catalog scenarios with no recorded experiment run of any state other than rejected."""
    seen = {(c.get("fault_type"), c.get("target")) for c in experiment_configs}
    return [s for s in catalog if s not in seen]


def probe_error_rates(samples: Iterable[dict]) -> dict:
    """{phase: {probe: (errors, n)}} for the phases and probes of interest."""
    out: dict = {ph: {p: [0, 0] for p in PROBES} for ph in PHASES}
    for s in samples:
        cell = out.get(s["phase"], {}).get(s["probe"])
        if cell is None:
            continue
        cell[1] += 1
        if not s["ok"]:
            cell[0] += 1
    return {ph: {p: tuple(v) for p, v in d.items()} for ph, d in out.items()}


def first_failure_s(samples: Iterable[dict], fault_start: Optional[float]) -> Optional[float]:
    if fault_start is None:
        return None
    ts = [s["ts"] for s in samples
          if s["phase"] == "fault" and not s["ok"] and s["probe"] in CRITICAL_PROBES]
    return round(min(ts) - fault_start, 2) if ts else None


def run_row(run: dict, samples: list[dict], events: list[dict], scenario: tuple[str, str], repeat: int) -> dict:
    out = run.get("outcome") or {}
    fs, fe = run.get("fault_start"), run.get("fault_end")
    breach = [e["ts"] for e in events if e["kind"] == "threshold_breach"]
    rec = out.get("recovery") or {}
    row = {
        "fault_type": scenario[0], "target": scenario[1], "repeat": repeat, "run_id": run["id"],
        "state": run.get("state"), "result": out.get("result"),
        "abort_reason": out.get("abort_reason") or "",
        "injected": out.get("injected"),
        "fault_held_s": round(fe - fs, 2) if fs and fe else None,
        "removal_verified": (out.get("fault_removal") or {}).get("verified"),
        "recovery_verified": rec.get("verified"),
        "recovery_time_s": None if rec.get("recovery_time_s") is None else round(rec["recovery_time_s"], 2),
        "first_failure_s": first_failure_s(samples, fs),
        "threshold_abort_s": round(min(breach) - fs, 2) if breach and fs else None,
    }
    # the engine's own per-phase summary of the user-facing (critical) probes
    metrics = (run.get("summary") or {}).get("metrics") or {}
    for ph in ("baseline", "fault"):
        crit = (metrics.get(ph) or {}).get("critical") or {}
        er, p95 = crit.get("error_rate"), crit.get("p95_ms")
        row[f"{ph}_crit_err"] = None if er is None else round(er, 3)
        row[f"{ph}_crit_p95_ms"] = None if p95 is None else round(p95)
    rates = probe_error_rates(samples)
    for ph in PHASES:
        for p in PROBES:
            err, n = rates[ph][p]
            row[f"{ph}_err_{p}"] = round(err / n, 3) if n else None
            row[f"{ph}_n_{p}"] = n
    return row


def rejected_row(scenario: tuple[str, str], repeat: int, errors: list[str]) -> dict:
    return {"fault_type": scenario[0], "target": scenario[1], "repeat": repeat, "run_id": None,
            "state": "rejected", "result": "rejected", "abort_reason": "; ".join(errors), "injected": False}


def classify(row: dict) -> str:
    """completed / aborted / unrecovered / rejected / not_injected."""
    if row.get("state") == "rejected":
        return "rejected"
    if row.get("removal_verified") is False or row.get("recovery_verified") is False or row.get("state") == "failed":
        return "unrecovered"
    if not row.get("injected"):
        return "not_injected"
    return "aborted" if row.get("state") == "aborted" else "completed"


def summarize(rows: list[dict]) -> list[dict]:
    """Per-scenario counts and medians of the per-run measurements."""
    def median(xs):
        xs = sorted(x for x in xs if x is not None)
        if not xs:
            return None
        m = len(xs) // 2
        return round(xs[m] if len(xs) % 2 else (xs[m - 1] + xs[m]) / 2, 3)

    out = []
    order: list[tuple[str, str]] = []
    for r in rows:
        k = (r["fault_type"], r["target"])
        if k not in order:
            order.append(k)
    for k in order:
        rs = [r for r in rows if (r["fault_type"], r["target"]) == k]
        counts: dict[str, int] = {}
        for r in rs:
            c = classify(r)
            counts[c] = counts.get(c, 0) + 1
        s = {"fault_type": k[0], "target": k[1], "runs": len(rs), "outcomes": counts,
             "median_first_failure_s": median(r.get("first_failure_s") for r in rs),
             "runs_with_failure": sum(1 for r in rs if r.get("first_failure_s") is not None),
             "median_recovery_time_s": median(r.get("recovery_time_s") for r in rs),
             "median_threshold_abort_s": median(r.get("threshold_abort_s") for r in rs),
             "median_baseline_crit_p95_ms": median(r.get("baseline_crit_p95_ms") for r in rs),
             "median_fault_crit_p95_ms": median(r.get("fault_crit_p95_ms") for r in rs),
             "median_fault_crit_err": median(r.get("fault_crit_err") for r in rs),
             "median_fault_err": {p: median(r.get(f"fault_err_{p}") for r in rs) for p in PROBES}}
        out.append(s)
    return out


def write_outputs(out_dir: Path, manifest: dict, rows: list[dict]) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    manifest = {**manifest, "runs": [{k: r.get(k) for k in ("fault_type", "target", "repeat", "run_id", "state",
                                                            "result", "abort_reason")} | {"outcome": classify(r)}
                                     for r in rows],
                "summary": summarize(rows)}
    (out_dir / "manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    cols: list[str] = []
    for r in rows:
        cols += [k for k in r if k not in cols]
    with (out_dir / "runs.csv").open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=cols)
        w.writeheader()
        for r in rows:
            w.writerow({k: ("" if r.get(k) is None else r.get(k)) for k in cols})


def git_sha(root: Path = config.ROOT) -> str:
    try:
        sha = subprocess.run(["git", "rev-parse", "HEAD"], cwd=root, capture_output=True, text=True).stdout.strip()
        dirty = subprocess.run(["git", "status", "--porcelain"], cwd=root, capture_output=True, text=True).stdout
        return sha + ("-dirty" if dirty.strip() else "")
    except OSError:
        return "unknown"


def run_batch(engine, out_dir: Path, scenarios: list[tuple[str, str]] = SCENARIOS, settings: dict = SETTINGS,
              settle_s: float = config.SETTLE_S, ready_timeout_s: float = 300, run_timeout_s: float = 900,
              log: Callable[[str], None] = print) -> dict:
    """Run every scenario `repeats` times. Stops at once on a BLOCKED safety
    state, an environment that does not become healthy, or a run that does
    not finish. Results are rewritten after every run, so a stop keeps them."""
    store = engine.store
    manifest = {"task": "PLAN.md task 7: never-run fault scenarios",
                "date": time.strftime("%Y-%m-%d"), "started": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
                "git_sha": git_sha(), "seed": None,
                "seed_note": "the workload has no random component; no seed is used",
                "settings": settings, "timings": asdict(engine.timings),
                "scenarios": [list(s) for s in scenarios], "db": str(store.path),
                "stopped_early": None}
    rows: list[dict] = []

    def stop(reason: str) -> dict:
        manifest["stopped_early"] = reason
        manifest["finished"] = time.strftime("%Y-%m-%dT%H:%M:%S%z")
        write_outputs(out_dir, manifest, rows)
        log(f"BATCH STOPPED: {reason}")
        return manifest

    engine.recover_on_startup()
    for sc in scenarios:
        for rep in range(1, settings["repeats"] + 1):
            if engine.safety.blocked():
                return stop(f"safety state BLOCKED before {sc[0]}/{sc[1]} #{rep}: {engine.safety.blocked()}")
            t0 = time.time()
            while True:
                checks = engine.verify_environment()
                if all(c.ok for c in checks):
                    break
                if time.time() - t0 > ready_timeout_s:
                    bad = "; ".join(f"{c.name}: {c.detail}" for c in checks if not c.ok)
                    return stop(f"environment not healthy within {ready_timeout_s:.0f}s before "
                                f"{sc[0]}/{sc[1]} #{rep}: {bad}")
                time.sleep(5)
            cfg = make_config(sc[0], sc[1], settings, rep)
            log(f"{time.strftime('%H:%M:%S')} start {sc[0]} on {sc[1]} #{rep}")
            try:
                run_id = engine.start(cfg)
            except ExperimentRejected as ex:
                rows.append(rejected_row(sc, rep, ex.errors))
                write_outputs(out_dir, manifest, rows)
                log(f"   REJECTED: {'; '.join(ex.errors)}")
                if engine.safety.blocked():
                    return stop(f"safety state BLOCKED: {engine.safety.blocked()}")
                continue
            engine.wait(run_timeout_s)
            if engine.running_here():
                engine.kill("batch: run did not finish in time")
                engine.wait(180)
                return stop(f"run {run_id} did not finish within {run_timeout_s:.0f}s; kill switch used")
            run = store.get_run(run_id)
            row = run_row(run, store.samples(run_id), store.events(run_id, limit=1000), sc, rep)
            rows.append(row)
            write_outputs(out_dir, manifest, rows)
            log(f"   {run_id}: {classify(row)} ({row['result']}) {row['abort_reason'][:100]}"
                f" recovery={row['recovery_time_s']}s")
            if engine.safety.blocked():
                return stop(f"safety state BLOCKED after {run_id}: {engine.safety.blocked()}")
            time.sleep(settle_s)
    manifest["finished"] = time.strftime("%Y-%m-%dT%H:%M:%S%z")
    write_outputs(out_dir, manifest, rows)
    return manifest


def rebuild(store, out_dir: Path) -> dict:
    """Recompute runs.csv and the manifest summary from the database for the
    run ids an earlier batch recorded. Changes no run; keeps the manifest's
    metadata and adds the time of the rebuild."""
    manifest = json.loads((out_dir / "manifest.json").read_text(encoding="utf-8"))
    rows = []
    for r in manifest["runs"]:
        sc = (r["fault_type"], r["target"])
        if not r.get("run_id"):
            rows.append(rejected_row(sc, r["repeat"], [r.get("abort_reason") or ""]))
            continue
        run = store.get_run(r["run_id"])
        rows.append(run_row(run, store.samples(r["run_id"]), store.events(r["run_id"], limit=1000), sc, r["repeat"]))
    manifest["rebuilt"] = time.strftime("%Y-%m-%dT%H:%M:%S%z")
    write_outputs(out_dir, {k: v for k, v in manifest.items() if k not in ("runs", "summary")}, rows)
    return json.loads((out_dir / "manifest.json").read_text(encoding="utf-8"))


def markdown_table(summary: list[dict]) -> str:
    """Per-scenario table for the README, straight from the manifest summary."""
    fmt = lambda v, f="{:.0f}": "n/a" if v is None else f.format(v)  # noqa: E731
    lines = ["| Fault | Target | Runs: completed / aborted / unrecovered | User-facing error rate during fault (median) "
             "| p95 during fault, ms (median; baseline) | First failing request sent, s after injection "
             "(median over the runs that had one) "
             "| Abort after, s (median) | Recovery, s (median) |",
             "|---|---|---|---|---|---|---|---|"]
    for s in summary:
        o = s["outcomes"]
        lines.append(f"| `{s['fault_type']}` | {s['target']} | {s['runs']}: {o.get('completed', 0)} / "
                     f"{o.get('aborted', 0)} / {o.get('unrecovered', 0)} | {fmt(s['median_fault_crit_err'], '{:.0%}')} "
                     f"| {fmt(s['median_fault_crit_p95_ms'])} ({fmt(s['median_baseline_crit_p95_ms'])}) "
                     f"| {fmt(s['median_first_failure_s'], '{:.1f}')} ({s['runs_with_failure']} of {s['runs']}) | {fmt(s['median_threshold_abort_s'], '{:.1f}')} "
                     f"| {fmt(s['median_recovery_time_s'], '{:.2f}')} |")
    return "\n".join(lines)
