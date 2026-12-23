from __future__ import annotations

import os
import time
from pathlib import Path
from typing import Any

from openviking_cli.exceptions import (
    DeadlineExceededError,
    EmbeddingFailedError,
    InternalError,
    ProcessingError,
    ResourceExhaustedError,
    UnavailableError,
    VLMFailedError,
)
from .config import (
    DOCS_TARGET_URI,
    LEGACY_DOCS_TARGET_URI,
    PROJECTS_TARGET_URI,
    ContextConfig,
)
from .manifest import (
    Manifest,
    build_manifest,
    changed_targets,
    load_manifest,
    removed_targets,
    save_manifest,
)
from .progress import IngestObserver, NullObserver
from .selection import (
    docs_target_uri,
    iter_project_dirs,
    project_target_uri,
    select_central_docs,
    select_project_context_sources,
)
from .staging import stage_doc, stage_project


TRANSIENT_OV_ERRORS: tuple[type[Exception], ...] = (
    DeadlineExceededError,
    EmbeddingFailedError,
    InternalError,
    ProcessingError,
    ResourceExhaustedError,
    UnavailableError,
    VLMFailedError,
)

MANIFEST_FILENAME = "context_manifest.json"

# OpenViking's temp tier (`viking://temp/default/<MMDDHHMM>_<hash>`) collides
# under sustained back-to-back `add_resource` pressure, surfacing as
# "Directory not found" / corrupt-zip errors mid-finalize. Drain the queue
# every N projects so the server can flush temp before more pile up. The
# manifest is also checkpointed at each drain — only after `wait_processed`
# confirms the queue is idle, so a manifest entry means "fully processed by
# OV", not just "synchronously finalized".
#
# Default is 1 (slow-and-steady) to minimize CBORG/VLM rate-limit pressure;
# bump via OV_INGEST_DRAIN_EVERY when the backend is healthy and you want
# more throughput.
DRAIN_EVERY = max(1, int(os.environ.get("OV_INGEST_DRAIN_EVERY", "1")))

# Transient temp-tier errors usually clear after a brief settle. Retry the
# same upload a few times with linear backoff before giving up.
ADD_RESOURCE_RETRIES = 3
ADD_RESOURCE_BACKOFF_SECONDS = 5.0

# wait_processed only confirms OV's queues are idle — CBORG/OpenAI rate-limit
# windows are still ticking from the calls just made. CBORG's gemini-3-flash
# is 20 req/min, and a single project can fire 5-10 VLM calls during semantic
# extraction, so the pause needs to give the sliding window real time to
# refill. Tune via OV_INGEST_INTER_BATCH_PAUSE; bump to 30+ if 429s persist.
INTER_BATCH_PAUSE_SECONDS = float(os.environ.get("OV_INGEST_INTER_BATCH_PAUSE", "15"))


def ingest_all(
    config: ContextConfig,
    client: Any,
    *,
    observer: IngestObserver | None = None,
    limit: int | None = None,
) -> dict[str, str]:
    """Ingest every project (or the first ``limit``) and, without a limit,
    the central docs. Returns the targets that did not land, with why; their
    manifest entries are marked failed, so ``--changed`` retries them."""
    obs = observer or NullObserver()
    project_dirs = iter_project_dirs(config.projects_dir)
    selected = project_dirs[:limit] if limit else project_dirs
    docs = [] if limit else select_central_docs(config.repo_root)
    obs.start(total=len(selected) + len(docs))

    before = load_manifest(_manifest_path(config))
    new_manifest = _current_manifest(config)
    failed: dict[str, str] = {}

    pending: Submitted = {}
    for index, project_dir in enumerate(selected, start=1):
        target_uri = project_target_uri(project_dir.name)
        pending[target_uri] = _ingest_project_dir(config, client, project_dir)
        obs.advance(project_dir.name)
        if index % DRAIN_EVERY == 0 and index < len(selected):
            obs.wait_processed(client)
            batch_failed = _unlanded(client, pending, obs)
            failed.update(batch_failed)
            _checkpoint_manifest(config, new_manifest, set(pending) - set(batch_failed), batch_failed)
            pending.clear()
            if INTER_BATCH_PAUSE_SECONDS > 0:
                time.sleep(INTER_BATCH_PAUSE_SECONDS)

    doc_uris: set[str] = set()
    for doc_path in docs:
        doc_uri = docs_target_uri(doc_path)
        pending[doc_uri] = _ingest_doc(config, client, doc_path)
        doc_uris.add(doc_uri)
        obs.advance(f"docs/{doc_path.name}")

    if limit:
        ingested = {project_target_uri(p.name) for p in selected}
        manifest_to_save = _partial_manifest(
            load_manifest(_manifest_path(config)), new_manifest, ingested
        )
    else:
        manifest_to_save = new_manifest
    obs.wait_processed(client)
    failed.update(_unlanded(client, pending, obs))
    # Deletions wait until the uploads above are processed: a stale entry may
    # be the old copy of something just re-uploaded (a retired-root doc), and
    # uploads are not waited on individually, so removing first would leave a
    # window with neither copy searchable.
    held: set[str] = set()
    if not limit:
        held = _remove_stale(client, config, new_manifest, failed=failed, obs=obs)
    # The old docs root goes only once every doc has landed in the new one.
    if docs and not doc_uris & set(failed):
        _retire_legacy_docs(client)
    save_manifest(_manifest_path(config), _settle(before, manifest_to_save, failed, held))
    obs.done()
    return failed


def ingest_changed(
    config: ContextConfig,
    client: Any,
    *,
    observer: IngestObserver | None = None,
    limit: int | None = None,
) -> dict[str, str]:
    """Ingest what changed since the manifest and remove what was deleted.
    Returns the targets that did not land, with why (see ``ingest_all``)."""
    obs = observer or NullObserver()
    old_manifest = load_manifest(_manifest_path(config))
    new_manifest = _current_manifest(config)
    targets = changed_targets(old_manifest, new_manifest)
    removed = removed_targets(old_manifest, new_manifest)
    project_dirs = {path.name: path for path in iter_project_dirs(config.projects_dir)}
    docs = {
        docs_target_uri(path): path for path in select_central_docs(config.repo_root)
    }

    if limit:
        # Limit caps project ingests; skip docs and removals so a partial run
        # never persists half-finished reconciliation.
        targets = [t for t in targets if t.startswith(PROJECTS_TARGET_URI)][:limit]
        removed = []
        docs = {}

    ingested_uris: set[str] = set()
    obs.start(total=max(len(targets) + len(removed), 1))

    project_index = 0
    failed: dict[str, str] = {}
    pending: Submitted = {}
    for target_uri in targets:
        if target_uri.startswith(PROJECTS_TARGET_URI):
            project_id = target_uri.removeprefix(PROJECTS_TARGET_URI).strip("/")
            if project_id in project_dirs:
                pending[target_uri] = _ingest_project_dir(config, client, project_dirs[project_id])
                ingested_uris.add(target_uri)
                obs.advance(project_id)
                project_index += 1
                if project_index % DRAIN_EVERY == 0:
                    obs.wait_processed(client)
                    batch_failed = _unlanded(client, pending, obs)
                    failed.update(batch_failed)
                    _checkpoint_manifest(config, new_manifest, set(pending) - set(batch_failed), batch_failed)
                    pending.clear()
                    if INTER_BATCH_PAUSE_SECONDS > 0:
                        time.sleep(INTER_BATCH_PAUSE_SECONDS)
        elif target_uri in docs:
            pending[target_uri] = _ingest_doc(config, client, docs[target_uri])
            ingested_uris.add(target_uri)
            obs.advance(f"docs/{docs[target_uri].name}")

    # Removals wait until the uploads above are processed, as in ingest_all and
    # ingest_docs: a removal may be the old copy of something just uploaded —
    # on a machine whose manifest predates the house account, every retired-
    # root doc is a removal and its replacement a new target — and uploads are
    # not waited on individually, so removing first would leave neither copy
    # searchable for a while.
    if targets or removed:
        obs.wait_processed(client)
    failed.update(_unlanded(client, pending, obs))
    held = _held_back(removed, failed, obs)
    for target_uri in removed:
        if target_uri in held:
            continue
        _remove_resource(client, target_uri)
        ingested_uris.add(target_uri)
        obs.advance(f"removed: {target_uri}")
    if limit:
        manifest_to_save = _partial_manifest(old_manifest, new_manifest, ingested_uris)
    else:
        manifest_to_save = new_manifest
    save_manifest(_manifest_path(config), _settle(old_manifest, manifest_to_save, failed, held))
    obs.done()
    return failed


def ingest_project(
    config: ContextConfig,
    client: Any,
    project_id: str,
    *,
    observer: IngestObserver | None = None,
) -> dict[str, str]:
    return ingest_projects(config, client, [project_id], observer=observer)


def ingest_projects(
    config: ContextConfig,
    client: Any,
    project_ids: list[str],
    *,
    observer: IngestObserver | None = None,
) -> dict[str, str]:
    """Ingest the named projects. Returns the targets that did not land, with
    why; their manifest entries are marked failed, so ``--changed`` retries them."""
    obs = observer or NullObserver()
    project_dirs = [
        resolve_project_dir(config, project_id) for project_id in project_ids
    ]
    obs.start(total=len(project_dirs))
    pending: Submitted = {}
    for project_dir in project_dirs:
        pending[project_target_uri(project_dir.name)] = _ingest_project_dir(config, client, project_dir)
        obs.advance(project_dir.name)

    # Targeted ingest: only the listed project targets were touched, so update
    # only their manifest entries. Persisting the full manifest here would
    # falsely mark untouched projects/docs as current and make a later
    # `--changed` run skip their pending edits. Deletion reconciliation is left
    # to `--changed`/`--all`.
    touched = {project_target_uri(project_dir.name) for project_dir in project_dirs}
    new_manifest = _current_manifest(config)
    obs.wait_processed(client)
    failed = _unlanded(client, pending, obs)
    current = load_manifest(_manifest_path(config))
    manifest_to_save = _partial_manifest(current, new_manifest, touched)
    save_manifest(_manifest_path(config), _settle(current, manifest_to_save, failed))
    obs.done()
    return failed


def resolve_project_dir(config: ContextConfig, project_id: str) -> Path:
    if project_id in {"", ".", ".."} or "/" in project_id or "\\" in project_id:
        raise ValueError(f"Project ID must be a simple directory name: {project_id!r}")
    project_dir = config.projects_dir / project_id
    if not project_dir.is_dir():
        raise FileNotFoundError(f"Project does not exist: {project_id}")
    return project_dir


def ingest_docs(
    config: ContextConfig,
    client: Any,
    *,
    observer: IngestObserver | None = None,
) -> dict[str, str]:
    """Ingest the central docs and reconcile the docs namespace. Returns the
    docs that did not land, with why; their manifest entries are marked failed, so
    ``--changed`` retries them, and old-root copies are kept until their
    replacements have landed."""
    obs = observer or NullObserver()
    docs = select_central_docs(config.repo_root)
    obs.start(total=max(len(docs), 1))
    pending: Submitted = {}
    for doc_path in docs:
        pending[docs_target_uri(doc_path)] = _ingest_doc(config, client, doc_path)
        obs.advance(f"docs/{doc_path.name}")

    # Docs-only ingest reconciles the full docs namespace (ingest all + remove
    # stale docs) but must leave project manifest entries untouched — persisting
    # the full manifest would mask pending project edits from a later
    # `--changed`. Update only the DOCS-prefixed slice of the manifest.
    #
    # The retired pre-house-account root counts as part of the docs namespace:
    # its manifest entries are reconciled away like any stale doc, and the root
    # itself is deleted once the new copies are processed (see
    # ``_retire_legacy_docs``) — the cutover is "run --docs once", not a manual
    # cleanup.
    docs_prefixes = (DOCS_TARGET_URI, LEGACY_DOCS_TARGET_URI)
    old_manifest = load_manifest(_manifest_path(config))
    new_manifest = _current_manifest(config)
    # Deletions only after the new copies are processed, so a cutover never
    # leaves a doc missing from both roots — the same ordering as ingest_all.
    obs.wait_processed(client)
    failed = _unlanded(client, pending, obs)
    held = _remove_stale(client, config, new_manifest, prefix=docs_prefixes, failed=failed, obs=obs)
    if not failed:
        _retire_legacy_docs(client)
    touched = {
        uri
        for uri in set(old_manifest) | set(new_manifest)
        if uri.startswith(docs_prefixes)
    }
    manifest_to_save = _partial_manifest(old_manifest, new_manifest, touched)
    save_manifest(_manifest_path(config), _settle(old_manifest, manifest_to_save, failed, held))
    obs.done()
    return failed


def _retire_legacy_docs(client: Any) -> None:
    """Delete the pre-house-account docs root.

    Called only after the docs were written to the house account and the
    backend has processed them, so the docs are never missing from both roots.
    Unconditional rather than manifest-driven: the local manifest may never
    have recorded the old copies (another machine ingested them), and deleting
    a path that is already gone is not an error on the backend, so a repeat
    run is a no-op.
    """
    _remove_resource(client, LEGACY_DOCS_TARGET_URI)


def _remove_stale(
    client: Any,
    config: ContextConfig,
    new_manifest: dict[str, dict[str, str]],
    *,
    prefix: str | tuple[str, ...] | None = None,
    failed: dict[str, str] | None = None,
    obs: IngestObserver | None = None,
) -> set[str]:
    """Remove targets the manifest has and the sources no longer do. Returns
    the ones held back because their replacement is in ``failed``."""
    old_manifest = load_manifest(_manifest_path(config))
    stale = [
        uri for uri in removed_targets(old_manifest, new_manifest)
        if prefix is None or uri.startswith(prefix)
    ]
    held = _held_back(stale, failed or {}, obs or NullObserver())
    for target_uri in stale:
        if target_uri not in held:
            _remove_resource(client, target_uri)
    return held


def _partial_manifest(old: Manifest, new: Manifest, touched: set[str]) -> Manifest:
    merged = dict(old)
    for uri in touched:
        if uri in new:
            merged[uri] = new[uri]
        else:
            merged.pop(uri, None)
    return merged


def _current_manifest(config: ContextConfig) -> dict[str, dict[str, str]]:
    target_sources: dict[str, list[Path]] = {}
    for project_dir in iter_project_dirs(config.projects_dir):
        target_sources[project_target_uri(project_dir.name)] = (
            select_project_context_sources(project_dir)
        )
    for doc_path in select_central_docs(config.repo_root):
        target_sources[docs_target_uri(doc_path)] = [doc_path]
    return build_manifest(target_sources, config.repo_root)


def _ingest_project_dir(config: ContextConfig, client: Any, project_dir: Path) -> str | None:
    staged = stage_project(project_dir, config.staging_dir)
    return _add_resource(client, staged, project_target_uri(project_dir.name))


def _ingest_doc(config: ContextConfig, client: Any, doc_path: Path) -> str | None:
    staged = stage_doc(doc_path, config.staging_dir)
    return _add_resource(client, staged, docs_target_uri(doc_path))


def _add_resource(client: Any, path: Path, target_uri: str) -> str | None:
    """Submit ``path`` for ingestion at ``target_uri``, retrying transient errors.
    Returns the store's task id for the ingest (None if it gave none).

    No ``reason``: the store turns one into an LLM memory-extraction commit on
    a shared session (``__openviking_resource_reason__``), and those commits run
    strictly in order. A large ingest built a long chain that the queue spun on
    (dev, 2026-10-26: 2.1M requeues, ~46 completed) for memories BERIL never
    reads. Omitted, the store skips memory linking entirely (``empty_reason``).
    """
    for attempt in range(1, ADD_RESOURCE_RETRIES + 1):
        try:
            submitted = client.add_resource(path=str(path), to=target_uri, wait=False)
            # The store's task for this ingest, checked once the queue drains.
            return submitted.get("task_id") if isinstance(submitted, dict) else None
        except TRANSIENT_OV_ERRORS:
            if attempt == ADD_RESOURCE_RETRIES:
                raise
            time.sleep(ADD_RESOURCE_BACKOFF_SECONDS * attempt)


# Targets submitted in one batch: target URI → the store's task id, or None
# when the store gave none to check.
Submitted = dict[str, "str | None"]


def _unlanded(client: Any, submitted: Submitted, obs: IngestObserver) -> dict[str, str]:
    """Of targets submitted and then drained, those that did not land, with why.

    ``wait_processed`` only says the queues are idle; whether each ingest
    worked is on its task. A completed task can still have ingested only part
    of a directory (0.5.5+: result ``status: "partial"``, with the files that
    failed to parse), so the result is read too. A target with no task id is
    unconfirmed, so not landed: the store returns one for every queued
    ingest. Each failure is also noted on ``obs``.
    """
    failed: dict[str, str] = {}
    for target_uri, task_id in submitted.items():
        if not task_id:
            failed[target_uri] = "the store returned no task to check"
            continue
        try:
            task = client.get_task(task_id)
        except Exception as exc:  # noqa: BLE001 — unconfirmed is not landed
            failed[target_uri] = f"could not check task {task_id}: {exc}"
            continue
        reason = _task_failure(task)
        if reason is not None:
            failed[target_uri] = reason
    for target_uri, reason in failed.items():
        obs.note(f"Not ingested: {target_uri} — {reason}")
    return failed


def _task_failure(task: dict | None) -> str | None:
    """Why a drained ingest task did not land, or None if it did."""
    if not task:
        return "the store has no record of its task"
    status = str(task.get("status") or "").lower()
    if status in {"failed", "cancelled"}:
        return str(task.get("error") or f"task {status}")
    if status != "completed":
        return f"task still {status or 'unknown'} after the queue drained"
    result = task.get("result") or {}
    if result.get("status") == "partial" or result.get("import_complete") is False:
        files = [
            str(item.get("path") or "?")
            for item in result.get("failed_files") or []
            if isinstance(item, dict)
        ]
        shown = ", ".join(files[:5]) + (f", … {len(files) - 5} more" if len(files) > 5 else "")
        return f"only partly ingested; {len(files)} file(s) failed to parse: {shown or 'unknown'}"
    return None


# The manifest entry of a target whose ingest did not land. Real entries are
# keyed by repo-relative file paths, so this never equals one.
FAILED_INGEST_MARKER = "!ingest-failed"


def _settle(
    before: Manifest,
    manifest: Manifest,
    failed: dict[str, str],
    held: set[str] = frozenset(),
) -> Manifest:
    """``manifest`` as it may be saved after a run.

    A failed target's entry becomes ``{FAILED_INGEST_MARKER: reason}``. Not
    its previous entry: the store may now hold the partial copy, and if the
    sources are unchanged since the last good ingest, that entry would make
    ``--changed`` skip it for good. Not no entry either: the store may hold
    content for it, and a target the manifest does not know is never removed
    if its sources go. The marker matches no real entry, so ``--changed``
    retries it, and it is still a known target, so a deletion removes it. A
    ``held`` target (an old copy kept because its replacement did not land)
    keeps its entry from ``before``, so a later run still removes it.
    """
    merged = dict(manifest)
    for uri, reason in failed.items():
        merged[uri] = {FAILED_INGEST_MARKER: reason}
    for uri in held:
        if uri in before:
            merged[uri] = before[uri]
    return merged


def _replacement(target_uri: str) -> str | None:
    """The target that replaces ``target_uri``, if it is one of the retired
    docs root's copies: the same doc under the house account's root."""
    if target_uri.startswith(LEGACY_DOCS_TARGET_URI):
        return DOCS_TARGET_URI + target_uri.removeprefix(LEGACY_DOCS_TARGET_URI)
    return None


def _held_back(removed: list[str] | set[str], failed: dict[str, str], obs: IngestObserver) -> set[str]:
    """Of the targets due for removal, those to keep: an old copy whose
    replacement did not land may be the only searchable one."""
    held = {uri for uri in removed if _replacement(uri) in failed}
    for uri in sorted(held):
        obs.note(f"Kept {uri}: its replacement {_replacement(uri)} did not land")
    return held


def _checkpoint_manifest(
    config: ContextConfig,
    new_manifest: Manifest,
    touched: set[str],
    failed: dict[str, str] | None = None,
) -> None:
    if not touched and not failed:
        return
    current = load_manifest(_manifest_path(config))
    save_manifest(
        _manifest_path(config),
        _settle(current, _partial_manifest(current, new_manifest, touched), failed or {}),
    )


def _remove_resource(client: Any, target_uri: str) -> None:
    client.rm(target_uri, recursive=True)


def _manifest_path(config: ContextConfig) -> Path:
    return config.state_dir / MANIFEST_FILENAME
