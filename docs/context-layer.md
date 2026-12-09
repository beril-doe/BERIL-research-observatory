# The Context Layer

BERIL keeps an indexed, searchable context layer over every submitted project
and the central docs (`docs/pitfalls.md`, `discoveries.md`, `performance.md`,
`research_ideas.md`). Agents use it to answer "what's known about X", "has this
been done", and "has anyone hit this error before" without reading every
project by hand. Results are pointers: the project files stay authoritative.

You reach it through BERIL with your `beril login`. There is no separate
account or key.

## Getting started

```bash
beril login              # paste a personal access token from <BERIL URL>/account/tokens
beril context doctor     # OK, or what's wrong and how to fix it
```

## Searching

```bash
beril context find "core genome fitness"          # semantic search across all projects and docs
beril context pitfalls "spark OOM"                # has this gotcha been hit before?
beril context discoveries "pangenome"             # findings, stale duplicates suppressed
beril context grep "kbase_ke_pangenome" --docs    # exact text, in the central docs
beril context ls beril/docs                       # browse
beril context read <owner>/<project>/REPORT.md    # one project file, byte-exact
beril context submissions --since 2026-11-01T00:00:00Z   # which projects came in, and when
beril context find "carbon yield" --source wiki   # the wiki, through the same API
```

Every command takes `--json`. `beril context <command> --help` lists the
options. The `knowledge-context` skill is the agents' guide to using these well.

**Reading a file.** `read` returns one project file as the server holds it, and
verifies its sha256 against the digest BERIL reports before printing or
writing anything; a mismatch is an error, not a warning. Text prints to
stdout exactly as stored (no added newline); `--out PATH` writes the raw bytes
(the only way to read a figure); `--json` prints the envelope (`address`,
`path`, `size`, `sha256`, `content_type`, `encoding` of `utf-8` or `base64`,
`content`, `source` of `context` or `archive`, `modified_at`). Only these
project files are readable, and any other path is refused with 403:
`REPORT.md`, `README.md`, `beril.yaml`, `CORRECTIONS.md`, `REFUTATION_<n>.md`
and `figures/**`. Any logged-in user may read any public project.

**The submissions feed.** `submissions` lists complete submission records,
oldest first: `approved` rows from `/submit`, `seeded` rows from an admin
import of existing projects, `docs` rows for the central digests. Each row
names the submission `id`, project, owner, `revision` (the sha256 of the
submitted `REPORT.md`), `submitted_at`, `archive_path` and every archived
file with its sha256 and size; the table shows the first 12 hex digits of the
revision. Filter with `--since ISO`, `--kind approved,seeded,docs` and
`--limit N`. A page ends with `next_since` (stderr, or in the `--json`
output); pass it back as `--since` for the next page. This is the "what
changed since" feed the wiki builds from. `read --revision <sha256>` reads a
file as of one of these records.

**The wiki as a source.** `find`, `read` and `ls` take `--source wiki` to look
at the wiki instead of the context layer, through the same API and login.
Wiki addresses are `wiki/<collection>/<slug>[#section]` and print like any
other; `read wiki/<collection>/<slug> --source wiki` returns the page. Without
`--source` nothing changes.

**Addresses.** Results name each resource as `<owner>/<project>/<path>`, with
central docs under `beril/docs/`. Pass one back with `--address` (or as `ls`'s
argument) to look there. Otherwise, scope a search with these flags:

- `--project` — one of *your own* projects. Add `--all-owners` for a project
  whoever owns it.
- `--owner` — one person's projects.
- `--all-owners` — everyone's projects.
- `--path` — a path within the project.
- `--docs` — the central docs.

**Limits worth knowing.**
- `find` returns the best `--limit` results (10 by default, 200 at most). It
  notes on stderr when more ranked results lie past that, so an absence from
  `find` isn't an absence from the context layer; use `grep` to check.
- `grep` returns at most `--node-limit` matches (256 by default). It warns
  when it reaches that cap.
- `read` serves only the allowlisted files above; other project files
  (`RESEARCH_PLAN.md`, `memories/*`, ...) are searchable but not readable this
  way, so use `find --address ... --read-content` for them.
- `submissions` is one page per call. Keep passing `next_since` back until a
  page comes without one.
- When BERIL is unreachable, `beril context` fails and says so. There is no
  offline mode.

## Reading a file whole

`find`, `grep` and `ls` return pointers and fragments. To read one project
file exactly as it was submitted:

```
GET /api/context/read?address=<owner>/<project>/<path>[&revision=<sha256>]
```

`address` is the `<owner>/<project>/<path>` form every other read route
names a resource by. The response is JSON — `content`, `encoding` (`utf-8`,
or `base64` for a figure), `sha256`, `size`, `content_type`, `source`,
`modified_at`, `revision` — or, with `Accept: application/octet-stream`, the
raw bytes with `X-Content-SHA256`, `X-Content-Source`, `X-Content-Revision`
and (when known) `X-Content-Modified-At` headers. Every submission is of an
approved project, so reads are global; a file that does not exist is a 404.

**Readable files.** Only `REPORT.md`, `README.md`, `beril.yaml`,
`CORRECTIONS.md`, `REFUTATION_<n>.md` and anything under `figures/` can be
read whole (plus the central digests under `beril/docs/`); anything else is
a 403. This is deliberately narrower than what is ingested: it is the
contract the wiki builds from. Reviews, plans and memories stay reachable
through `find`, `grep` and `ls`.

**Byte-exactness.** The bytes are the ones the project submitted, always.
`source` says where they came from:

- `submission` — the submission store: the bytes `/submit` handed BERIL
  (below), byte-exact by construction. The newest complete submission
  answers, or the one `revision` names.
- `context` — the context store's copy, served only for a legacy project
  with no submission record, and only when it hashes to the `content_sha256`
  BERIL recorded at ingest (the store decomposes documents and reassembles
  them on read; that is not promised to round-trip).
- `archive` — the lakehouse copy (`BERIL_ARCHIVE_*`), for a legacy project
  whose store copy differs or was never ingested (figures). 502 if the
  archive is needed and unreachable.

A client that checks `sha256` can trust the bytes from any source.

## Submission records

`/submit` records every submission with BERIL after the lakehouse upload
succeeds — independently of the context-store mirror, which is best-effort
and may never run:

```
POST /api/context/submissions                       manifest.json + bundle.zip (multipart)
PUT  /api/context/submissions/{id}/files/{path}     one figure per request (body = bytes)
GET  /api/context/submissions/{id}                  status, stored flags, what is still missing
```

`manifest.json` is `{project, owner_orcid, revision, submitted_at,
archive_path, approval: {by, at, report_hash}, files: [{path, sha256,
size}]}` and lists **every** archived file, figures and data included.
`bundle.zip` carries the wiki's text files (`REPORT.md`, `README.md`,
`beril.yaml`, `CORRECTIONS.md`, `REFUTATION_<n>.md`) and `REVIEW.md`, which
is kept with the record for its approval but never served or listed in the
feed. BERIL checks each
bundled file against its manifest sha256, that `revision` and
`approval.report_hash` are the sha256 of `REPORT.md`, and that `approval.by`
and `owner_orcid` are the caller (403 otherwise). The bundle must carry
`beril.yaml`, and it must pass the same approval rule as the ingest gate
(below): this project, `status: complete`, approved by the caller, with
`report_hash` and `review_hash` matching the bundled `REPORT.md` and
`REVIEW.md` bytes (a hash the manifest only lists is not enough). As with the gate,
that ties each record to a named approver who is the caller; it is not proof
of review. The post is idempotent on
`(owner, project, revision)`: re-posting returns the existing record
(`created: false`) and stores whatever it still lacked. A re-post must carry
the manifest the revision was first recorded with; one that lists any file
with a different sha256 or size is refused with 409 (the revision names only
`REPORT.md`, so change the report to submit new files). The one exception is
`REVIEW.md` on an approved record that lacks it: a re-post that bundles it and
passes the approval check adds it. Figures the report
embeds (`![](figures/…)`, `<img src="figures/…">`) are PUT one per request,
hash-checked, owner only; the response's `missing` lists what is still
needed. A submission is `pending` until every readable text file and every
embedded figure is stored, then `complete`; an `approved` one also needs its
`REVIEW.md` stored, so one recorded without it never enters the feed
(migration `e4f5a6b7c8d9` retires any recorded before this rule; re-running
`/submit` on the same report re-posts with `REVIEW.md` and brings it back). Proxy body limits: 40 MiB on the
post, 64 MiB per figure (`nginx.conf`; the SPIN ingress needs the same
annotations). Bytes live in the submission store: a filesystem volume at
`BERIL_SUBMISSIONS_DIR` by default, or S3 when `BERIL_SUBMISSIONS_S3_*` is
set, laid out as `<owner>/<project>/<revision>/<path>`.

## The submissions feed

What was submitted, and when — the "changed since" feed the wiki curator
polls:

```
GET /api/context/submissions?after=<next_after>&kind=approved,seeded&limit=100
```

```json
{
  "submissions": [
    {
      "id": "…",
      "project": "alpha",
      "owner_orcid": "0000-0001-2345-6789",
      "address": "0000-0001-2345-6789/alpha",
      "revision": "<sha256 of REPORT.md>",
      "submitted_at": "2026-11-10T12:00:00+00:00",
      "kind": "approved",
      "archive_path": "s3a://cdm-lake/…/projects/alpha",
      "approval_by": "0000-0001-2345-6789",
      "approval_at": "2026-11-10T11:00:00+00:00",
      "files": [{"path": "REPORT.md", "sha256": "…", "size": 1234}]
    }
  ],
  "next_after": 42
}
```

One entry per **complete** submission, in the order they completed; each
stored file's `sha256` and `size` are what `read` serves byte-exact. Omit
`after` to start from the beginning; otherwise it is exclusive — pass back
the `next_after` you were given (an empty page echoes your own cursor).
`limit` is 100 by default, 1000 at most.

The cursor is the submission's place in the feed, given when it completes,
so nothing that completes later can fall behind a cursor already handed out.
That also means the feed is **not** ordered by `submitted_at`: a submission
whose figures arrived last completes after a newer one, and a project's
revisions can arrive out of order. Keep the entry with the newest
`submitted_at` per project.

`since=<iso8601>` (with `next_since`) is the old cursor, paging by
`submitted_at`. It still works for clients not yet on `after`, but can skip a
submission that completes after a later one; pass one cursor or the other.

**`kind`.** `approved` is a `/submit`: it passed the approval gate and the
record's own checks. `seeded` is an admin import
(`POST /api/admin/context/import_files`) of a repo project that predates
`/submit` — never gated, so a consumer that wants only reviewed work asks
for `kind=approved`. A seeded project's address is under its **repo
owner** (the ORCiD the repo importer assigned from `beril.yaml` or the
README's authors), where that owner's own later `/submit` also writes, so a
project never has two addresses; imports carry no figures, so a seeded
submission is complete at once and its figures come from the archive.
`docs` is the central digests (`discoveries.md`, `pitfalls.md`, …) recorded
by `POST /api/admin/context/import_docs` under owner `beril`, project `docs`;
it is off the default `kind` and must be asked for.

## The wiki as a second backend

`find`, `read` and `ls` take `source=context` (default) or `source=wiki`.
With `wiki`, BERIL answers from the wiki container's internal API (in-cluster
only, `BERIL_WIKI_INTERNAL_URL` / `_TOKEN`), never from OpenViking:

- `POST /api/context/find` `{"query": …, "source": "wiki", "path": "<collection>"}`
  → hits with `address` (`wiki/<collection>/<slug>`), `title`, `text`,
  `match_reason` (the heading) and `link` (the public page URL with the
  heading's anchor: `BERIL_WIKI_PUBLIC_URL` + `/<collection>/<slug>#<anchor>`),
  plus the site `artifact` the answer came from.
- `GET /api/context/read?address=wiki/<collection>/<slug>[#section]&source=wiki`
  → the page as a `ContextFile` (`source: wiki`) plus `artifact`, `title`,
  `link`, `sources`.
- `GET /api/context/ls?source=wiki&path=wiki/<collection>` → the entries.

Collections are `concepts`, `topics`, `conflicts`, `entities`, `summaries`,
`sources`, `findings`, `directions`, `data`; `authors` is never served. When
the wiki is unreachable the answer is a 503 with `detail: "wiki unavailable"`.

**Ask (chat wiki mode).** `POST /api/chat {"mode": "wiki"}` opens a session
on the admin-held `BERIL_WIKI_ASK_*` provider, model and key; turns need no
credentials. The agent has exactly two tools, `find` and `read` with
`source=wiki`, and the Ask rules as its system prompt (cite `[n]`, numbers
verbatim, `NO_ANSWER`, no confidence labels, open questions are untested,
under 220 words). A conversation's turns share one numbering: a follow-up's
`find` results continue after the numbers earlier turns handed out, and
those earlier numbers stay citable. Any `[n]` the reply cites that the
conversation never retrieved is dropped on the server before the reply is
stored or streamed; the `sources` that come back with the answer are this
turn's retrievals plus any earlier ones it cites (`/stream` sends them as one
`sources` frame after the answer text, before `turn_complete`). Before each turn BERIL reserves
`BERIL_WIKI_ASK_RESERVE_TOKENS_PER_TURN` (and its USD at the model's rates
in `chat_providers.yaml`) against the per-user daily token and USD caps, the
global monthly ones, and the per-conversation turn limit; the reservation is
settled to actual usage afterwards (`ask_spend`). The turn is also held to
its reservation: its reserved USD is the provider's `max_budget_usd`, so it
stops once it spends past it (checked after each model call, so it can pass
it by at most one call). The token caps rest on the reservation as an
estimate. A model without rates reserves no USD and has no budget. A turn
that ends without
reported usage (stream closed, connection dropped) is charged its whole
reservation, unless it failed before any model request could have been sent
(no provider, no key, no CLI to launch), which is charged nothing. A refused turn is a 429 whose `error` names
the cap and when it resets.

## How projects get in

A project enters the context layer when `/submit` approves it and archives it
to the lakehouse. After the archive succeeds, `/submit` does two independent
things, in this order, neither of which can fail the archive:

1. **The submission record** (`POST /api/context/submissions`). The upload tool
   posts a manifest of every archived file (path, sha256, size), the approval
   block, and the archive path, with a bundle of the wiki's text files
   (`REPORT.md`, `README.md`, `beril.yaml`, `CORRECTIONS.md`,
   `REFUTATION_*.md`) and `REVIEW.md` (BERIL checks the approval's
   `review_hash` against it and never serves it); then it uploads each figure the report embeds, one
   request each. BERIL verifies every byte against the manifest. The record is
   what `beril context submissions` lists and what `read` serves byte-exact,
   so it is the wiki's feed. It is idempotent on (owner, project, revision),
   where revision is the sha256 of `REPORT.md`. `/submit` reports it as
   `wiki_submission` (`ok`, `skipped` or `failed`, with the record `id`,
   `revision` and any `missing` paths) and copies that into the `beril.yaml`
   `submissions[]` entry.
2. **The context mirror** (`POST /api/context/ingest_files`), which indexes the
   curated files for `find`, `grep`, `pitfalls` and `discoveries`. It is
   skipped when BERIL is unreachable or you aren't logged in, and it can fail,
   without affecting the archive or the record. `/submit` reports it as
   `context_submission` (`ok`, `skipped` or `failed`).

A skipped or failed mirror never skips the record, and vice versa. To retry
either one (as the project's approver):

```bash
uv run knowledge/scripts/ingest_context.py --record --project <project_id>   # the record
uv run knowledge/scripts/ingest_context.py --project <project_id> --json     # the mirror
```

Both are safe to re-run: the record is idempotent, and the mirror sends files
that already landed nothing new. The record describes the archive, not your
checkout: the upload tool archives a staged snapshot of the project and builds
the record from that snapshot, then keeps it under `knowledge/state/` until
BERIL reports it complete. `--record` re-sends what was kept, so edits made
after archiving (including `/submit`'s own updates to `beril.yaml` and
`SUBMITTED.md`) are never sent. With nothing kept on this machine, `--record`
fails and asks you to re-run `/submit`. Editing files in your checkout changes
nothing in the context layer until the project is submitted again.

## What BERIL accepts

`/submit` mirrors a completed project into the context service through BERIL
(`ingest_context.py --project <id> --json`, which POSTs a zip and a manifest to
`POST /api/context/ingest_files`). BERIL checks every submission before it
touches the project or the context store, and refuses one that fails any check
with a 4xx response whose `detail` names the problem:

| Check | Refused with |
|---|---|
| `beril.yaml`, `REPORT.md` and `REVIEW.md` are in every submission (removal-only ones too) | 422 |
| `beril.yaml` has `status: complete` and a `project_id` naming the project being ingested | 422 |
| `approval.by` is the submitting user's ORCiD | 403 |
| `approval.report_hash` / `review_hash` match the carried `REPORT.md` / `REVIEW.md` | 422 |
| Only allowed files are added (below); `!remove` lines may name any path | 422 |
| Entries are stored or deflated, not encrypted, not symlinks, and stay inside the archive | 400 |
| Within the size limits (below) | 413 |
| `force` is used only by a BERIL admin | 403 |

**Allowed files** — exactly what the mirror stages: `README.md`,
`RESEARCH_PLAN.md`, `REPORT.md`, `REVIEW.md`, `references.md`, `FINDINGS.md`,
`EXECUTIVE_SUMMARY.md`, `FAILURE_ANALYSIS.md`, `DESIGN_NOTES.md`,
`CORRECTIONS.md`, `beril.yaml`, `memories/<name>.md`, `REFUTATION_<n>.md`, and
the generated `PROJECT_METADATA.md` and `CLAIMS_CONTEXT.md`.

**Archive format** — a zip whose entries are stored or deflated
(`zipfile.ZIP_DEFLATED`, which `ingest_context.py` writes). bzip2, LZMA and
other compression methods are refused, as are encrypted entries. Only the
members the manifest names are extracted. This only matters if you build an
archive yourself.

**Size limits** (server settings, defaults shown):

| Limit | Setting | Default |
|---|---|---|
| Upload size | `BERIL_CONTEXT_MAX_ARCHIVE_BYTES` | 32 MiB |
| Manifest size | `BERIL_CONTEXT_MAX_MANIFEST_BYTES` | 1 MiB |
| Manifest entries | `BERIL_CONTEXT_MAX_INGEST_FILES` | 50 |
| Any one file | `BERIL_CONTEXT_MAX_FILE_BYTES` | 50 MiB |
| Named files, expanded | `BERIL_CONTEXT_MAX_EXPANDED_BYTES` | 128 MiB |
| Entries in the whole archive, listed or not | `BERIL_CONTEXT_MAX_ARCHIVE_ENTRIES` | 1000 |

The proxy in front of BERIL accepts request bodies up to 40 MiB on this path.

Through `/submit`, a refusal is reported as `"failed"` in the upload tool's
`context_submission` JSON, with the server's `detail` in the reason; the
lakehouse archive has still succeeded. The usual cause is a report or review
edited after approval: re-run `/berdl-review` and `/submit`.

The approval check is a consistency check, not proof: it ties every ingest to
its approver and to the approved bytes, but the submitter supplies the
`beril.yaml` it checks.
