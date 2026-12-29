import json
import sqlite3
from pathlib import Path

import pytest
from test_engine import case as case
from test_engine import migration_plan
from typer.testing import CliRunner

from partitionguard.adapters import open_adapter
from partitionguard.cli import app
from partitionguard.controls import PauseRequest
from partitionguard.engine import Engine, InjectedFailure, VerificationFailed
from partitionguard.inspection import inspect_ledger
from partitionguard.ledger import Ledger
from partitionguard.models import Check, ExecutionPolicy
from partitionguard.planning import plan as build_plan
from partitionguard.planning import save_plan


def prepare(case, *, approve=True, fail=False, complete=False, canary=False):
    engine, adapter, ledger, value = case
    if canary:
        value = build_plan(
            value.current,
            value.proposed,
            value.adapter,
            value.migration.model_copy(update={"execution": ExecutionPolicy(canary_partitions=1)}),
        )
    engine.dry_run(value)
    if approve:
        engine.approve(value, value.id, "reviewer")
    if fail:
        with pytest.raises(InjectedFailure):
            engine.apply(value, "operator", maintenance_window=True, fail_after=1)
    if complete or canary:
        engine.apply(value, "operator", maintenance_window=True)
    return value


def close_case(case):
    _, adapter, ledger, _ = case
    adapter.close()
    ledger.close()


def run_doctor(tmp_path, value, *, live=True, expected=0, extra=()):
    artifact = tmp_path / "plan.json"
    if not artifact.exists():
        save_plan(value, artifact)
    args = ["doctor", str(artifact), "--ledger", str(tmp_path / "ledger.sqlite"), "--json"]
    if live:
        args += ["--check-target", "--connection", str(tmp_path / "warehouse.duckdb")]
    result = CliRunner().invoke(app, [*args, *map(str, extra)])
    assert result.exit_code == expected, result.output + str(result.exception)
    parsed = json.loads(result.stdout)
    assert parsed["exit_code"] == expected
    return parsed


def source_files(directory):
    return {
        p.name: (p.read_bytes(), p.stat().st_mtime_ns, p.stat().st_mode)
        for p in directory.iterdir()
        if p.is_file()
    }


def test_offline_never_opens_adapter_and_does_not_claim_recovery_readiness(
    case, tmp_path, monkeypatch
):
    value = prepare(case, fail=True)
    close_case(case)
    save_plan(value, tmp_path / "plan.json")
    before = source_files(tmp_path)

    def no_connection(*args, **kwargs):
        pytest.fail("Offline doctor must not load a storage SDK or open a target")

    monkeypatch.setattr("partitionguard.adapters.open_adapter", no_connection)
    result = run_doctor(tmp_path, value, live=False, expected=4)
    assert result["assessment"] == "INCONCLUSIVE"
    assert result["next_step"]["code"] == "CHECK_LIVE_TARGET"
    assert result["recorded_status"] == "FAILED"
    assert result["checkpoint_counts"] == {"recorded": 2, "total": 4}
    assert all(a["observation"] == "NOT_CHECKED" for a in result["actions"])
    assert source_files(tmp_path) == before


def test_interrupt_diagnose_resume_then_corruption_is_detected_without_writes(case, tmp_path):
    value = prepare(case, fail=True)
    close_case(case)
    save_plan(value, tmp_path / "plan.json")
    before = source_files(tmp_path)
    diagnosis = run_doctor(tmp_path, value)
    assert diagnosis["next_step"]["code"] == "RESUME_RECONCILIATION"
    assert [a["observation"] for a in diagnosis["actions"]] == [
        "RECONCILE_ADD",
        "RECONCILE_CHECKPOINT",
        "REPLAY_REQUIRED",
        "REPLAY_REQUIRED",
    ]
    assert source_files(tmp_path) == before
    with (
        open_adapter("duckdb", str(tmp_path / "warehouse.duckdb"), read_only=False) as adapter,
        Ledger(tmp_path / "ledger.sqlite") as ledger,
    ):
        original = ledger.get(value.id)
        assert (
            Engine(adapter, ledger).apply(value, "operator", resume=True, maintenance_window=True)[
                "status"
            ]
            == "COMPLETE"
        )
        adapter.execute("UPDATE shipments SET carrier_v2=999 WHERE id=1")
    before = source_files(tmp_path)
    failed = run_doctor(tmp_path, value, expected=6)
    assert failed["recorded_status"] == "COMPLETE"
    assert failed["next_step"]["code"] == "RECORD_VERIFICATION_FAILURE"
    assert source_files(tmp_path) == before
    with Ledger(tmp_path / "ledger.sqlite") as ledger:
        assert ledger.get(value.id)["status"] == "COMPLETE"
        assert ledger.get(value.id)["baseline"] == original["baseline"]


def test_commit_before_checkpoint_is_identified_and_resume_remains_idempotent(
    case, tmp_path, monkeypatch
):
    value = prepare(case)
    engine, _, ledger, _ = case
    checkpoint = ledger.checkpoint

    def gap(plan_id, action_id, detail):
        if action_id.startswith("backfill:"):
            raise RuntimeError("commit reply gap")
        return checkpoint(plan_id, action_id, detail)

    monkeypatch.setattr(ledger, "checkpoint", gap)
    with pytest.raises(RuntimeError):
        engine.apply(value, "operator", maintenance_window=True)
    close_case(case)
    result = run_doctor(tmp_path, value)
    first = next(a for a in result["actions"] if a["partition"] == "2026-01-01")
    assert first["checkpoint_recorded"] is False
    assert first["started_recorded"] is True
    assert first["observation"] == "REPLAY_IDEMPOTENT"
    with (
        open_adapter("duckdb", str(tmp_path / "warehouse.duckdb"), read_only=False) as adapter,
        Ledger(tmp_path / "ledger.sqlite") as fresh,
    ):
        assert (
            Engine(adapter, fresh).apply(value, "operator", resume=True, maintenance_window=True)[
                "status"
            ]
            == "COMPLETE"
        )
        assert adapter.fetch("SELECT COUNT(*) FROM shipments") == [(4,)]


@pytest.mark.parametrize(
    "change,step",
    [
        ("source", "INVESTIGATE_SOURCE"),
        ("foreign", "INVESTIGATE_TARGET"),
        ("type", "INVESTIGATE_TARGET"),
    ],
)
def test_live_blockers_are_explained_without_exposing_source_values(case, tmp_path, change, step):
    value = prepare(case, fail=change != "foreign")
    adapter = case[1]
    if change == "source":
        adapter.execute("UPDATE shipments SET carrier='private-source-value' WHERE id=2")
    elif change == "foreign":
        adapter.execute("ALTER TABLE shipments ADD COLUMN carrier_v2 INTEGER")
    else:
        adapter.execute("ALTER TABLE shipments ALTER COLUMN carrier_v2 TYPE VARCHAR")
    close_case(case)
    result = run_doctor(tmp_path, value, expected=6)
    assert result["next_step"]["code"] == step
    assert "private-source-value" not in json.dumps(result)


def test_wrong_target_and_changed_runtime_fail_closed(case, tmp_path, monkeypatch):
    value = prepare(case, fail=True)
    close_case(case)
    other = tmp_path / "other.duckdb"
    import duckdb

    duckdb.connect(str(other)).close()
    result = run_doctor(tmp_path, value, expected=6, extra=("--connection", other))
    assert result["next_step"]["code"] == "RESTORE_TARGET"
    assert all(a["observation"] == "NOT_CHECKED" for a in result["actions"])
    original = __import__("partitionguard.verification", fromlist=["version"]).version
    monkeypatch.setattr(
        "partitionguard.verification.version",
        lambda name: "different" if name == "duckdb" else original(name),
    )
    result = run_doctor(tmp_path, value, expected=6)
    assert result["next_step"]["code"] == "RESTORE_RUNTIME"


def test_canary_and_initial_approval_are_reported_but_never_granted(case, tmp_path):
    value = prepare(case, canary=True)
    close_case(case)
    result = run_doctor(tmp_path, value, expected=6)
    assert result["next_step"]["code"] == "APPROVE_CONTINUATION"
    with Ledger(tmp_path / "ledger.sqlite") as ledger:
        assert not ledger.get(value.id)["control"]["continuation_approved"]


def test_prepared_run_needs_approval_and_approved_run_needs_explicit_execution(case, tmp_path):
    value = prepare(case, approve=False)
    close_case(case)
    assert run_doctor(tmp_path, value, expected=6)["next_step"]["code"] == "APPROVE_PREPARED_PLAN"
    with (
        open_adapter("duckdb", str(tmp_path / "warehouse.duckdb")) as adapter,
        Ledger(tmp_path / "ledger.sqlite") as ledger,
    ):
        Engine(adapter, ledger).approve(value, value.id, "reviewer")
    assert run_doctor(tmp_path, value)["next_step"]["code"] == "EXECUTE_APPROVED_PLAN"


def test_pending_pause_is_not_acknowledged_by_diagnosis(case, tmp_path):
    value = prepare(case, fail=True)
    request = PauseRequest(case[2].path, value.id)
    request.create("operator")
    close_case(case)
    before = request.path.read_bytes()
    assert run_doctor(tmp_path, value, expected=6)["next_step"]["code"] == "HONOR_PAUSE_REQUEST"
    assert request.path.read_bytes() == before


def test_ledger_busy_missing_invalid_and_oversized_never_initialize_files(
    case, tmp_path, monkeypatch
):
    value = prepare(case)
    save_plan(value, tmp_path / "plan.json")
    assert run_doctor(tmp_path, value, live=False, expected=4)["assessment"] == "INCONCLUSIVE"
    close_case(case)
    import partitionguard.inspection as inspection

    before = source_files(tmp_path)
    monkeypatch.setattr(inspection, "MAX_SNAPSHOT_BYTES", 1)
    assert run_doctor(tmp_path, value, live=False, expected=4)["assessment"] == "INCONCLUSIVE"
    assert source_files(tmp_path) == before
    missing = tmp_path / "missing" / "ledger.sqlite"
    run_doctor(tmp_path, value, live=False, expected=4, extra=("--ledger", missing))
    assert not missing.parent.exists()


def test_snapshot_includes_uncheckpointed_wal_and_never_migrates_v0(case, tmp_path):
    value = prepare(case, fail=True)
    ledger = case[2]
    reader = sqlite3.connect(ledger.path)
    try:
        reader.execute("BEGIN")
        reader.execute("SELECT * FROM runs").fetchall()
        ledger.connection.execute("PRAGMA wal_autocheckpoint=0")
        ledger.connection.execute("PRAGMA user_version=0")
        close_case(case)
        assert Path(str(ledger.path) + "-wal").exists()
        before = source_files(tmp_path)
        with inspect_ledger(ledger.path) as snapshot:
            assert snapshot.connection.execute("PRAGMA user_version").fetchone()[0] == 0
            assert snapshot.get(value.id)["status"] == "FAILED"
            with pytest.raises(sqlite3.OperationalError):
                snapshot.connection.execute("DELETE FROM runs")
        assert source_files(tmp_path) == before
    finally:
        reader.close()


def test_corrupt_ledger_and_invalid_plan_return_sanitized_diagnostics(case, tmp_path):
    value = prepare(case)
    case[2].connection.execute("UPDATE runs SET status='COMPLETE'")
    case[2].connection.commit()
    close_case(case)
    result = run_doctor(tmp_path, value, live=False, expected=6)
    assert result["checks"][0]["code"] == "LEDGER_INTEGRITY_FAILED"
    (tmp_path / "plan.json").write_text('{"password":"private-plan-secret"}')
    result = run_doctor(tmp_path, value, live=False, expected=2)
    assert "private-plan-secret" not in json.dumps(result)


def test_final_policy_failure_is_not_mistaken_for_replayable_target_corruption(case, tmp_path):
    engine, _, _, _ = case
    value = migration_plan(checks=(Check(kind="sql", sql="SELECT COUNT(*) < 0 FROM {scope}"),))
    engine.dry_run(value)
    engine.approve(value, value.id, "reviewer")
    with pytest.raises(VerificationFailed):
        engine.apply(value, "operator", maintenance_window=True)
    close_case(case)
    assert (
        run_doctor(tmp_path, value, expected=6)["next_step"]["code"] == "INVESTIGATE_VERIFICATION"
    )


@pytest.mark.parametrize("failure", ["parity", "policy"])
def test_query_errors_are_inconclusive_and_filtered(case, tmp_path, monkeypatch, failure):
    value = prepare(case, fail=failure == "parity", complete=failure == "policy")
    close_case(case)
    method = "verify_operation" if failure == "parity" else "verify"
    monkeypatch.setattr(
        f"partitionguard.diagnostics.{method}",
        lambda *args: {
            "passed": False,
            "checks": [{"observed": {"error": "private-driver-message"}}],
        },
    )
    result = run_doctor(tmp_path, value, expected=4)
    assert result["assessment"] == "INCONCLUSIVE"
    assert "private-driver-message" not in json.dumps(result)


def test_failed_canary_policy_is_investigated_instead_of_blind_replay(case, tmp_path):
    engine, _, _, old = case
    policy = ExecutionPolicy(
        canary_partitions=1,
        canary_checks=(Check(kind="sql", sql="SELECT COUNT(*) < 0 FROM {scope}"),),
    )
    value = build_plan(
        old.current,
        old.proposed,
        old.adapter,
        old.migration.model_copy(update={"execution": policy}),
    )
    engine.dry_run(value)
    engine.approve(value, value.id, "reviewer")
    with pytest.raises(VerificationFailed):
        engine.apply(value, "operator", maintenance_window=True)
    close_case(case)
    assert run_doctor(tmp_path, value, expected=6)["next_step"]["code"] == "INVESTIGATE_CANARY"


@pytest.mark.parametrize("name", ["ledger.sqlite", "ledger.sqlite.lock"])
def test_snapshot_refuses_symlink_inputs_without_touching_their_targets(case, tmp_path, name):
    value = prepare(case)
    close_case(case)
    save_plan(value, tmp_path / "plan.json")
    path = tmp_path / name
    original = path.with_name(name + ".original")
    path.rename(original)
    path.symlink_to(original.name)
    before = source_files(tmp_path)
    result = run_doctor(tmp_path, value, live=False, expected=4)
    assert result["assessment"] == "INCONCLUSIVE"
    assert path.is_symlink()
    assert source_files(tmp_path) == before


def test_future_ledger_schema_is_not_migrated_or_claimed_valid(case, tmp_path):
    value = prepare(case)
    close_case(case)
    save_plan(value, tmp_path / "plan.json")
    with sqlite3.connect(tmp_path / "ledger.sqlite") as connection:
        connection.execute("PRAGMA user_version=99")
    before = source_files(tmp_path)
    result = run_doctor(tmp_path, value, live=False, expected=4)
    assert result["checks"][0]["code"] == "LEDGER_UNAVAILABLE"
    assert source_files(tmp_path) == before


def test_human_output_explains_unknown_conditions_and_does_not_change_state(case, tmp_path):
    value = prepare(case, fail=True)
    close_case(case)
    save_plan(value, tmp_path / "plan.json")
    before = source_files(tmp_path)
    result = CliRunner().invoke(
        app,
        ["doctor", str(tmp_path / "plan.json"), "--ledger", str(tmp_path / "ledger.sqlite")],
    )
    assert result.exit_code == 4
    assert "Recovery diagnosis: INCONCLUSIVE" in result.stdout
    assert "Recorded state: FAILED" in result.stdout
    assert "[UNKNOWN] LIVE_CHECK_REQUIRED" in result.stdout
    assert "Next step: CHECK_LIVE_TARGET" in result.stdout
    assert "Advisory only" in result.stdout
    assert source_files(tmp_path) == before
