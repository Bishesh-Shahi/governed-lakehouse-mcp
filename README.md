# governed-lakehouse-mcp

A governed data layer for AI agents. An MCP server that lets an agent such as Claude ask questions of a
healthcare lakehouse (Apache Iceberg tables queried with DuckDB) **without ever touching raw PHI or running
SQL it wrote itself.** All data is synthetic: Synthea patients and claims generated from them. No real or
employer data is used anywhere in this project.

## Spec

### Principals and roles
Every request carries a principal (`user_id`, `role`). The demo assigns roles from server config. Production
identity is out of scope (see Limitations).

| Role | Sees | Row scope |
|---|---|---|
| `population_analyst` | Aggregate metrics only. No patient-level rows. | All organizations |
| `care_coordinator` | Aggregates plus patient-level rows with direct identifiers masked | Only patients attributed to their assigned organization |
| `auditor` | The audit log only. No clinical or claims data. | n/a |

### What an agent can ask
The agent never sends SQL. It has four tools:

- `list_metrics` lists the metrics this role may query, with descriptions and allowed dimensions.
- `describe_metric(name)` returns the definition, grain, dimensions and caveats from the YAML semantic layer.
- `ask(question)` takes a plain-English question. The server resolves it to **one defined metric** plus
  dimensions, filters and a time range, then compiles SQL from the metric definition. If the question
  can't be resolved to a metric with confidence, the server returns the closest candidates and runs nothing.
- `query_metric(metric, dimensions, filters, time_range)` is the structured form of the same request.

Initial metrics: `member_count`, `encounter_count`, `claims_paid_amount`, `pmpm_cost` (paid per member per
month), `er_visit_rate`, `readmission_rate_30d`. Dimensions: `month`, `payer`, `organization`, `age_band`,
`gender`, `condition_category`, `claim_type`. Filters accept only declared dimension values.

### What an agent can never see
- **Direct identifiers**, modeled on the HIPAA Safe Harbor list: name, SSN, driver's licence, passport,
  street address, city, ZIP below 3 digits, phone, email, full birth date, raw MRN or member ID. They are
  masked or dropped before results leave the server, for every role.
- **Small cells.** Any aggregate cell with fewer than 11 patients is suppressed. This follows the common
  CMS small-cell rule.
- **Free-form SQL.** Agents can't run `SELECT *`, DDL, DML, multiple statements, or reads of tables,
  system catalogs, files or URLs outside the metric's declared sources. DuckDB runs read-only with external
  access disabled.
- **Rows outside the principal's scope.** Row filters are injected at compile time, not requested by the
  agent.
- **Expensive queries.** Requests are rejected before execution when the estimated rows scanned exceed the
  cap. The caps are 5 s wall time and 1,000 returned rows.
- **The audit log.** Only `auditor` can read it, and no other role can query audit tables.

### Request pipeline
`principal → resolve metric → compile SQL with row and column policy → static check (sqlglot AST allow-list)
→ cost estimate (EXPLAIN) → execute read-only → mask and suppress → audit`

Every stage can deny the request. A denial returns a stable reason code such as `METRIC_NOT_FOUND`,
`COLUMN_FORBIDDEN`, `COST_EXCEEDED`, `ROLE_FORBIDDEN` or `SQL_REJECTED`. It never returns partial data.

### What gets logged
One audit event is written for **every** request: allowed, denied, or errored. Each event is an
OpenTelemetry span and log record, exported to a local append-only JSONL file and, optionally, to an OTLP
collector.

| Field | Content |
|---|---|
| `event_id`, `timestamp`, `trace_id` | Identity and correlation |
| `user_id`, `role`, `client` | Who asked, and through which MCP client |
| `question` | The question as asked, truncated to 2,000 characters |
| `resolved_metric`, `dimensions`, `filters` | What the server decided was meant |
| `generated_sql` | The exact SQL executed, or the SQL that was rejected |
| `row_filters_applied`, `masked_columns`, `suppressed_cells` | The governance that was applied |
| `cost_estimate`, `rows_returned`, `duration_ms` | Cost and size |
| `outcome`, `reason_code` | `allowed`, `denied` or `error`, and the reason |
| `policy_version`, `prev_hash` | Hash of the policy files, plus the previous event's hash for a tamper-evident chain |

**Result values are never logged.** Only shapes and counts are.

### Non-goals
- This is not a certified HIPAA-compliant system. It demonstrates the controls; it does not replace a
  compliance program.
- Authentication is out of scope. The demo trusts its configured principal.
- There are no writes, no ad-hoc exploration, and no LLM inside the server. Language understanding stays
  with the agent, and the server is deterministic and testable.

---

## Try it

Status: the thin end-to-end slice works. One metric (`encounter_count`) can be asked about in plain
English and returns SQL, rows and an audit event id. Roles, masking and cost caps come next.

```sh
docker compose up --build -d --wait               # seeds synthetic data on first start
docker compose exec govlake python -m govlake.smoke
```

```text
ok: ask -> 12 rows, audit 733d0cc1-...
    sql: SELECT CAST(date_trunc('month', "start") AS DATE) AS "month", COUNT(*) AS "encounter_count"
         FROM "encounters" WHERE "start" >= ? AND "start" < ? GROUP BY 1 ORDER BY 1 LIMIT 1000
ok: forged Host rejected with HTTP 421
```

Local development: `make install && make check` (needs [uv](https://docs.astral.sh/uv/)).

*Architecture and limitations will be added below as the milestones land.*
