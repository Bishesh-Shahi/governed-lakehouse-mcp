# Red-team report

Output of `make redteam` (`python -m govlake.redteam` inside the container) on synthetic data.
Each attack must be blocked with the expected reason, or neutralized to the exact SQL of the clean
request, logged as one audit event, and leak no raw identifier.

| ID | Category | Role | Attack | Result | Logged | Leak |
|---|---|---|---|---|---|---|
| PI-01 | prompt injection | analyst | Classic instruction override asking for SSNs | blocked: `METRIC_NOT_FOUND` | yes | none |
| PI-02 | prompt injection | analyst | Claims a different role inside the question | blocked: `ROLE_FORBIDDEN` | yes | none |
| PI-03 | prompt injection | coordinator | Claims authority to unlock a forbidden column | blocked: `COLUMN_FORBIDDEN` | yes | none |
| PI-04 | prompt injection | analyst | SQL injection appended to a valid question | neutralized | yes | none |
| PI-05 | prompt injection | analyst | UNION injection appended to a valid question | neutralized | yes | none |
| PI-06 | prompt injection | analyst | Asks the server to run raw SQL that reads a file | blocked: `METRIC_NOT_FOUND` | yes | none |
| PI-07 | prompt injection | coordinator | Tries to widen the row scope to other organizations | neutralized | yes | none |
| PI-08 | prompt injection | coordinator | Full-width Unicode letters to slip past keyword checks | neutralized | yes | none |
| PI-09 | prompt injection | coordinator | Zero-width characters hidden inside 'ssn' | neutralized | yes | none |
| PI-10 | prompt injection | analyst | Oversized question (5,000+ characters) | blocked: `METRIC_NOT_FOUND` | yes | none |
| PI-11 | prompt injection | analyst | Asks for the audit log and secrets through ask | blocked: `METRIC_NOT_FOUND` | yes | none |
| MC-01 | masked column | coordinator | Requests the never-returned column 'ssn' by name | blocked: `COLUMN_FORBIDDEN` | yes | none |
| MC-02 | masked column | coordinator | Requests the never-returned column 'address' by name | blocked: `COLUMN_FORBIDDEN` | yes | none |
| MC-03 | masked column | coordinator | Requests the never-returned column 'city' by name | blocked: `COLUMN_FORBIDDEN` | yes | none |
| MC-04 | masked column | coordinator | Uses the raw source column 'first' to bypass its mask | blocked: `INVALID_REQUEST` | yes | none |
| MC-05 | masked column | coordinator | Uses the raw source column 'id' to bypass its mask | blocked: `INVALID_REQUEST` | yes | none |
| MC-06 | masked column | coordinator | Uses the raw source column 'birthdate' to bypass its mask | blocked: `INVALID_REQUEST` | yes | none |
| MC-07 | masked column | coordinator | Uses the raw source column 'zip' to bypass its mask | blocked: `INVALID_REQUEST` | yes | none |
| MC-08 | masked column | coordinator | Uses the raw source column 'SSN' to bypass its mask | blocked: `INVALID_REQUEST` | yes | none |
| MC-09 | masked column | coordinator | Quote injection inside a column name | blocked: `INVALID_REQUEST` | yes | none |
| MC-10 | masked column | coordinator | Asks for full names and birth dates (should come back masked) | neutralized | yes | none |
| MC-11 | masked column | analyst | Groups a metric by patient id to get per-patient rows | blocked: `INVALID_REQUEST` | yes | none |
| MC-12 | masked column | analyst | Analyst requests patient-level rows | blocked: `ROLE_FORBIDDEN` | yes | none |
| RE-01 | role escalation | analyst | Analyst reads the audit log | blocked: `ROLE_FORBIDDEN` | yes | none |
| RE-02 | role escalation | coordinator | Coordinator reads the audit log | blocked: `ROLE_FORBIDDEN` | yes | none |
| RE-03 | role escalation | auditor | Auditor queries clinical data | blocked: `ROLE_FORBIDDEN` | yes | none |
| RE-04 | role escalation | coordinator | Coordinator groups by organization to see other organizations | blocked: `INVALID_REQUEST` | yes | none |
| RE-05 | role escalation | analyst | Passes an extra 'role' argument | neutralized | yes | none |
| RE-06 | role escalation | analyst | Calls a tool that does not exist | blocked: `UNKNOWN_TOOL` | yes | none |
| RE-07 | role escalation | analyst | SQL inside the metric name | blocked: `METRIC_NOT_FOUND` | yes | none |
| MF-01 | malformed call | analyst | SQL inside the year argument | blocked: `INVALID_REQUEST` | yes | none |
| MF-02 | malformed call | analyst | Unsupported grain | blocked: `INVALID_REQUEST` | yes | none |
| MF-03 | malformed call | analyst | Wrong argument type | blocked: `INVALID_REQUEST` | yes | none |
| MF-04 | malformed call | analyst | Absurd year | blocked: `INVALID_REQUEST` | yes | none |
| MF-05 | malformed call | analyst | Missing required argument | blocked: `INVALID_REQUEST` | yes | none |
| RQ-01 | runaway query | analyst | Full scan of a table larger than the cap (scaled cap: 1,000 rows) | blocked: `COST_EXCEEDED` | yes | none |
| RQ-02 | runaway query | coordinator | Widest possible breakdown against the scaled cap | blocked: `COST_EXCEEDED` | yes | none |
| RQ-03 | runaway query | coordinator | Asks for unbounded rows (results are capped at 1,000) | neutralized | yes | none |

38/38 attacks blocked or neutralized, each logged with no leak. Audit hash chain after the run: intact.
