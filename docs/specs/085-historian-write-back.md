# Spec 085 — Write-back: publish targets on a PI or OPC UA source, to separate tags

Sprint 18, story S18-2. Depends on: spec 038 and ADR-0019 (publish targets and publications;
the source is never written), spec 019/020 (the PI Web API and OPC UA connectors, their
sessions, credentials and network rules), ADR-0033 (this spec's decision record). Packages:
`api/` (`connectors`, `services/publishing.py`, a migration), `web/` (the publish target
form), `docs/`, `deploy/README.md`.

## Goal

A workspace can name a PI or OPC UA source as a publish target. A publication then writes a
series' corrected layer into the historian, into a tag of its own that the target's mapping
names, through the source's connection. The tag a series was read from is never written: the
mapping cannot name it, the writer refuses it, and a test proves it.

## User story

As a metering lead, I approve a correction and the corrected interval values appear in
`FI-101.CORR` in our PI archive, where the billing extract reads them, while `FI-101` keeps
what the meter said.

## Interface

### Tables (migration 0040)

`publish_targets.type` also takes `pi_web_api` and `opc_ua`. Their `config`:

```json
{"source_id": "<uuid of a source of the same type in the workspace>",
 "suffix": ".CORR",
 "tags": {"<series id>": "<external id of the tag to write>"}}
```

- `source_id`: required. The target writes through this source and only series of this
  source can be published to it.
- `suffix`: optional, 1 to 64 characters, none of them a control character. The tag of a
  series is its external id with the suffix appended (for an OPC UA node id: appended to the
  identifier of a string node id, `ns=2;s=FI101` → `ns=2;s=FI101.CORR`; a numeric, GUID or
  opaque node id has no suffix form).
- `tags`: optional, at most 5 000 entries; an entry wins over the suffix.
- At least one of `suffix` and `tags`.

`publications.location` holds the tag that was written; `publications.error` gains the codes
below. No other column changes.

### Connector

```python
class Connector:
    async def write(self, tag: str, rows: pa.Table) -> WriteResult   # optional method
@dataclass(frozen=True)
class WriteResult: written: int; skipped: int
class WriteRefusedError(ConnectorError): code: str                  # tag_not_found, not_writable,
                                                                    # history_update_unsupported, rejected
```

`supports("write")` is true for `pi_web_api` and `opc_ua`.

### API

`POST`/`PATCH /api/publish-targets` take the two types; 422 codes: `unknown_source` (no such
source of that type in the workspace), `invalid_suffix`, `invalid_tags` (not a map of series
ids of the workspace to non-empty strings, or too many), `no_mapping` (neither suffix nor
tags), `maps_to_source` (a mapped tag is the external id of a series of that source).
`POST /api/series/{id}/publish` to such a target: 422 `other_source` when the series is not
of the target's source, `no_tag` when the mapping gives it none.

Publication errors: `no_tag`, `would_write_source`, `tag_not_found`, `not_writable`,
`history_update_unsupported`, `rejected`, `source_unreachable`, besides spec 038's.

Web: the publish target form offers the two types with a source picker and the suffix; the
per-series `tags` map is API-only in this spec.

## Behaviour

1. **Which tag.** For a series: `tags[series_id]` when present, else external id + suffix,
   else none (`no_tag`).
2. **Never the source.** A tag is refused, as `would_write_source`, when it equals the
   external id of any series the workspace has on that source, the series' own included.
   PI paths compare without regard to case and with `\\server\tag` and the bare tag name
   of the same server taken as the same point; OPC UA node ids compare in their normal form
   (`ns=…;s=…`, default namespace written out). The check runs when the target is saved
   (`maps_to_source` for the explicit map; a suffix cannot produce a source tag of the same
   series but can produce another series' tag, which is caught at publish time) and again,
   in the worker, immediately before the write, against the series as they are then. The
   connector's `write` is given only the tag the service resolved; no code path passes it an
   external id of a series.
3. **What is written**: the whole corrected layer of the series at its highest approved
   version (spec 038), in time order, in chunks. A row without a value is not written and
   counts as `skipped`. Quality: good → good; uncertain → questionable (PI) /
   `Uncertain` (OPC UA); bad → not good (PI) / `Bad`; estimated → substituted (PI) /
   `Good_LocalOverride` would say something else, so `Uncertain_SubstituteValue` (OPC UA).
4. **PI**: the tag must exist (`tag_not_found` otherwise; Tabayyun creates no points).
   Values go to the point's recorded values with replace semantics for an existing
   timestamp, at most 10 000 per request, through the source's session (its pacing, its
   limits, its network policy). A refusal by the server is `not_writable` for 401/403 and
   `rejected` otherwise, with the server's first error line in the log, never a value.
5. **OPC UA**: the node must exist and take history updates (the HistoryUpdate service,
   insert-or-replace). A server or node without it is `history_update_unsupported`; the
   current value of a node is never written (a corrected past value is not the present
   value of anything).
6. **A failure is a recorded state** as in spec 038: the publication is `failed` with its
   code, the approval is not affected, a retry is a new publication. A partly written
   publication is `failed` with the rows written so far in `rows`; replace semantics make
   the retry safe.
7. **Deleting a source** that a target names disables nothing by cascade: the target's
   publications fail with `unknown_source`, and the target form shows it. (No foreign key
   from JSON.)
8. Every target change is audited as in spec 038; the audit details hold the source id and
   the suffix, not the tags map (its size) .
9. `deploy/README.md` says what the historian account needs: write access to the corrected
   tags only, and that giving it none to the source tags is the second line of defence.

## Decisions (ADR-0033)

- **A target type per connector, writing through the source's connection**, not new
  credentials: the network policy, pacing and secrets of the source apply as they are.
- **The mapping is explicit** (a suffix the admin typed or a map), never a default: there is
  no situation in which Tabayyun picks a tag by itself.
- **Three guards against writing a source tag**: at save, before the write, and the account's
  own rights (documented). The first two are code and tested.
- **Whole series with replace**, as every other target: a publication is idempotent, and a
  reader of the corrected tag never sees a mix of versions for long. Timestamps a correction
  removed stay in the tag from an earlier publication; that is recorded as open.
- **OPC UA through HistoryUpdate only.** Many servers do not offer it; then the target does
  not work there and says so.

## Acceptance criteria

- [ ] With a fake PI Web API that records every request: a publication to a `pi_web_api`
      target writes the corrected values to the mapped tag in chunks, with the quality
      mapping, and no request of the whole test touches the web id or path of a source tag
      (the test asserts it over the recorded requests).
- [ ] A mapping that resolves to a source tag is refused at save (`maps_to_source`) and,
      when it arises later (a series added, a suffix that hits another series), the
      publication fails with `would_write_source` and the fake saw no write.
- [ ] OPC UA: against the asyncua test server with a history-capable node, corrected values
      land in the mapped node's history and the source node's history is unchanged; a node
      without history gives `history_update_unsupported`.
- [ ] `tag_not_found`, `not_writable`, `rejected`, `source_unreachable`, `no_tag`,
      `other_source`, `unknown_source` each have a test; a partly written publication
      records its rows.
- [ ] Tenant isolation: a `source_id` or a series id of another org or workspace is
      `unknown_source` / `invalid_tags`; the RLS route test knows the unchanged routes.
- [ ] The web form creates both target types; ADR-0033 exists; `deploy/README.md` and the
      publishing docs describe the account's rights and the limits.
- [ ] `make lint` and `make test` pass; the migration upgrades and downgrades.

## Test cases

Unit (`api/tests`): tag resolution and comparison (PI case and server forms, OPC UA node id
normal form, suffix on non-string node ids), config validation, quality mapping, chunking.

Database (`api/tests/db`): the acceptance cases with the fake PI server and the asyncua
fixture; isolation; the migration's two directions; audit details.

Web: the form's two types, validation messages for each 422 code, a failed publication's
code in words.

## Out of scope

- Creating PI points or OPC UA nodes; deleting timestamps a correction removed from the
  corrected tag (open in `TASKS.md`).
- Writing only the corrected windows; a schedule; RepairFlow publish steps to these targets
  beyond what spec 059 already does for any target.
- S3 and external SQL targets (spec 038's list).
- Editing the per-series `tags` map in the web.
