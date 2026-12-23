#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = [
#     "openviking==0.5.10",
#     "openviking_sdk==0.1.25",
#     "httpx",
#     "pyyaml",
#     "rich",
# ]
# ///
"""Ingest BERIL context into the knowledge layer.

Two modes, reaching the context store by **different routes**:

**Interactive** (default) — Rich progress output, non-zero exit on failure.
This is the human-facing mode: ``--all``, ``--changed``, ``--project``, ``--docs``.
It drives the OpenViking SDK directly (``observatory_context.openviking_client``)
against the credential ``ContextConfig`` resolves, which is why this script's
PEP-723 header still pins ``openviking``. Only these modes need it.

**Verdict** (``--json``, requires ``--project``) — the *best-effort mirror* used by
``tools/lakehouse_upload.py`` after a successful lakehouse archive, so the
knowledge layer sees the completed project.

The verdict path speaks **only to BERIL**, never to the context backend. It
uploads the staged project to BERIL's ``/api/context/ingest_files`` route with
the personal access token from ``beril login`` and polls the batch to
completion, so a user needs only a BERIL credential — the backend's address,
key, and task vocabulary stay on the server. Two gates must pass first:

  1. the user is logged in to BERIL (``~/.beril/auth.json``), and
  2. the BERIL webapp is reachable and accepts that token.

Both are proved together by an authenticated health call. If either fails we
skip — never fail — because the lakehouse archive, not the context index, is the
source of truth for "submitted".

**Scope note**: the mirror uploads files only. The ``knowledge/state/`` change
manifest is local to interactive runs, so the verdict path skips it; a mirrored
project's manifest entry stays whatever the last interactive
``--all``/``--changed`` run recorded. Re-run an interactive mode to reconcile
change tracking.

``--json`` prints a single line of JSON on stdout (always)::

    {"status": "ok"|"skipped"|"failed", "reason": "..."}

and **always exits 0** — it is advisory. The caller reads ``status``/``reason``
and surfaces a WARN on anything other than "ok"; it never treats a non-"ok"
mirror as a submission failure. Nothing else may be written to stdout in this
mode, since the caller parses the last stdout line.

**Record** (``--record --project <id>``) — re-send the *submission record*
(``observatory_context.beril_submit``) that ``tools/lakehouse_upload.py`` posts
after a successful archive and that the wiki feed is built from. It sends the
record the upload tool kept under ``knowledge/state/`` (built from the archived
snapshot), never a rehash of the checkout, which ``/submit`` edits after
archiving. Independent of the mirror: it needs only the BERIL login, is
idempotent on ``(owner, project, revision)``, and prints the same single-line
verdict shape plus ``id``, ``revision`` and ``missing``. Use it when the upload
tool reported ``wiki_submission`` as ``skipped`` or ``failed``.
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from rich.console import Console
from rich.panel import Panel

from beril_cli import auth_store
from beril_cli.context_client import ContextClient, ContextError
from observatory_context import beril_submit
from observatory_context.beril_ingest import (
    BerilIngestError,
    ingest_project_files,
)
from observatory_context.config import ContextConfig
from observatory_context.ingest import (
    ingest_all,
    ingest_changed,
    ingest_docs,
    ingest_project,
    resolve_project_dir,
)
from observatory_context.openviking_client import INGEST_TIMEOUT_SECONDS, create_client
from observatory_context.progress import RichIngestObserver
from observatory_context.selection import APPROVAL_GATED_MEMORIES, MEMORY_DIR_NAME
from observatory_context.staging import stage_project


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Ingest BERIL context into the knowledge layer"
    )
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--all", action="store_true", help="Ingest all selected projects and docs")
    mode.add_argument("--changed", action="store_true", help="Ingest changed selected sources")
    mode.add_argument("--project", help="Ingest one project ID")
    mode.add_argument("--docs", action="store_true", help="Ingest selected central docs")
    parser.add_argument(
        "--limit",
        type=int,
        default=None,
        help="Cap the number of projects ingested (only with --all or --changed); "
        "writes a partial manifest so unprocessed projects remain pending",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Best-effort mirror mode (requires --project): upload the staged "
        "project through BERIL's ingest route and poll it to completion, emit a "
        "single-line JSON verdict on stdout, and always exit 0. Used by "
        "tools/lakehouse_upload.py after a successful archive",
    )
    parser.add_argument(
        "--record",
        action="store_true",
        help="Re-send the submission record for --project (the wiki feed; "
        "idempotent). Prints a single-line JSON verdict and exits 0. Use after "
        "tools/lakehouse_upload.py reported wiki_submission skipped or failed",
    )
    parser.add_argument(
        "--remove",
        action="append",
        default=[],
        metavar="PATH",
        help="With --json: withdraw this project-relative file from the context "
        "layer (repeatable). Re-ingest never removes a file just because it is "
        "missing; this is the explicit way. Approval-gated memories absent from "
        "the project are withdrawn automatically",
    )
    return parser


# --- verdict mode (--json) --------------------------------------------------


def _emit(status: str, reason: str) -> int:
    """Print the single-line JSON verdict. Always exit 0 (advisory)."""
    print(json.dumps({"status": status, "reason": reason}))
    return 0


def _preflight() -> tuple[auth_store.AuthRecord | None, str]:
    """Check the gates. Return (record, reason); record is None on failure.

    One authenticated call to ``/api/context/health`` proves all three: an
    answer means the BERIL webapp is up and the stored token still
    authenticates, and its status says whether the context layer behind it
    can take the upload. No context-backend credential is involved — BERIL
    brokers that itself.
    """
    record = auth_store.load()
    if record is None:
        return None, (
            "not logged in to BERIL (no ~/.beril/auth.json); "
            "run `beril login` to enable the context-service submission"
        )
    try:
        with ContextClient(record.base_url, record.token, timeout=15.0) as client:
            status = client.health().get("status")
    except ContextError as exc:
        return None, f"BERIL context service health check failed: {exc}"
    if status != "ok":
        return None, "BERIL is up, but its context service is unavailable"
    return record, "context service available"


def _withdrawn_memories(staged: Path) -> list[str]:
    """Approval-gated memories the staged project does not carry."""
    return [
        f"{MEMORY_DIR_NAME}/{name}"
        for name in APPROVAL_GATED_MEMORIES
        if not (staged / MEMORY_DIR_NAME / name).is_file()
    ]


def run_mirror(project_id: str, extra_removals: tuple[str, ...] = ()) -> int:
    """Best-effort single-project mirror. Never raises; always returns 0.

    Stages the project the same way the interactive path does — so the
    generated ``PROJECT_METADATA.md`` and ``CLAIMS_CONTEXT.md`` are mirrored
    alongside the curated files — then uploads that tree to BERIL as a zip plus
    a manifest and polls the batch to a terminal state.

    A timed-out poll is reported as "skipped", not "failed": the files are
    queued server-side and may well land, so it is not an outcome worth
    marking the submission bad over.

    The server skips files whose content it already holds, so a re-submission
    of unchanged work sends nothing and reports "ok" — there is no batch to
    poll in that case.

    Re-ingest is add-only, so withdrawals are explicit. An approval-gated
    memory (``memories/discoveries.md``, ``memories/performance.md``) absent
    from the staged project is sent as a ``!remove``: ``/submit`` deletes it
    when the approved REPORT drops that section, and the context layer must
    follow. The server answers ``not_found`` for one it never held, so this is
    safe to send on every mirror. ``extra_removals`` are any further paths the
    caller asked to withdraw (``--remove``).
    """
    try:
        record, reason = _preflight()
    except Exception as exc:  # unexpected client/transport error
        return _emit("skipped", f"context-service preflight error: {exc}")
    if record is None:
        return _emit("skipped", reason)

    config = ContextConfig.from_env()
    try:
        project_dir = resolve_project_dir(config, project_id)
        staged = stage_project(project_dir, config.staging_dir)
        files = sorted(p for p in staged.rglob("*") if p.is_file())
        removals = _withdrawn_memories(staged) + list(extra_removals)
    except Exception as exc:
        return _emit("failed", f"could not stage {project_id} for submission: {exc}")

    # An empty staging tree means nothing was selected for ingest. Report it
    # rather than posting an empty archive — a silent no-op would look like a
    # successful mirror.
    if not files:
        return _emit("failed", f"{project_id} staged no files to submit")

    try:
        outcome = ingest_project_files(
            record.base_url,
            record.token,
            project=project_id,
            root=staged,
            files=files,
            removals=removals,
        )
    except BerilIngestError as exc:
        return _emit("failed", f"context-service submission failed: {exc}")
    except Exception as exc:
        return _emit("failed", f"context-service submission failed unexpectedly: {exc}")

    if outcome.ok:
        # "submitted" would be a lie when the server already had every file, so
        # a no-op mirror says so plainly. Both are "ok": the content is there.
        if outcome.batch_id is None:
            return _emit("ok", f"{project_id} already current — {outcome.summary()}")
        return _emit("ok", f"submitted {project_id} to context service ({outcome.summary()})")
    if outcome.timed_out:
        return _emit("skipped", f"{project_id} ingest still in progress — {outcome.summary()}")
    return _emit("failed", f"context-service submission failed: {outcome.summary()}")


# --- record mode (--record) -------------------------------------------------


def _emit_record(outcome: dict) -> int:
    print(json.dumps(outcome))
    return 0


def run_record(project_id: str) -> int:
    """Re-send the submission record. Never raises; always returns 0.

    Sends the record ``tools/lakehouse_upload.py`` kept when it archived the
    project — the archived files' hashes, the approval and archive path, and
    the bytes of the bundle and embedded figures, all from the uploaded
    snapshot — then the figures the server still lacks. The owner is the
    stored login's ORCiD. Dropped once the server reports it complete.
    """

    def verdict(status: str, reason: str) -> int:
        return _emit_record({"status": status, "reason": reason, "id": None,
                             "revision": None, "missing": []})

    record = auth_store.load()
    if record is None:
        return verdict("skipped", "not logged in to BERIL (no ~/.beril/auth.json); run `beril login`")
    state_dir = ContextConfig.from_env().state_dir
    try:
        pending = beril_submit.load_pending(state_dir, project_id)
    except Exception as exc:
        return verdict("failed", f"could not read the kept record for {project_id}: {exc}")
    if pending is None:
        return verdict(
            "failed",
            f"no submission record is kept for {project_id} on this machine (it is kept "
            "when tools/lakehouse_upload.py archives the project, until BERIL has it "
            "complete); re-run /submit to archive and record it",
        )
    try:
        approval = beril_submit.kept_approval(pending)
        if not approval.get("at"):
            beril_submit.drop_pending(state_dir, project_id)
            return verdict("skipped", "the archived beril.yaml has no approval block; only "
                           "approved projects are recorded")
        with beril_submit.client_for(record.base_url, record.token) as client:
            outcome = beril_submit.submit_pending(
                client, pending, owner_orcid=record.orcid_id, approval=approval
            )
        if outcome.status == "ok":
            beril_submit.drop_pending(state_dir, project_id)
    except Exception as exc:
        return verdict("failed", f"submission record failed unexpectedly: {exc}")
    return _emit_record(outcome.as_dict())


def main() -> None:
    parser = build_parser()
    args = parser.parse_args()
    if args.limit is not None:
        if not (args.all or args.changed):
            parser.error("--limit can only be used with --all or --changed")
        if args.limit < 1:
            parser.error("--limit must be a positive integer")
    if args.json and args.project is None:
        parser.error("--json requires --project")
    if args.remove and not args.json:
        parser.error("--remove can only be used with --json")
    if args.record and args.project is None:
        parser.error("--record requires --project")
    if args.record and args.json:
        parser.error("--record and --json are separate modes; run one at a time")

    if args.record:
        raise SystemExit(run_record(args.project))

    if args.json:
        # Verdict mode: gated, advisory, always exit 0. Resolve the project dir
        # here rather than via parser.error() so a bad ID becomes a JSON "skipped"
        # verdict instead of an argparse exit-2 the caller can't parse.
        try:
            resolve_project_dir(ContextConfig.from_env(), args.project)
        except (FileNotFoundError, ValueError) as exc:
            raise SystemExit(_emit("skipped", f"project not found: {exc}"))
        except Exception as exc:
            raise SystemExit(_emit("skipped", f"could not resolve project: {exc}"))
        raise SystemExit(run_mirror(args.project, tuple(args.remove)))

    config = ContextConfig.from_env()
    if args.project is not None:
        try:
            resolve_project_dir(config, args.project)
        except (FileNotFoundError, ValueError) as exc:
            parser.error(str(exc))

    console = Console()
    started = time.monotonic()
    client = create_client(config, timeout=INGEST_TIMEOUT_SECONDS)
    failed: dict[str, str] = {}
    try:
        with RichIngestObserver(console=console) as observer:
            if args.all:
                failed = ingest_all(config, client, observer=observer, limit=args.limit)
            elif args.changed:
                failed = ingest_changed(config, client, observer=observer, limit=args.limit)
            elif args.project is not None:
                failed = ingest_project(config, client, args.project, observer=observer)
            elif args.docs:
                failed = ingest_docs(config, client, observer=observer)
        elapsed = time.monotonic() - started
        is_healthy = bool(client.is_healthy()) if hasattr(client, "is_healthy") else True
        summary_style = "green" if is_healthy and not failed else "red"
        lines = [f"Ingest finished in {elapsed:0.1f}s — server healthy: {is_healthy}"]
        if failed:
            # Marked failed in the manifest, so `--changed` retries them.
            lines.append(f"{len(failed)} target(s) did not land; re-run with --changed to retry:")
            lines += [f"  {uri} — {reason}" for uri, reason in sorted(failed.items())]
        console.print(
            Panel.fit("\n".join(lines), title="Done", border_style=summary_style)
        )
    finally:
        close = getattr(client, "close", None)
        if close:
            close()
    if failed:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
