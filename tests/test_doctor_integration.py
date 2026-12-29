import json

import pytest
from infrastructure import owned_postgres as owned_postgres
from test_cli import demo as demo
from test_controlled_approval import setup
from test_doctor import close_case, prepare, run_doctor
from test_engine import case as case
from test_storage_conformance import conformance_target as conformance_target
from typer.testing import CliRunner

from partitionguard.cli import app
from partitionguard.diagnostics import diagnose
from partitionguard.engine import Engine, InjectedFailure
from partitionguard.inspection import inspect_ledger
from partitionguard.ledger import Ledger


def test_real_adapter_diagnosis_is_read_only_before_and_after_recovery(
    conformance_target, tmp_path
):
    target = conformance_target
    path = tmp_path / "doctor.sqlite"
    with target.factory(False) as adapter, Ledger(path) as ledger:
        engine = Engine(adapter, ledger)
        engine.dry_run(target.plan)
        engine.approve(target.plan, target.plan.id, "reviewer")
        with pytest.raises(InjectedFailure):
            engine.apply(target.plan, "operator", maintenance_window=True, fail_after=1)
        original = ledger.get(target.plan.id)
    before = target.inspect()
    ledger_bytes = path.read_bytes()
    with inspect_ledger(path) as ledger, target.factory(True) as adapter:
        result = diagnose(target.plan, ledger, adapter=adapter)
    assert result["next_step"]["code"] == "RESUME_RECONCILIATION"
    assert result["exit_code"] == 0
    assert target.inspect() == before
    assert path.read_bytes() == ledger_bytes
    with target.factory(False) as adapter, Ledger(path) as ledger:
        engine = Engine(adapter, ledger)
        completed = engine.apply(target.plan, "operator", resume=True, maintenance_window=True)
        assert completed["baseline"] == original["baseline"]
    before = target.inspect()
    with inspect_ledger(path) as ledger, target.factory(True) as adapter:
        result = diagnose(target.plan, ledger, adapter=adapter)
        assert result["next_step"]["code"] == "NO_RECOVERY_OBSERVED"
        assert ledger.get(target.plan.id)["status"] == "COMPLETE"
    assert target.inspect() == before


def test_controlled_doctor_never_downgrades_policy_or_leaks_driver_errors(demo, monkeypatch):
    args, _, _, _ = setup(demo, monkeypatch)
    runner = CliRunner()

    def run(*options):
        result = runner.invoke(app, ["doctor", *map(str, args), "--json", *options])
        assert result.exit_code == 6
        return json.loads(result.stdout)

    result = run("--check-target")
    assert result["next_step"]["code"] == "APPROVE_PREPARED_PLAN"
    result = run("--check-target", "--connection", "private-connection-secret")
    assert result["checks"][0]["code"] == "PROTECTED_CONNECTION_REQUIRED"
    assert "private-connection-secret" not in json.dumps(result)

    def fail(*args, **kwargs):
        raise ValueError("postgresql://operator:private-password@warehouse")

    monkeypatch.setattr("partitionguard.adapters.open_adapter", fail)
    result = run("--check-target")
    assert result["next_step"]["code"] == "RESTORE_CONNECTION"
    assert "private-password" not in json.dumps(result)
    monkeypatch.delenv("PARTITIONGUARD_TRUST_FILE")
    result = run()
    assert result["next_step"]["code"] == "RESTORE_APPROVAL_POLICY"


def test_missing_connection_and_options_are_actionable(case, tmp_path, monkeypatch):
    value = prepare(case)
    close_case(case)
    monkeypatch.delenv("PARTITIONGUARD_CONNECTION", raising=False)
    result = run_doctor(tmp_path, value, live=False, expected=4, extra=("--check-target",))
    assert result["next_step"]["code"] == "CONFIGURE_CONNECTION"
    result = run_doctor(
        tmp_path, value, live=False, expected=2, extra=("--connection", "private-value")
    )
    assert result["checks"][0]["code"] == "INVALID_OPTIONS"
    assert "private-value" not in json.dumps(result)
