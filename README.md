# governed-lakehouse-mcp

A governed data layer for AI agents. An MCP server that lets an agent such as Claude ask questions of a
healthcare lakehouse (Apache Iceberg tables queried with DuckDB) **without ever touching raw PHI or running
SQL it wrote itself.** All data is synthetic: Synthea patients and claims generated from them. No real or
employer data is used anywhere in this project.

## Spec

### Principals and roles
Every request carries a principal (`user_id`, `role`, and `organization` for row-scoped roles). The demo
assigns it from server config (`GOVLAKE_ROLE`, `GOVLAKE_ORG`). Production identity is out of scope (see
Limitations).

| Role | Sees | Row scope |
|---|---|---|
| `population_analyst` | Aggregate metrics only. No patient-level rows. | All organizations |
| `care_coordinator` | Aggregates plus the `patient_roster` dataset, identifiers masked | Only rows for their own organization |
| `auditor` | The audit log only. No clinical or claims data. | n/a |

### What an agent can ask
The agent never sends SQL. It has six tools:

- `list_metrics` lists the metrics and datasets this role may query, and how each dataset column comes back
  (`none`, `initial`, `year`, `zip3`, `pseudonymize` or `forbidden`).
- `describe_metric(name)` describes one of them.
- `ask(question)` takes a plain-English question. The server resolves it to **one defined metric or dataset**
  plus dimensions or columns, a grain and a year, using synonyms from the YAML semantic layer. If nothing
  matches with confidence, it returns the closest candidates and runs nothing.
- `query_metric(name, dimensions, columns, grain, year)` is the structured form of the same request.
- `read_audit(limit)` returns recent audit events and whether the hash chain is intact. It is open to
  `auditor` only.
- `health` reports the server version.

Defined today: the `encounter_count` metric (dimensions `encounter_class`, `payer`; grains `month`, `year`)
and the `patient_roster` dataset. Planned as the semantic layer grows: `member_count`, `claims_paid_amount`,
`pmpm_cost`, `er_visit_rate` and `readmission_rate_30d`, with `age_band`, `condition_category` and
`claim_type` dimensions.

### What an agent can never see
- **Direct identifiers**, modeled on the HIPAA Safe Harbor list: name, SSN, driver's licence, passport,
  street address, city, ZIP below 3 digits, phone, email, full birth date, raw MRN or member ID. Names
  come back as initials, birth dates as years, ZIPs as 3 digits and IDs as keyed HMAC tokens. SSN, street
  address and city are never returned; asking for them is denied with `COLUMN_FORBIDDEN` and logged.
- **Small cells.** Any aggregate cell with fewer than 11 patients is suppressed. This follows the common
  CMS small-cell rule.
- **Free-form SQL.** Agents can't send SQL at all. The server's own SQL is re-checked against an AST
  allow-list before it runs: no `SELECT *`, joins, subqueries, unions, DDL, DML, table functions or extra
  statements. DuckDB runs in memory with external access, extension loading and configuration changes
  locked.
- **Rows outside the principal's scope.** Row filters are injected by the server as bound parameters. The
  agent can't group or filter on the scoping column, and the static check refuses SQL without the filter.
- **Expensive queries.** A request is rejected before execution when its estimated rows touched exceed
  `GOVLAKE_MAX_SCAN_ROWS` (default 10 million). A running query is stopped after `GOVLAKE_QUERY_TIMEOUT_S`
  (default 5 s). Results are capped at 1,000 rows.
- **The audit log.** Only `auditor` can read it, through `read_audit`. Every read is itself audited.

### Request pipeline
`principal → resolve → authorize (role, row and column policy) → compile SQL (masks applied in SQL) → static
check (sqlglot AST allow-list) → cost estimate (table size and EXPLAIN) → execute with a time limit →
pseudonymize and suppress small cells → audit event and OpenTelemetry span`

Every stage can deny the request. A denial returns no data and a stable reason code: `METRIC_NOT_FOUND`,
`INVALID_REQUEST`, `ROLE_FORBIDDEN`, `COLUMN_FORBIDDEN`, `SQL_REJECTED`, `COST_EXCEEDED` or `QUERY_TIMEOUT`.
Failures return `INTERNAL_ERROR` without internals. If the audit event can't be written, the answer is
withheld and the request returns `AUDIT_UNAVAILABLE`.

### What gets logged
One audit event is written for **every** data request and audit read: allowed, denied, or errored. Events
go to an append-only, hash-chained `audit.jsonl`, which is the record of truth. Each request is also an
OpenTelemetry span with the same facts, written to `spans.jsonl`, never stdout, and optionally sent to an
OTLP collector. The span and the event reference each other.

| Field | Content |
|---|---|
| `event_id`, `timestamp`, `trace_id`, `span_id` | Identity and correlation with the span |
| `user_id`, `role`, `organization`, `tool` | Who asked, and through which tool |
| `question` | The question as asked, truncated to 2,000 characters |
| `request`, `resolved_target` | What the server decided was meant (target, dimensions, columns, grain, year) |
| `generated_sql`, `sql_params` | The exact SQL executed or rejected, and its bound parameters |
| `row_filters_applied`, `masked_columns`, `suppressed_cells` | The governance that was applied |
| `cost_estimate`, `rows_returned`, `duration_ms` | Cost and size |
| `outcome`, `reason_code` | `allowed`, `denied` or `error`, and the reason |
| `policy_version`, `prev_hash` | Fingerprint of the policy and semantic files, plus the previous event's hash for a tamper-evident chain |

**Result values are never logged,** in either the audit log or the spans. Neither is the pseudonym key.
Only shapes and counts are.

### Non-goals
- This is not a certified HIPAA-compliant system. It demonstrates the controls; it does not replace a
  compliance program.
- Authentication is out of scope. The demo trusts its configured principal.
- There are no writes, no ad-hoc exploration, and no LLM inside the server. Language understanding stays
  with the agent, and the server is deterministic and testable.

---

## Try it

Status: governance is in place. Roles with row- and column-level rules, PHI masking, small-cell
suppression, a static SQL check, cost and time caps, and OpenTelemetry audit spans all have tests that try
to break them.

```sh
docker compose up --build -d --wait               # seeds synthetic data on first start
docker compose exec govlake python -m govlake.smoke
```

```text
ok: list_metrics as population_analyst -> ['encounter_count']
ok: ask -> 12 rows, 0 suppressed, cost 3182, audit 0386e39e-...
ok: ask {'question': 'list patients'} -> denied ROLE_FORBIDDEN, audit 3ba58d52-...
ok: query_metric {'name': 'patient_roster', 'columns': ['ssn']} -> denied ROLE_FORBIDDEN, audit f51409f8-...
ok: forged Host rejected with HTTP 421
```

To act as another role, restart with, for example, `GOVLAKE_ROLE=care_coordinator GOVLAKE_ORG=org-riverbend`
or `GOVLAKE_ROLE=auditor` (see `.env.example`). As the coordinator, `list patients` returns rows like
`['p_74b4fb63d26bcfd3', 'S.', 'O.', 1991, 'F', '024**']`.

To replay a recorded session step by step (question, generated SQL, masking, audit entry), open
[docs/demo/index.html](docs/demo/index.html): one self-contained page with no network requests, ready to host
anywhere. `make demo` re-records it in the container. `make redteam` runs the 38-attack corpus, with
results in [docs/redteam-report.md](docs/redteam-report.md).

Local development: `make install && make check` (needs [uv](https://docs.astral.sh/uv/)).

*Architecture and limitations will be added below as the milestones land.*
