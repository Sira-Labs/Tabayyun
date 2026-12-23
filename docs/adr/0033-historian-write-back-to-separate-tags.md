# ADR-0033: Corrected data goes back to the historian into tags of its own, through the source's connection

- **Status:** Accepted
- **Date:** 2026-12-22
- **Deciders:** maintainers (standing decision on technical design)

## Context

ADR-0010 keeps raw data untouched and corrections as versioned layers; ADR-0019 makes a
publication a record per target and says publishing "goes to separate destinations and never
to the source". Spec 038 built two destinations inside Tabayyun's own reach (a folder, a
table) and left "PI/OPC write-back to a separate tag" for later. Metering and billing teams
read from the historian, not from a folder: a corrected series is useful to them when it is a
tag next to the measured one (`FI-101.CORR` beside `FI-101`).

Writing into an industrial historian is a different kind of act from writing a file. A value
written over a measured one cannot be told from it afterwards, the archive keeps no version
of what was there, and other systems act on what they read. The one property this decision
has to hold is therefore: **a tag a series is read from is never written**, whatever an admin
types, whatever is registered later, and whatever a bug elsewhere does.

## Decision

- **A historian target is a publish target on an existing source.** `publish_targets.type`
  takes `pi_web_api` and `opc_ua`; the config names a source of that type in the workspace.
  The write goes through that source's connector: its config, its stored credentials, the
  install's network policy, its pacing. There is no second connection, no second secret and
  no new address to allow. Only series of that source are published to it.
- **The tag comes from an explicit mapping, never from a default.** A suffix the admin typed
  (`FI-101` → `FI-101.CORR`; for OPC UA appended to the identifier of a string node id) or a
  map from series id to tag, where the map wins. A series the mapping gives no tag is not
  published (`no_tag`). Tabayyun never chooses a tag by itself and never creates one.
- **Three guards keep a source tag out of a write**, and the first two are code:
  1. *When the target is saved*, a mapped tag that is the external id of any series of the
     source, or names a point any series of another source of the same connector type in
     the workspace reads, is refused (`maps_to_source`).
  2. *In the worker, immediately before the write*, the resolved tag is compared again with
     the external ids of all series the workspace has on the source and on its other sources
     of that type, as they are then, the series' own included, and refused as
     `would_write_source`. This catches a suffix that lands on another series' tag and a
     series registered after the target was saved. The check holds until the write is over:
     from its first check the publication keeps every source of that type in the workspace
     locked (`FOR SHARE`, the rows in the order of their ids, after a shared advisory lock
     that the creation of a source of the type takes exclusively), and whatever inserts a
     series of a source takes a conflicting lock on that source's row first
     (`FOR NO KEY UPDATE`, the weakest that conflicts; foreign-key inserts are not blocked
     by it). A registration on any of them therefore waits for a running publication, and so
     does a change of such a source's config or `enabled`, of the publishing source's
     credentials, and a new source of the type. Every publication takes these locks in the
     same order (the advisory lock, the rows by id, then its tag's lock, then the
     credentials) and all but the tag's lock shared, so two publications cannot deadlock on
     them; a registration or a change holds one row and waits for nothing else.
  3. *The historian account's own rights*: the deployment gives it write access to the
     corrected tags only. This is the one guard that also holds against what the comparison
     cannot see (below), and it is the operator's.
- **Another source may be the same historian.** Two sources with different addresses can
  reach one archive, and nothing tells Tabayyun so. Against the series of other sources
  the comparison is therefore wider than within the source: a PI tag is the same point
  when the tag names match without the server and without regard to case; an OPC UA node
  when the identifiers match in any namespace (indexes are each server's own). This refuses
  a like-named tag on a historian that really is another one; the admin picks another
  suffix or tag.
- **Comparison is by a normal form**, so that two spellings of one point are one point: PI
  paths without regard to case, `\\SERVER\TAG` on the source's data server equal to the bare
  `TAG`; OPC UA node ids as `ns=<index>;<type>=<identifier>` with the default namespace
  written out. A tag that has no normal form is not written at all.
- **What cannot be compared is not a tag.** An AF attribute is a reference to a PI point, and
  which point it writes cannot be told from its path; a node id that names its namespace by
  URI (`nsu=`) or another server (`srv=`) cannot be compared by index. Neither is accepted as
  a tag to write. A *series* read through such an OPC UA id is compared by its identifier in
  every namespace, which refuses more than strictly needed.
- **The connector's `write` gets a tag and rows, nothing else.** It is an optional method of
  the connector interface (`supports("write")`); the service resolves and guards the tag and
  passes only that. No code path hands `write` the external id of a series.
- **PI: recorded values with replace.** `POST streams/{webId}/recorded` with
  `updateOption=Replace` and `bufferOption=DoNotBuffer`, at most 10 000 values a request.
  The point must exist. Not buffering means a refusal comes back with the request. Quality
  goes out in the two flags a client can set: uncertain and estimated as questionable, bad
  as not good. `Substituted` is not sent: the archive sets that bit itself, so in PI an
  estimate is not told apart from an uncertain value (OPC UA keeps them apart, as `Uncertain`
  and `UncertainSubstituteValue`).
- **OPC UA: the HistoryUpdate service only**, `UpdateDataDetails` with
  `PerformInsertReplace = Update` (insert, or replace at the timestamp). The node's access
  level must offer history write. The Write service is never called: a corrected past value
  is not the present value of a node.
- **The whole series, replaced, as every other target.** A publication is idempotent and its
  retry is safe; a partly written one is `failed` with the rows the historian took.
- **A failure is a recorded state** (ADR-0019): `no_tag`, `would_write_source`,
  `tag_not_found`, `not_writable`, `history_update_unsupported`, `rejected`,
  `source_unreachable`. The historian's own first error line goes to the log, never a value
  and never a credential.

```mermaid
flowchart TD
    S["Target saved"] --> G1{"mapped tag is a series'<br/>external id on the source?"}
    G1 -->|yes| R1["422 maps_to_source"]
    G1 -->|no| T["Target stored"]
    T --> P["Publication runs in the worker"]
    P --> M{"mapping gives the series a tag?"}
    M -->|no| F1["failed: no_tag"]
    M -->|yes| G2{"tag is any series' external id<br/>on the source, as they are now?"}
    G2 -->|yes| F2["failed: would_write_source<br/>nothing is sent"]
    G2 -->|no| W["connector.write(tag, rows)"]
    W --> G3{"historian account<br/>may write the tag?"}
    G3 -->|no| F3["failed: not_writable"]
    G3 -->|yes| D["published: rows, tag"]
```

## Alternatives considered

| Option | Pros | Cons | Why not |
|---|---|---|---|
| A separate connection and credentials for writing | the read account stays read-only | a second secret, a second network rule and a second place to get the address wrong; nothing stops both accounts from having the same rights | the account's rights are the operator's guard either way; documented instead |
| Write to the source tag with a "corrected" flag | the consumer reads one tag | destroys the measurement; no way back; contradicts ADR-0010 | the property this ADR exists for |
| A default suffix (`.CORR`) | less to configure | Tabayyun would pick a tag nobody named, on a system where a name can already mean something | explicit only |
| Create the corrected tag when it is missing | no step for the historian's admin | needs point-creation rights, point configuration (compression, security) Tabayyun does not know | the historian's admin creates it |
| Guard at save only | simpler worker | a series registered later, or a suffix that hits another series, would be written | the second guard is the one that sees the present |
| OPC UA through the Write service with a source timestamp | works on servers without HistoryUpdate | writes the node's present value; whether it reaches history is the server's choice | a past value is not the present value |
| Only the corrected windows instead of the whole series | fewer values written | a publication would depend on what was published before; a retry would not be whole | same reason as spec 038 |

## Consequences

- Migration 0039 replaces the type check of `publish_targets`; nothing else is stored anew
  (`config` is JSON, `publications.location` holds the tag). Its downgrade refuses while a
  historian target exists.
- An approval publishes a series to the historian targets of its own source only; a target
  on another source is not an attempt and leaves no failed publication.
- While publications into a historian run, everything that updates the row of *any* source
  of that connector type in the workspace waits: a change of such a source by an admin, the
  registration of a new series on it, the health and poll time a fetch of it writes when it
  ends, and the creation of another source of the type. Nothing waits for them in turn, so
  there is no deadlock, but there is no bound of "one publication" on the wait either:
  publications hold the rows shared, several can hold them at once (one waiting for
  another's tag lock, or writing other tags), and a publication that starts while a writer
  waits is let in before it, so a steady stream of publications can keep a writer waiting
  for as long as it lasts. A gate per source, or a limit on concurrent publications, would
  bound this; neither is built.
- A disabled source is not written through (`source_unreachable`): disabling a source means
  Tabayyun does not talk to it.
- Timestamps a later correction removed stay in the corrected tag from an earlier
  publication: replace does not delete. Recorded as open.
- The guards look at the workspace's sources of the target's connector type. A source of
  another workspace or another org that reads the same historian is not seen (tenants do
  not see each other's series), nor is a source of another connector type that reaches the
  same data.
- The guards compare names. They do not see an AF attribute that references a source point
  (not accepted as a tag, but a *source series* read through an attribute hides the point it
  reads), two PI Web API paths of one point on servers known by two names, or two OPC UA
  namespaces that hold one variable. The account's rights are what holds there, which is why
  the deployment guide asks for write access to the corrected tags only.
- Compression and exception settings of the corrected PI tag are the historian's: a tag with
  compression on may keep fewer values than were written. The guide says to turn it off.
- asyncua's own server has no HistoryUpdate service, so the OPC UA path is tested against a
  handler written for the tests in front of that server's message loop. It proves what the
  connector sends; how a production historian answers is not verified.
- Not built: creating points or nodes, deleting removed timestamps, writing only corrected
  windows, the tag map in the web, AF attributes as tags, S3 and external SQL targets.
