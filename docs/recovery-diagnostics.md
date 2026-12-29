# Read-only recovery diagnostics

Use `partitionguard doctor` before deciding how to recover an interrupted run.
It inspects the exact plan and original ledger, reports known blockers and unknown
conditions, and describes the next workflow. It does not execute actions, append
events, acknowledge pauses, grant approval, replace a baseline, or change a
recorded status.

```sh
# Offline: no database connection or optional storage SDK is required.
partitionguard doctor plan.json --ledger ledger.sqlite

# Live: explicitly opt into bounded reads of the prepared target.
export PARTITIONGUARD_CONNECTION='your-original-target-connection'
partitionguard doctor plan.json --ledger ledger.sqlite --check-target --json
```

Keep relevant source writers frozen during live checks and recovery. In a
controlled deployment, use the original protected runner and trust configuration.
Its connection must come from the environment; `--connection` is refused. A
standalone local run may use `--connection data.duckdb` with `--check-target`.
Connection strings and driver errors are omitted from diagnostic output.

## What is checked

Offline checks validate plan content, SQLite integrity, the ledger event chain
and run projections, exact saved-plan identity, the prepared approval-policy
identity, recorded approvals, checkpoints, and queued pause requests. Live checks
add target identity, runtime compatibility, the original bounded source baseline,
replacement-column ownership/type, and partition assignment parity. Completed
runs are also checked against the full verification policy. Eligible failed
verification and paused canary states receive their applicable policy checks.

Recorded reviewer authentication evidence is checked as part of ledger integrity;
doctor does not independently reverify archived SSH signatures. Its report is
unsigned and is not a new approval receipt. A missing initial or continuation
approval remains a blocker.

| Assessment | Exit | Meaning |
| --- | --- | --- |
| `OBSERVED_CONSISTENT` | 0 | The observations support the described workflow at this instant. This is not execution authorization or recorded verification success. |
| `INCONCLUSIVE` | 4 | Required observations are unavailable, including an ordinary offline inspection. Do not infer readiness from unchecked conditions. |
| `BLOCKED` | 6 | A safety prerequisite fails, such as source drift, target mismatch, missing approval, a pending pause, or failed live policy. |
| Invalid input | 2 | Options or the immutable plan could not be validated. |

The `--json` report has `diagnostic_version: 1`, `observed_at`, `recorded_status`,
per-check status/code, per-action observations, checkpoint counts, limitations,
`next_step`, and `exit_code`. A blocker takes precedence over an unknown
observation. Inspect both the assessment and individual checks.

## Checkpoints are evidence to reconcile

| Observation | Meaning |
| --- | --- |
| `NOT_CHECKED` / `UNKNOWN` | No live conclusion is available. |
| `PENDING_ADD` / `REPLAY_ADD` / `WAIT_FOR_ADD` | The approved replacement is absent; follow the executor's reconciliation path. |
| `RECONCILE_ADD` / `RECONCILE_UNCHECKPOINTED_ADD` | The replacement exists with admissible started-action evidence and the expected type. |
| `RECONCILE_CHECKPOINT` | A checkpoint is recorded and the partition assignment currently matches. |
| `REPLAY_IDEMPOTENT` | Assignment parity passes without a checkpoint. Explicit resume still replays the deterministic assignment. |
| `REPLAY_REQUIRED` | Assignment parity does not pass. Investigate the interruption before explicit replay. |
| `INVESTIGATE_TARGET` | Replacement ownership or type is unsafe; do not adopt or edit it to force continuation. |

An absent checkpoint cannot prove that a target transaction rolled back. A crash
may occur after commit but before checkpoint persistence. Doctor only observes;
the executor repeats the ownership, baseline, runtime and parity checks under
its own locks and records any subsequent reconciliation. Keep the same approved
plan, target and ledger. Do not clear failed actions or replace the baseline.

If a recorded `COMPLETE` run now fails policy, doctor reports
`RECORD_VERIFICATION_FAILURE` while leaving that recorded status untouched. Run
`partitionguard verify` to persist fresh evidence, investigate the discrepancy,
then use the original explicit recovery procedure. A persistent custom-policy or
canary failure needs investigation; replaying matching assignments is not a fix.

## How inspection remains read-only

Doctor acquires a shared, nonblocking lock on the **existing** controller lock
file. It refuses a busy controller and never creates a missing ledger or lock.
It copies the database and any WAL/rollback journal into a private temporary
directory, opens only that copy with SQLite `mode=ro` and `query_only`, and checks
schema versions 0 and 1 without migrating the original. This also avoids SQLite
creating shared-memory sidecars beside the original ledger. Symlinks and
nonregular input files are refused. The combined snapshot has a 256 MiB cap;
larger or unsupported ledgers produce an inconclusive diagnostic.

The temporary directory is mode 0700 and copied files are mode 0600, and cleanup
runs when inspection exits normally. Ledger copies contain sensitive plans and
SQL. Use a private encrypted `TMPDIR` under the same operational controls as the
ledger, including cleanup after process or host failure. The shared lock excludes
cooperating PartitionGuard controllers, not arbitrary external SQLite writers.

Live adapters are explicitly opened read-only. PostgreSQL may set session-local
limits and the Delta verifier may create in-memory query views; neither changes
the stored dataset. Bounded source/parity/policy scans can still be expensive and
may scan physical data beyond the logical date scope. Normal workload caps and
adapter timeouts apply. Failed queries produce unknown observations, not false
policy failures or success. These are observations over several reads, not a
distributed snapshot or a fence against concurrent writers.

Diagnostic output omits raw SQL, DSNs, source values, fingerprints, raw driver
exceptions, and policy observations. Plan IDs, action/column labels, partition
dates, statuses and checkpoint counts remain visible. Review output before
sharing; this field filter is not an arbitrary-text secret detector.

## Reproduce the recovery demonstration

```sh
python examples/recovery_report.py --output /tmp/partitionguard-evidence
```

Use a new output directory. Actual synthetic-data output observed on 2026-12-29:

```text
SIGKILL after target commit: RUNNING; backfill checkpoint absent
Doctor after commit gap: RESUME_RECONCILIATION; uncheckpointed assignment identified
Execution without explicit resume: refused (exit 6)
Fresh-process resume: COMPLETE; 4 checkpoints
Doctor after corruption: RECORD_VERIFICATION_FAILURE; recorded COMPLETE state unchanged (exit 6)
Deliberate target corruption: verification failed (exit 5)
Explicit resume after corruption: COMPLETE; verification passed
Exported recovered, corrupted and repaired HTML/JSON evidence snapshots
```

The example saves `interrupted-doctor.json` and `corruption-doctor.json` alongside
its [filtered evidence reports](evidence-reports.md). CI publishes these files
in `migration-evidence`, excluding working databases and ledgers. The
[recovery tutorial](tutorials/04-recovery.md) also executes doctor before resume.
All examples run locally and create no AWS resources.
