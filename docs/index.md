# PartitionGuard

**Safely plan, execute, recover, and verify changes to production data products.**

PartitionGuard focuses on bounded, additive migrations of existing datasets. A plan connects the contract change, affected consumers, physical actions, approval, checkpoints, and deterministic acceptance evidence. The migration run is the main product object.

Start with the runnable tutorials in the navigation. The [problem statement](problem-statement.md), [competitive review](competitive-landscape.md), and [architecture](architecture.md) explain why the project exists and what it deliberately leaves to transformation, catalog, and orchestration tools.

## Execution boundaries

This candidate executes replacement-column additions and bounded copy/cast backfills. It requires a dry run, approval of the full plan digest, finite date/row limits, a maintenance window, and passing verification. The original column remains available. Producer changes, consumer cutover, and retiring the old column are separate operational steps.

DuckDB and PostgreSQL adapters establish the relational path. The [Delta adapter](delta.md) adds physically partitioned local execution and historical verification. Open standards are treated as interoperability inputs: read [ODCS support and limits](standards-integration.md) before assuming every contract field is enforced.

## Review and contribution

Read [production operation boundaries](production-operations.md) before handling
lost connections, uncertain commit outcomes or unavailable ledger storage.
Use [read-only recovery diagnostics](recovery-diagnostics.md) to inspect original
run evidence and opt into bounded target checks before choosing a recovery path.

Use [migration evidence reports](evidence-reports.md) to export a locally checked
execution timeline as HTML or JSON. Its runnable demonstration shows real
process termination, fresh-process recovery, corruption detection and repair.

Read the [migration model](migration-model.md), [backfill model](backfill-model.md), [verification model](verification-model.md), and [plugin architecture](plugin-architecture.md) to understand the safety contract. The [roadmap](roadmap.md) separates implemented scope from future integrations. The [candidate release notes](releases/0.2.0.md) and [release operations](release-operations.md) explain what still needs owner action before public release.

For deployment prerequisites, see [workload limits](workload-limits.md),
[controlled approvals](controlled-approvals.md), and
[supported environments](supported-environments.md).
