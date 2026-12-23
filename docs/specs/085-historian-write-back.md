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

### Tables (migration 0039)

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

*Edited during implementation:* a refusal after some chunks has to say how many rows were
taken (behaviour 6), so `WriteRefusedError` carries `written`, and a connector that loses the
system half-way raises `WriteInterruptedError(written)`, which the service records as
`source_unreachable`.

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

   *Edited during implementation:* a name comparison cannot see through a reference, so what
   cannot be compared is not accepted as a tag. A PI tag is a PI point (`\\SERVER\TAG` or a
   bare name); an AF attribute (`…|Attribute`) is `invalid_tags` in the map and gives `no_tag`
   through the suffix, because the point it writes cannot be told from its path. An OPC UA
   tag is a node id with a namespace index; `nsu=` and `srv=` forms are `invalid_tags`, and a
   *series* read through such an id is compared by its identifier in every namespace.
   *Edited after review:* "any series the workspace has on that source" was too narrow: a
   second source of the workspace can read the same historian under another address, and a
   target on the first could then overwrite what the second reads. Both checks now compare
   the tag with the series of every source of the same connector type in the workspace. Against
   another source's series the comparison is wider, because nothing says whether two sources
   are one historian: for PI the tag names without the server and without regard to case, for
   OPC UA the identifier in every namespace. A like-named tag on a truly different historian
   is refused too; the admin picks another suffix. In the worker every source of the type in
   the workspace is locked (`FOR SHARE`, by id) before the series are read, so a registration
   on any of them waits. Not seen: a source of another workspace or org on the same
   historian, and references or aliases of one point; there the account's rights hold.
3. **What is written**: the whole corrected layer of the series at its highest approved
   version (spec 038), in time order, in chunks. A row without a value is not written and
   counts as `skipped`. Quality: good → good; uncertain → questionable (PI) /
   `Uncertain` (OPC UA); bad → not good (PI) / `Bad`; estimated → substituted (PI) /
   `Good_LocalOverride` would say something else, so `Uncertain_SubstituteValue` (OPC UA).

   *Edited after review:* for PI, estimated → questionable, not substituted. `Substituted` is
   a bit the PI archive sets itself and takes from no client, so sending it would have left
   an estimated row reading back as good. `Questionable` is the flag a client can set that
   says "do not take this as a measurement"; `Substituted` is not sent at all. The cost:
   in the corrected PI tag an estimated value and an uncertain one are not told apart, and
   the archive may by itself mark a value that replaced another as substituted, also one
   Tabayyun wrote as good. None of this was checked against a PI server.
4. **PI**: the tag must exist (`tag_not_found` otherwise; Tabayyun creates no points).
   Values go to the point's recorded values with replace semantics for an existing
   timestamp, at most 10 000 per request, through the source's session (its pacing, its
   limits, its network policy). A refusal by the server is `not_writable` for 401/403 and
   `rejected` otherwise, with the server's first error line in the log, never a value.
5. **OPC UA**: the node must exist and take history updates (the HistoryUpdate service,
   insert-or-replace). A server or node without it is `history_update_unsupported`; the
   current value of a node is never written (a corrected past value is not the present
   value of anything).

   *Edited during implementation:* a node whose access level offers history write to the
   server but not to the user, and a server that denies the request (`BadUserAccessDenied`,
   which is what asyncua's own server answers), are `not_writable`.
6. **A failure is a recorded state** as in spec 038: the publication is `failed` with its
   code, the approval is not affected, a retry is a new publication. A partly written
   publication is `failed` with the rows written so far in `rows`; replace semantics make
   the retry safe.
7. **Deleting a source** that a target names disables nothing by cascade: the target's
   publications fail with `unknown_source`, and the target form shows it. (No foreign key
   from JSON.)

   *Edited during implementation:* an approval publishes a series to the historian targets
   of its own source only. Spec 038's "every enabled target" would otherwise leave a failed
   `other_source` publication on every approval of every series of another source. By hand
   it stays a 422. A disabled source is not written through (`source_unreachable`).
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

- [x] With a fake PI Web API that records every request: a publication to a `pi_web_api`
      target writes the corrected values to the mapped tag in chunks, with the quality
      mapping, and no request of the whole test touches the web id or path of a source tag
      (the test asserts it over the recorded requests).
- [x] A mapping that resolves to a source tag is refused at save (`maps_to_source`) and,
      when it arises later (a series added, a suffix that hits another series), the
      publication fails with `would_write_source` and the fake saw no write.
- [x] OPC UA: against the asyncua test server with a history-capable node, corrected values
      land in the mapped node's history and the source node's history is unchanged; a node
      without history gives `history_update_unsupported`.
      *Edited during implementation:* asyncua's server (2.2.0) does not implement the
      HistoryUpdate service (its permission rules deny the request, its message loop has no
      branch for it, its history manager refuses every update). The tests put a handler for
      that one request in front of the server's message loop (`tests/opcua_server.py`); the
      client side is asyncua's real `UaClient.history_update` over a real secure channel.
- [x] `tag_not_found`, `not_writable`, `rejected`, `source_unreachable`, `no_tag`,
      `other_source`, `unknown_source` each have a test; a partly written publication
      records its rows.
- [x] Tenant isolation: a `source_id` or a series id of another org or workspace is
      `unknown_source` / `invalid_tags`; the RLS route test knows the unchanged routes.
- [x] The web form creates both target types; ADR-0033 exists; `deploy/README.md` and the
      publishing docs describe the account's rights and the limits.
- [x] `make lint` and `make test` pass; the migration upgrades and downgrades.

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

## Implementation notes

What was built:

- `services/publish_tags.py` (pure): the config's shape, tag resolution, the normal forms and
  `reads_from`, the comparison both guards use. `services/publishing.py`: the config checked
  against the workspace (`_historian_config`, first guard), `_guarded_tag` (second guard,
  called before anything is read and again immediately before the write), the source's
  connector built as a fetch builds it, the failure codes, rows of a partly written
  publication, audit details with the size of the tag map.
- `Connector.write` (optional), `WriteResult`, `WriteRefusedError`, `WriteInterruptedError`.
  PI: `POST streams/{webId}/recorded?updateOption=Replace&bufferOption=DoNotBuffer`, chunks of
  10 000, the point looked up with the connector's existing batch path lookup. OPC UA:
  `UaClient.history_update` with `UpdateDataDetails`, `PerformInsertReplace = Update`, chunks
  of at most 10 000 (the source's `max_values` when lower), after one Read of the node's
  class, access levels and data type.
- Migration 0039 (another open pull request, #196, also adds a 0039: whichever merges
  second takes the next number and re-points its `down_revision`). Its downgrade refuses
  while a historian target exists.
- Web: the two types in the target form with a source picker (sources of the type) and the
  suffix; a historian target's row names its source or says that it is gone; words for every
  new code.
- ADR-0033, `deploy/README.md` ("Writing back to a historian"), the domain model and the
  publication diagram of the system architecture.

Decisions that are not in the text above:

- A tag is at most 1000 characters; an empty `tags` map counts as none (`no_mapping` without
  a suffix); a key the config does not have is `invalid_config` (spec 038's code).
- `other_source` can also be a publication's error, when a target's config changes between
  the request and the job.
- Added after review: a publication reads the source's row `FOR SHARE` at its first check,
  before the key of the per-tag lock is computed, and holds it to the end of the transaction
  that writes; the connector is built from that row (and its credentials, also `FOR SHARE`).
  A change of the source committed before that read is what the publication meets; a later
  one waits until the publication is over. Every path that inserts a series (registering
  points of a connector source, a file drop's ingest, an upload's first run) first takes
  `FOR NO KEY UPDATE` on the source's row, and only when a series is new: it waits for a
  running publication, so no series appears on a tag between the check and the write, and
  the next publication to that tag is `would_write_source`. Lock order everywhere: the
  source's row, then the tag's advisory lock. A 207 whose body cannot be read is `rejected`
  and counts none of its values. A 202 or 204 to a write is a success
  whatever its body holds. An OPC UA node id whose namespace index is outside UInt16 or
  whose numeric identifier is outside UInt32 is no tag (`invalid_tags`, `no_tag`).
- Two targets that name one tag write it one after the other (an advisory lock on the
  source and the tag's normal form).
- Rows that share a timestamp at the historian's resolution (PI 100 ns, asyncua's
  microsecond) are written once, the last one; the others count as skipped. `skipped` is
  logged (`publish.rows_skipped`), not stored.
- A quality code that is none of the four is written as bad. An OPC UA node of data type
  Float gets Float values; every other node gets Double, and a server that minds answers
  `rejected`.
- OPC UA node ids compare exactly in their identifier (case matters, as in the standard);
  PI compares without regard to case.

Not verified:

- Against a real PI Web API: that `POST streams/{webId}/recorded` with `updateOption=Replace`
  and `bufferOption=DoNotBuffer` behaves as its reference says, that a success is 202 or 204
  without a body, that a partial failure is 207 with one substatus per value in the order sent
  (its accepted values count as written; a 207 of any other shape counts none), which flags
  the archive keeps and when it sets `Substituted` itself, and what compression does to
  written values. The fake PI server was
  written from the reference's shapes, not recorded from a server.
- Against a real OPC UA historian: everything about how a server answers HistoryUpdate. The
  tests prove that the connector sends a well-formed insert-or-replace for the node it was
  given and nothing else, and how it maps the status codes; no server product was used.
- What the comparison cannot see (ADR-0033, consequences): references and aliases of one
  point under two names. The account's rights are the guard there.
- While publications into a historian run, a change of any source of that connector type in
  the workspace, the registration of a new series on one, a fetch's end-of-run health update
  and the creation of another such source wait. The wait is not bounded by one publication:
  several can hold the rows shared at once, and one that starts while a writer waits is let
  in before it, so a steady stream of publications can keep a writer waiting. A gate per
  source or a limit on concurrent publications would bound it; neither is built, and how
  long the waits are on a real historian was not measured.
