"""Advisory recovery observations; never execute or persist a recovery action."""

from datetime import datetime, timezone

from .controls import PauseRequest
from .engine import Engine
from .models import normalize_type
from .planning import validate_plan
from .verification import capture_baseline, runtime_compatible, verify, verify_operation


def diagnose(plan, ledger, *, adapter=None, approval_policy=None):
    validate_plan(plan)
    if plan.blockers or plan.migration is None:
        raise ValueError("Diagnostics require a supported bounded migration plan")
    report = {
        "diagnostic_version": 1,
        "observed_at": datetime.now(timezone.utc).isoformat(),
        "plan_id": plan.id,
        "recorded_status": None,
        "checks": [],
        "actions": [],
        "limitations": [
            "Advisory snapshot, not approval or authorization to execute.",
            "Live checks are bounded reads and can be expensive; relevant writers must remain frozen.",
            "Execution must repeat all safety checks; observations do not fence external writers.",
            "Recorded authentication evidence is not independent signature re-verification.",
        ],
    }
    blockers = []
    unknown = []

    def check(name, status, code, message):
        report["checks"].append({"name": name, "status": status, "code": code, "message": message})
        if status == "FAIL":
            blockers.append(code)
        if status == "UNKNOWN":
            unknown.append(code)

    def policy_check(name, result, pass_code, fail_code, passed, failed):
        if _unevaluated(result):
            check(
                name,
                "UNKNOWN",
                "POLICY_CHECK_UNAVAILABLE",
                "A policy query could not be evaluated. This is not evidence of a policy pass or failure.",
            )
        else:
            success = result.get("passed") is True
            check(
                name,
                "PASS" if success else "FAIL",
                pass_code if success else fail_code,
                passed if success else failed,
            )

    def finish(next_step, instruction):
        report["assessment"] = (
            "BLOCKED" if blockers else "INCONCLUSIVE" if unknown else "OBSERVED_CONSISTENT"
        )
        report["next_step"] = {"code": next_step, "instruction": instruction}
        report["exit_code"] = 6 if blockers else 4 if unknown else 0
        return report

    run = ledger.get(plan.id)
    if run is None:
        check("run", "FAIL", "RUN_NOT_PREPARED", "No prepared run exists for this exact plan.")
        return finish(
            "PREPARE_PLAN",
            "Prepare and review the intended plan and target; do not replace an interrupted run's baseline.",
        )
    check(
        "ledger_integrity",
        "PASS",
        "LEDGER_VERIFIED",
        "SQLite, event chain and run projections were checked on a private copy.",
    )
    report["recorded_status"] = run["status"]
    if run["plan"] != plan.model_dump(mode="json"):
        check("plan", "FAIL", "PLAN_MISMATCH", "Saved plan content differs from the supplied plan.")
        return finish(
            "INVESTIGATE_PLAN", "Locate the original immutable plan; do not edit ledger evidence."
        )
    check("plan", "PASS", "PLAN_MATCHES", "The exact plan content matches the prepared run.")
    trust = approval_policy.identity if approval_policy else None
    policy_matches = run["approval_policy"] == trust
    check(
        "approval_policy",
        "PASS" if policy_matches else "FAIL",
        "POLICY_MATCHES" if policy_matches else "POLICY_MISMATCH",
        "Controller trust configuration matches the prepared policy."
        if policy_matches
        else "Restore the prepared trust configuration; do not downgrade controlled approvals.",
    )
    approved = run["approved_digest"] == plan.id
    check(
        "initial_approval",
        "PASS" if approved else "FAIL",
        "APPROVAL_RECORDED" if approved else "APPROVAL_REQUIRED",
        "Approval for this exact plan is recorded."
        if approved
        else "The exact prepared plan has not been approved.",
    )
    canary_waiting = run["status"] == "CANARY_PAUSED"
    if canary_waiting:
        check(
            "continuation",
            "FAIL",
            "CONTINUATION_REQUIRED",
            "A recorded canary pause requires explicit continuation approval.",
        )

    events = ledger.events(plan.id)
    started = {e["detail"].get("action_id") for e in events if e["kind"] == "ACTION_STARTED"}
    for action in plan.actions:
        if action.kind in {"add_column", "backfill"}:
            report["actions"].append(
                {
                    "action_id": action.id,
                    "kind": action.kind,
                    "partition": action.partition,
                    "checkpoint_recorded": action.id in run["checkpoints"],
                    "started_recorded": action.id in started,
                    "observation": "NOT_CHECKED",
                }
            )
    report["checkpoint_counts"] = {
        "recorded": sum(a["checkpoint_recorded"] for a in report["actions"]),
        "total": len(report["actions"]),
    }
    try:
        pending = PauseRequest(ledger.path, plan.id).read()
        previous = run["control"]["last_pause"]
        acknowledged = bool(
            pending
            and run["status"] == "PAUSED"
            and previous
            and pending["token"] == previous.get("token")
        )
        if pending and not acknowledged:
            check(
                "pause_request",
                "FAIL",
                "PAUSE_PENDING",
                "A queued request will pause the next execution at a boundary; it has not been removed.",
            )
        elif pending:
            check(
                "pause_request",
                "PASS",
                "PAUSE_ACKNOWLEDGEMENT_PENDING",
                "The pause was recorded; explicit resume will acknowledge its existing request.",
            )
        else:
            check(
                "pause_request",
                "PASS",
                "NO_PAUSE_PENDING",
                "No queued local pause request was observed.",
            )
    except Exception:
        check(
            "pause_request",
            "FAIL",
            "PAUSE_REQUEST_INVALID",
            "The local pause request cannot be read safely; inspect it without editing the ledger.",
        )

    if adapter is None:
        check(
            "target",
            "UNKNOWN",
            "LIVE_CHECK_REQUIRED",
            "Target identity, runtime, source data and checkpoint reconciliation have not been checked.",
        )
    else:
        if not adapter.read_only:
            raise ValueError("Diagnostics require an explicitly read-only adapter")
        try:
            Engine(adapter, ledger, approval_policy)._validate(plan)
            if adapter.identity != run["target_identity"]:
                check(
                    "target",
                    "FAIL",
                    "TARGET_MISMATCH",
                    "The connection does not match the prepared target; no source or parity scan was attempted.",
                )
            else:
                check(
                    "target",
                    "PASS",
                    "TARGET_MATCHES",
                    "Observed target identity matches the prepared target.",
                )
                observed = capture_baseline(adapter, plan)
                compatible = runtime_compatible(
                    observed["runtime_signature"], run["baseline"].get("runtime_signature")
                )
                check(
                    "runtime",
                    "PASS" if compatible else "FAIL",
                    "RUNTIME_COMPATIBLE" if compatible else "RUNTIME_MISMATCH",
                    "Runtime signatures satisfy the executor's compatibility rule."
                    if compatible
                    else "Runtime differs from the approved execution semantics; restore the supported environment.",
                )
                unchanged = {k: v for k, v in observed.items() if k != "runtime_signature"} == {
                    k: v for k, v in run["baseline"].items() if k != "runtime_signature"
                }
                check(
                    "source_baseline",
                    "PASS" if unchanged else "FAIL",
                    "SOURCE_MATCHES" if unchanged else "SOURCE_DRIFT",
                    "Observed bounded source evidence matches the original baseline."
                    if unchanged
                    else "Source evidence differs from the approved baseline; investigate without replacing it.",
                )
                if compatible and unchanged:
                    _inspect_actions(plan, run, adapter, report, started, check)
                    policy = plan.migration.execution
                    canary_scope = (
                        set(plan.migration.bounds.partitions()[: policy.canary_partitions])
                        if policy and policy.canary_partitions
                        else set()
                    )
                    canary_ready = bool(canary_scope) and all(
                        a["observation"] in {"RECONCILE_CHECKPOINT", "REPLAY_IDEMPOTENT"}
                        for a in report["actions"]
                        if a["kind"] == "backfill" and a["partition"] in canary_scope
                    )
                    if canary_waiting or (
                        run["status"] == "VERIFICATION_FAILED"
                        and (run["verification"] or {}).get("scope") == "canary"
                        and canary_ready
                    ):
                        result = Engine(adapter, ledger, approval_policy)._verify_canary(plan, run)
                        policy_check(
                            "canary",
                            result,
                            "CANARY_MATCHES",
                            "CANARY_CHECK_FAILED",
                            "The scoped canary policy currently passes.",
                            "Canary checks fail; continuation approval cannot proceed until the original recovery procedure is followed.",
                        )
                    if run["status"] == "COMPLETE":
                        result = verify(adapter, plan, run["baseline"])
                        policy_check(
                            "completed_verification",
                            result,
                            "COMPLETED_POLICY_PASSES",
                            "COMPLETED_POLICY_FAILED",
                            "The full policy currently passes.",
                            "The recorded COMPLETE state predates failing live verification; this diagnosis has not changed it.",
                        )
                    elif run["status"] in {"VERIFYING", "VERIFICATION_FAILED"} and all(
                        a["observation"]
                        in {
                            "RECONCILE_CHECKPOINT",
                            "REPLAY_IDEMPOTENT",
                            "RECONCILE_ADD",
                            "RECONCILE_UNCHECKPOINTED_ADD",
                        }
                        for a in report["actions"]
                    ):
                        result = verify(adapter, plan, run["baseline"])
                        policy_check(
                            "final_policy",
                            result,
                            "FINAL_POLICY_PASSES",
                            "FINAL_POLICY_FAILED",
                            "The full policy currently passes; its result has not been persisted.",
                            "Assignments match but full policy fails; blindly replaying assignments will not resolve this finding.",
                        )
        except Exception:
            check(
                "live_checks",
                "UNKNOWN",
                "LIVE_CHECK_FAILED",
                "A bounded live check failed or could not be evaluated. Raw driver errors and source values are omitted.",
            )

    # Priorities describe the operator's next workflow, never authorize a write.
    for code, step, message in (
        (
            "POLICY_MISMATCH",
            "RESTORE_APPROVAL_POLICY",
            "Restore the original controlled runner configuration before any continuation.",
        ),
        (
            "TARGET_MISMATCH",
            "RESTORE_TARGET",
            "Select the original prepared target; do not rebind this run.",
        ),
        (
            "RUNTIME_MISMATCH",
            "RESTORE_RUNTIME",
            "Use the approved or explicitly supported upgrade environment.",
        ),
        (
            "SOURCE_DRIFT",
            "INVESTIGATE_SOURCE",
            "Freeze writers and investigate the original source; do not overwrite its baseline.",
        ),
        (
            "TARGET_UNOWNED",
            "INVESTIGATE_TARGET",
            "Replacement ownership is not established by this run. Do not adopt foreign columns.",
        ),
        (
            "TARGET_TYPE_MISMATCH",
            "INVESTIGATE_TARGET",
            "Investigate the target schema before following the original recovery procedure.",
        ),
        (
            "COMPLETED_POLICY_FAILED",
            "RECORD_VERIFICATION_FAILURE",
            "Run verify to record the failure, investigate, then follow explicit recovery with this original plan and ledger.",
        ),
        (
            "CANARY_CHECK_FAILED",
            "INVESTIGATE_CANARY",
            "Investigate canary failure using the original approval/recovery workflow; continuation is not authorized.",
        ),
        (
            "FINAL_POLICY_FAILED",
            "INVESTIGATE_VERIFICATION",
            "Investigate the failing full policy without weakening approved checks or replacing the baseline.",
        ),
        (
            "PAUSE_REQUEST_INVALID",
            "INSPECT_PAUSE_REQUEST",
            "Inspect the private pause request without modifying checkpoint or approval evidence.",
        ),
        (
            "PAUSE_PENDING",
            "HONOR_PAUSE_REQUEST",
            "Honor the pending pause; the next execution will stop at a boundary. Do not remove it to force continuation.",
        ),
    ):
        if code in blockers:
            return finish(step, message)
    if unknown:
        return finish(
            "CHECK_LIVE_TARGET",
            "Run doctor with --check-target in the original supported environment. An unavailable live check cannot establish recovery conditions.",
        )
    if not approved:
        return finish(
            "APPROVE_PREPARED_PLAN",
            "Review and approve the exact plan, prepared target and scope through its original approval policy.",
        )
    if canary_waiting:
        return finish(
            "APPROVE_CONTINUATION",
            "Review the canary and obtain continuation approval, then explicitly resume; execution repeats the checks.",
        )
    if run["status"] == "COMPLETE":
        return finish(
            "NO_RECOVERY_OBSERVED",
            "No recovery work was observed at this instant. Run verify if you need fresh verification recorded in the ledger.",
        )
    if run["status"] == "APPROVED":
        return finish(
            "EXECUTE_APPROVED_PLAN",
            "Use the approved plan and original ledger with explicit execution and maintenance-window acknowledgement.",
        )
    policy = plan.migration.execution
    if policy and policy.canary_partitions and not run["control"]["continuation_approved"]:
        return finish(
            "RESUME_TO_CANARY_REVIEW",
            "Explicit resume reconciles work up to the verified canary pause. Obtain continuation approval before the remaining scope can execute.",
        )
    return finish(
        "RESUME_RECONCILIATION",
        "Investigate the interruption, maintain the source freeze, then explicitly resume the same approved plan and ledger. The executor rechecks and may replay assignments.",
    )


def unavailable(code, message, instruction, exit_code=4):
    """Safe diagnostics for failures before a run can be trusted or loaded."""
    return {
        "diagnostic_version": 1,
        "observed_at": datetime.now(timezone.utc).isoformat(),
        "assessment": "BLOCKED" if exit_code in {2, 6} else "INCONCLUSIVE",
        "recorded_status": None,
        "checks": [
            {
                "name": "inspection",
                "status": "FAIL" if exit_code in {2, 6} else "UNKNOWN",
                "code": code,
                "message": message,
            }
        ],
        "actions": [],
        "next_step": {"code": code, "instruction": instruction},
        "exit_code": exit_code,
        "limitations": ["No execution was authorized and no recovery state was changed."],
    }


def _inspect_actions(plan, run, adapter, report, started, check):
    schema = adapter.schema(plan.current.table)
    operations = {operation.target: operation for operation in plan.migration.operations}
    unsafe_targets = set()
    for target, operation in operations.items():
        if target not in schema:
            continue
        if f"add:{target}" not in started or run["status"] in {"PREPARED", "APPROVED"}:
            unsafe_targets.add(target)
            check(
                "replacement_ownership",
                "FAIL",
                "TARGET_UNOWNED",
                "A replacement exists without admissible ownership evidence for this run.",
            )
        elif schema[target] != normalize_type(operation.data_type):
            unsafe_targets.add(target)
            check(
                "replacement_type",
                "FAIL",
                "TARGET_TYPE_MISMATCH",
                "A replacement type differs from the approved representation.",
            )
    for action, observation in zip(
        (a for a in plan.actions if a.kind in {"add_column", "backfill"}),
        report["actions"],
        strict=True,
    ):
        target = action.operation.target
        if target in unsafe_targets:
            observation["observation"] = "INVESTIGATE_TARGET"
        elif target not in schema:
            observation["observation"] = (
                ("REPLAY_ADD" if observation["started_recorded"] else "PENDING_ADD")
                if action.kind == "add_column"
                else "WAIT_FOR_ADD"
            )
        elif action.kind == "add_column":
            observation["observation"] = (
                "RECONCILE_ADD"
                if observation["checkpoint_recorded"]
                else "RECONCILE_UNCHECKPOINTED_ADD"
            )
        else:
            result = verify_operation(adapter, plan, action.operation, action.partition)
            if _unevaluated(result):
                observation["observation"] = "UNKNOWN"
                check(
                    "partition_parity",
                    "UNKNOWN",
                    "PARITY_CHECK_UNAVAILABLE",
                    "A partition parity check could not be evaluated.",
                )
            elif result.get("passed") is True:
                observation["observation"] = (
                    "RECONCILE_CHECKPOINT"
                    if observation["checkpoint_recorded"]
                    else "REPLAY_IDEMPOTENT"
                )
            else:
                observation["observation"] = "REPLAY_REQUIRED"


def _unevaluated(result):
    return any(
        isinstance(c.get("observed"), dict) and "error" in c["observed"]
        for c in result.get("checks", [])
    )
