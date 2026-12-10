"""Task 7: `run` accepts every catalogued fault, and the fixed-settings batch
records per-run outcomes and measurements correctly."""
import csv
import json

import pytest

from chaos import batch, catalog, config
from chaos.__main__ import build_parser, run_config
from chaos.safety import validate_config


def parse(*args):
    return build_parser().parse_args(["run", *args])


# ---------------------------------------------------------------- CLI
@pytest.mark.parametrize("fault", config.ALL_FAULTS)
def test_run_accepts_every_catalogued_fault(fault):
    assert parse("--target", "db", "--fault", fault).fault == fault


def test_run_rejects_unknown_fault():
    with pytest.raises(SystemExit):
        parse("--target", "db", "--fault", "rm_rf")


def test_new_flags_pass_through_to_config():
    cfg = run_config(parse("--target", "broker", "--fault", "packet_loss", "--loss-pct", "30"))
    assert cfg.fault_type == "packet_loss" and cfg.loss_pct == 30
    assert cfg.cpu_limit is None and cfg.memory_mb is None
    cfg = run_config(parse("--target", "db", "--fault", "cpu_exhaustion", "--cpu-limit", "0.05"))
    assert cfg.cpu_limit == 0.05
    cfg = run_config(parse("--target", "db", "--fault", "memory_exhaustion", "--memory-mb", "64",
                           "--max-error-rate", "0.5", "--max-p95-ms", "4000"))
    assert cfg.memory_mb == 64
    assert cfg.thresholds.max_error_rate == 0.5 and cfg.thresholds.max_p95_latency_ms == 4000


def test_safety_limits_still_apply_to_new_flags():
    """The CLI builds the config; the unchanged safety policy still rejects it."""
    too_much = run_config(parse("--target", "db", "--fault", "packet_loss", "--loss-pct", "90"))
    assert any("outside" in e for e in validate_config(too_much))
    missing = run_config(parse("--target", "db", "--fault", "cpu_exhaustion"))
    assert any("cpu_limit is required" in e for e in validate_config(missing))
    wrong = run_config(parse("--target", "db", "--fault", "dependency_pause", "--memory-mb", "64"))
    assert any("only valid for memory_exhaustion" in e for e in validate_config(wrong))
    disk_on_db = run_config(parse("--target", "db", "--fault", "disk_exhaustion"))
    assert any("not permitted" in e for e in validate_config(disk_on_db))


def test_defaults_unchanged():
    a = parse("--target", "db")
    assert a.fault == config.FAULT_PAUSE and a.loss_pct is None and a.cpu_limit is None and a.memory_mb is None


# ---------------------------------------------------------------- fixed settings
def test_every_task7_config_is_within_the_production_safety_policy():
    for fault, target in batch.SCENARIOS:
        assert validate_config(batch.make_config(fault, target)) == [], (fault, target)


def test_task7_scenarios_are_catalog_pairs_and_fixed_settings():
    assert len(batch.SCENARIOS) == 9 and set(batch.SCENARIOS) <= set(catalog.scenarios())
    c = batch.make_config("packet_loss", "db")
    assert (c.duration_s, c.loss_pct, c.remediation) == (30, 30, "engine")
    assert batch.make_config("cpu_exhaustion", "broker").cpu_limit == 0.05
    assert batch.make_config("memory_exhaustion", "db").memory_mb == 64
    assert batch.make_config("disk_exhaustion", "webserver").loss_pct is None


def test_untested_ignores_order_and_lists_only_unseen_pairs():
    cat = [("a", "x"), ("a", "y"), ("b", "x")]
    assert batch.untested(cat, [{"fault_type": "a", "target": "y"}]) == [("a", "x"), ("b", "x")]
    assert batch.untested(cat, []) == cat


# ---------------------------------------------------------------- metric functions
def s(ts, phase, probe, ok):
    return {"ts": ts, "phase": phase, "probe": probe, "ok": ok}


SAMPLES = [
    s(1, "baseline", "web_root", True), s(2, "baseline", "doc_upload", True),
    s(11, "fault", "web_root", True), s(12, "fault", "doc_processing", False),  # not a critical probe
    s(13, "fault", "doc_upload", False), s(14, "fault", "doc_upload", True), s(15, "fault", "api_status", False),
    s(20, "recovery", "api_status", True), s(21, "post", "api_status", False),  # post phase is ignored
]


def test_probe_error_rates_counts_per_phase_and_probe():
    r = batch.probe_error_rates(SAMPLES)
    assert r["baseline"]["web_root"] == (0, 1)
    assert r["fault"]["doc_upload"] == (1, 2)
    assert r["fault"]["doc_processing"] == (1, 1)
    assert r["fault"]["api_documents"] == (0, 0)
    assert r["recovery"]["api_status"] == (0, 1)
    assert "post" not in r


def test_first_failure_uses_only_critical_fault_phase_failures():
    assert batch.first_failure_s(SAMPLES, 10.0) == 3.0  # doc_upload at 13, not doc_processing at 12
    assert batch.first_failure_s(SAMPLES, None) is None
    assert batch.first_failure_s([s(11, "fault", "web_root", True)], 10.0) is None


def run_rec(state="completed", result="completed", **out):
    return {"id": "exp-1", "state": state, "fault_start": 10.0, "fault_end": 25.5,
            "outcome": {"result": result, "abort_reason": None, "injected": True,
                        "fault_removal": {"verified": True},
                        "recovery": {"verified": True, "recovery_time_s": 1.234}, **out}}


def test_run_row_reads_outcome_timings_and_rates():
    row = batch.run_row(run_rec("aborted", "aborted_threshold", abort_reason="automatic abort: x"), SAMPLES,
                        [{"kind": "threshold_breach", "ts": 18.0}, {"kind": "fault_removed", "ts": 25.0}],
                        ("packet_loss", "db"), 2)
    assert row["repeat"] == 2 and row["state"] == "aborted" and row["abort_reason"] == "automatic abort: x"
    assert row["fault_held_s"] == 15.5 and row["recovery_time_s"] == 1.23
    assert row["first_failure_s"] == 3.0 and row["threshold_abort_s"] == 8.0
    assert row["fault_err_doc_upload"] == 0.5 and row["fault_n_doc_upload"] == 2
    assert row["fault_err_api_documents"] is None and row["fault_n_api_documents"] == 0
    assert batch.classify(row) == "aborted"


def test_classify_outcomes():
    ok = batch.run_row(run_rec(), [], [], ("a", "b"), 1)
    assert batch.classify(ok) == "completed" and ok["threshold_abort_s"] is None
    bad = batch.run_row(run_rec("failed", "cleanup_or_recovery_unverified",
                                recovery={"verified": False, "recovery_time_s": None}), [], [], ("a", "b"), 1)
    assert batch.classify(bad) == "unrecovered"
    assert batch.classify(batch.rejected_row(("a", "b"), 1, ["nope"])) == "rejected"
    assert batch.classify(batch.run_row(run_rec("aborted", "aborted", injected=False), [], [], ("a", "b"), 1)) \
        == "not_injected"


def test_summarize_counts_and_medians():
    rows = [{"fault_type": "f", "target": "t", "state": "completed", "injected": True, "removal_verified": True,
             "recovery_verified": True, "first_failure_s": x, "recovery_time_s": 1.0, "fault_err_web_root": e}
            for x, e in [(1.0, 0.0), (3.0, 0.5), (None, 1.0)]]
    rows.append({**rows[0], "state": "aborted"})
    sm = batch.summarize(rows)
    assert len(sm) == 1 and sm[0]["runs"] == 4
    assert sm[0]["outcomes"] == {"completed": 3, "aborted": 1}
    assert sm[0]["median_first_failure_s"] == 1.0  # (1, 1, 3); None is left out
    assert sm[0]["median_fault_err"]["web_root"] == 0.25
    assert sm[0]["median_fault_err"]["api_status"] is None


# ---------------------------------------------------------------- batch runner (fakes)
def small(repeats=2):
    return {**batch.SETTINGS, "duration_s": 1, "repeats": repeats, "max_error_rate": 1.0}


def test_run_batch_runs_each_repeat_and_writes_manifest_and_csv(engine, tmp_path, monkeypatch):
    monkeypatch.setattr(batch, "git_sha", lambda root=None: "abc123")
    m = batch.run_batch(engine, tmp_path, [("cpu_exhaustion", "db")], small(2), settle_s=0, ready_timeout_s=10,
                        run_timeout_s=60, log=lambda *_: None)
    assert m["stopped_early"] is None
    man = json.loads((tmp_path / "manifest.json").read_text(encoding="utf-8"))
    assert man["git_sha"] == "abc123" and man["seed"] is None and man["settings"]["duration_s"] == 1
    assert [r["repeat"] for r in man["runs"]] == [1, 2]
    assert all(r["outcome"] == "completed" and r["run_id"] for r in man["runs"])
    rows = list(csv.DictReader((tmp_path / "runs.csv").open(encoding="utf-8")))
    assert len(rows) == 2 and rows[0]["fault_type"] == "cpu_exhaustion" and rows[0]["recovery_verified"] == "True"
    for r in man["runs"]:
        assert engine.store.get_run(r["run_id"])["config"]["cpu_limit"] == 0.05
    assert engine.safety.active() is None and not engine.safety.blocked()


def test_run_batch_stops_at_once_when_blocked(engine, tmp_path):
    engine.safety.block("test block", None)
    m = batch.run_batch(engine, tmp_path, [("cpu_exhaustion", "db")], small(3), settle_s=0, ready_timeout_s=5,
                        log=lambda *_: None)
    assert "BLOCKED" in m["stopped_early"]
    assert json.loads((tmp_path / "manifest.json").read_text(encoding="utf-8"))["runs"] == []
    assert engine.store.list_runs(kind="experiment") == []


def test_run_batch_stops_after_a_run_that_leaves_the_lab_blocked(engine, docker, tmp_path):
    docker.fail_unpause = True  # rollback of a pause cannot be verified -> engine blocks
    m = batch.run_batch(engine, tmp_path, [("dependency_pause", "db")], small(3), settle_s=0, ready_timeout_s=5,
                        run_timeout_s=60, log=lambda *_: None)
    assert "BLOCKED" in (m["stopped_early"] or "")
    man = json.loads((tmp_path / "manifest.json").read_text(encoding="utf-8"))
    assert len(man["runs"]) == 1 and man["runs"][0]["outcome"] == "unrecovered"


def test_run_row_reads_critical_summary_and_tolerates_missing_metrics():
    rec = run_rec()
    rec["summary"] = {"metrics": {"baseline": {"critical": {"error_rate": 0.0, "p95_ms": 1100.4}},
                                  "fault": {"critical": {"error_rate": 0.33333, "p95_ms": 5038.2}}}}
    row = batch.run_row(rec, [], [], ("a", "b"), 1)
    assert (row["baseline_crit_err"], row["baseline_crit_p95_ms"]) == (0.0, 1100)
    assert (row["fault_crit_err"], row["fault_crit_p95_ms"]) == (0.333, 5038)
    bare = batch.run_row(run_rec(), [], [], ("a", "b"), 1)
    assert bare["fault_crit_err"] is None and bare["fault_crit_p95_ms"] is None


def test_markdown_table_reports_counts_and_marks_missing_values():
    rows = [{"fault_type": "f", "target": "t", "state": "aborted", "injected": True, "removal_verified": True,
             "recovery_verified": True, "first_failure_s": ff, "recovery_time_s": 1.0, "threshold_abort_s": 6.0,
             "fault_crit_err": 0.5, "fault_crit_p95_ms": 5000, "baseline_crit_p95_ms": 1100}
            for ff in (0.8, None)]
    table = batch.markdown_table(batch.summarize(rows))
    line = table.splitlines()[2]
    assert "| `f` | t | 2: 0 / 2 / 0 | 50% | 5000 (1100) | 0.8 (1 of 2) | 6.0 | 1.00 |" == line
    empty = batch.summarize([{**rows[1], "threshold_abort_s": None, "fault_crit_err": None}])
    assert "n/a (0 of 1)" in batch.markdown_table(empty) and "| n/a |" in batch.markdown_table(empty)


def test_rebuild_recomputes_rows_from_the_database_without_new_runs(engine, tmp_path, monkeypatch):
    monkeypatch.setattr(batch, "git_sha", lambda root=None: "abc123")
    batch.run_batch(engine, tmp_path, [("cpu_exhaustion", "db")], small(1), settle_s=0, ready_timeout_s=10,
                    run_timeout_s=60, log=lambda *_: None)
    before = len(engine.store.list_runs(kind="experiment"))
    (tmp_path / "runs.csv").unlink()
    m = batch.rebuild(engine.store, tmp_path)
    assert len(engine.store.list_runs(kind="experiment")) == before
    assert m["git_sha"] == "abc123" and m["rebuilt"] and len(m["runs"]) == 1
    rows = list(csv.DictReader((tmp_path / "runs.csv").open(encoding="utf-8")))
    assert rows[0]["run_id"] == m["runs"][0]["run_id"] and rows[0]["fault_crit_p95_ms"] != ""
