import asyncio
import fnmatch
import hashlib
import logging
import re
import tempfile
from datetime import datetime
from pathlib import Path

import httpx
from openviking_sdk.errors import ConflictError as SdkConflictError
from openviking_sdk.errors import NotFoundError as SdkNotFoundError
from openviking_sdk.errors import OpenVikingError as SdkOpenVikingError
from openviking_sdk.errors import UnauthenticatedError as SdkUnauthenticatedError
from sqlalchemy.ext.asyncio import AsyncSession

from app.clients.openviking import (
    OpenVikingClient,
    OpenVikingError,
    ov_health,
    regenerate_ov_user_key,
    register_ov_user,
)
from app.config import Settings, get_settings
from app.crypto import (
    CredentialEncryptionError,
    InvalidEncryptionKeyError,
    decrypt_secret,
    encrypt_secret,
    validate_key,
)
from app.db.crud import (
    get_ov_credential,
    upsert_ov_credential,
    users_without_ov_credential,
)
from app.db.models import BerilUser

from .addresses import USERS_TARGET_URI
from .base import (
    DEFAULT_GREP_NODE_LIMIT,
    DEFAULT_LS_NODE_LIMIT,
    FILE_SOURCE_ARCHIVE,
    FILE_SOURCE_CONTEXT,
    INGEST_COMPLETED,
    INGEST_EXPIRED,
    INGEST_FAILED,
    INGEST_PROCESSING,
    INGEST_QUEUED,
    INGEST_REMOVED,
    INGEST_UNKNOWN,
    MAX_FIND_NODE_LIMIT,
    MAX_MEMORY_DOCUMENTS,
    ContextFile,
    ContextIngestFile,
    ContextIngestResults,
    ContextManager,
    ContextQuery,
    ContextQueryResults,
    IngestResult,
    QueryResult,
)

logger = logging.getLogger(__name__)

# Expected per-file ingest failures: anything the OV SDK raises, the disk spill
# failing, or the transport dropping. Deliberately not bare Exception — a bug in
# our own code should surface, not be reported as a rejected file.
INGEST_FAILURES: tuple[type[Exception], ...] = (
    SdkOpenVikingError,
    OSError,
    httpx.HTTPError,
    # An unsafe path caught at the spill — recorded against the file rather
    # than raised, so one bad name cannot abort the batch.
    ValueError,
)

# Expected read-path failures: the backend rejecting a query, or the transport
# dropping. Named here rather than in the routes so the backend's exception
# types stay inside this module — a route catching SdkOpenVikingError would put
# the store's name back in the layer that exists to hide it. Deliberately not
# bare Exception: a bug in our own mapping code should surface as a 500.
QUERY_FAILURES: tuple[type[Exception], ...] = (
    SdkOpenVikingError,
    OpenVikingError,
    httpx.HTTPError,
)

# OpenViking's six task states collapsed onto BERIL's four. "cancelling" is
# reported as processing because BERIL exposes no cancel, and "cancelled" as
# failed because the file did not land either way.
_OV_STATUS_MAP = {
    "pending": INGEST_QUEUED,
    "running": INGEST_PROCESSING,
    "cancelling": INGEST_PROCESSING,
    "completed": INGEST_COMPLETED,
    "failed": INGEST_FAILED,
    "cancelled": INGEST_FAILED,
}


# The backend's own shape for a grep that matched nothing (verified against
# server 0.4.22). Returned, rather than invented, when there is nowhere to
# search, so a consumer sees one shape whether or not the backend was asked.
# The most fragments a by-protocol semantic search asks the backend for.
# Bounded so a broad query cannot walk the corpus; the backend's find has no
# offset, so this is also the furthest a search can see.
FIND_CANDIDATE_WINDOW = 100
# How much wider than ``limit`` a semantic search's node budget is. Nodes
# collapse into fewer results (200 nodes came back as 166 locally), so a
# budget of exactly ``limit`` would fall short of it; the extra also shows
# whether more results lie past ``limit``.
FIND_NODE_OVERFETCH = 2

_EMPTY_GREP: dict = {"matches": [], "count": 0, "match_count": 0, "files_scanned": 0}

# The house account: central docs (pitfalls, discoveries, performance,
# research_ideas) have no owner, so they live under a reserved name in the same
# per-user tree rather than needing an ownerless special case in every read.
#
# Reserved, not merely conventional: ``BerilUser.orcid_id`` is an unvalidated
# String(64), so without this guard a row carrying orcid_id="beril" would own
# the shared central docs and be able to rewrite them. Distinct from
# ``settings.ov_account_id`` (also "beril"), which appears in a different part
# of the URI — the admin path, not a namespace segment.
HOUSE_ACCOUNT_ID = "beril"


async def context_health() -> bool:
    """Whether the store answers its health check and reports itself healthy.

    A store can answer 200 and still declare itself unhealthy in the body;
    that reads as unhealthy here, by the same rule as
    ``observatory_context.openviking_client.diagnose``. Any failure is logged
    here and reported only as ``False`` — callers never see the store's own
    error.
    """
    try:
        body = await ov_health()
    # ValueError: the store answered 200 with a body that is not JSON.
    except (OpenVikingError, ValueError) as exc:
        logger.warning("Context store health check failed: %s", exc)
        return False
    if (
        not isinstance(body, dict)
        or body.get("healthy") is False
        or body.get("status") == "error"
    ):
        logger.warning("Context store reports itself unhealthy: %r", body)
        return False
    return True


def parse_status_tables(text: str) -> dict[str, list[dict]]:
    """The store's status text as data: each ASCII table becomes rows.

    The store reports queue and model state as text tables (``+---+`` rules,
    ``| a | b |`` rows). Each table becomes a list of ``{column: value}`` rows,
    keyed by the line of text just above it (``"VLM Models:"`` →
    ``"vlm_models"``), or ``"table"`` when nothing names it. Column names are
    lower-cased with underscores; whole numbers become ints. Anything that is
    not a table is ignored.
    """
    tables: dict[str, list[dict]] = {}
    title = "table"
    header: list[str] | None = None
    rows: list[dict] = []

    def close() -> None:
        nonlocal header, rows
        if header is not None:
            name, n = title, 2
            while name in tables:
                name, n = f"{title}_{n}", n + 1
            tables[name] = rows
        header, rows = None, []

    for raw in text.splitlines():
        line = raw.strip()
        if line.startswith("+"):
            continue
        if line.startswith("|"):
            cells = [c.strip() for c in line.strip("|").split("|")]
            if header is None:
                header = [re.sub(r"\W+", "_", c.lower()).strip("_") for c in cells]
            else:
                rows.append({
                    k: int(v) if v.isdigit() else v for k, v in zip(header, cells)
                })
            continue
        close()
        if line:
            title = re.sub(r"\W+", "_", line.rstrip(":").lower()).strip("_") or "table"
    close()
    return tables


class ReservedNamespaceError(ValueError):
    """Raised when a user's identity would claim the house namespace."""


def context_slugify(name: str) -> str:
    """Normalize a project name into a url-safe, underscore-separated slug.

    Distinct from ``routes.data._slugify``, which hyphenates for web URLs.
    The context namespace uses underscores to match the on-disk ``projects/``
    layout. An already-valid slug passes through unchanged. Returns ``""`` when
    nothing usable survives, which callers must reject.
    """
    slug = re.sub(r"[^\w\s-]", "", name.strip().lower())
    slug = re.sub(r"[\s-]+", "_", slug)
    return slug.strip("_")


def user_target_root(orcid_id: str, project_slug: str) -> str:
    """The ingest root for one user's project.

    Keyed on ORCiD rather than project slug alone so two users' identically
    named projects never share a namespace.

    Refuses the house account: a user whose ORCiD is the reserved name would
    otherwise be able to write the shared central docs. Checked here rather
    than only at user creation so an already-stored row cannot reach it.
    """
    if orcid_id == HOUSE_ACCOUNT_ID:
        raise ReservedNamespaceError(
            f"{HOUSE_ACCOUNT_ID!r} is reserved for BERIL's own central docs."
        )
    return f"{USERS_TARGET_URI}{orcid_id}/{project_slug}"


def user_namespace_root(orcid_id: str) -> str:
    """Everything one user has ingested, across all their projects."""
    return f"{USERS_TARGET_URI}{orcid_id}"


def corpus_root() -> str:
    """Every owner's namespace — the root of readable content.

    Reads span this; writes never do. A submitted project is owned by one user
    but readable by all, so the read boundary is the tree root while the write
    boundary stays the owner's ORCiD.
    """
    return USERS_TARGET_URI.rstrip("/")


def listing_uri(
    owner_id: str | None = None,
    project_slug: str | None = None,
    relative_path: str | None = None,
) -> str:
    """Resolve a read target within the corpus.

    Reads are global: a submitted project is owned by one user and readable by
    everyone, like a public repository. ``owner_id`` therefore narrows the
    target rather than authorizing it — omit it to span every owner.

    The boundary is the corpus root, not the owner: a relative path may not
    climb out of ``resources/users/`` into the wider resource tree. Traversal
    is rejected rather than normalized, so ``..`` cannot be used to probe
    outside the corpus.

    This is the asymmetric half of the model. The *write* path
    (``user_target_root``) stays pinned to the authenticated ORCiD; only reads
    are unscoped. Callers must not route a write through here.

    Raises ``ValueError`` on traversal, or on a ``project_slug`` or
    ``relative_path`` given without an owner to hang it on — a project name
    alone does not identify a resource when every owner may have one.
    """
    if (project_slug or relative_path) and not owner_id:
        raise ValueError("A project or path requires an owner.")

    root = corpus_root()
    if not owner_id:
        return root
    # The owner segment is itself untrusted when it comes from a caller
    # (``?owner=``), so it goes through the same traversal check as the path.
    segments = [owner_id]
    if project_slug:
        segments.append(project_slug)
    if relative_path:
        segments.append(relative_path)
    return target_uri(root, "/".join(segments))


def target_uri(target_root: str, relative_path: str) -> str:
    """Join an ingest root and a sanitized relative path into a target URI.

    The relative path is sanitized upstream; the traversal check here is
    defense in depth, since a ``..`` segment reaching OpenViking would write
    outside the user's namespace.
    """
    segments = [s for s in relative_path.replace("\\", "/").split("/") if s]
    if not segments or any(s in {".", ".."} for s in segments):
        raise ValueError(f"Unsafe relative path: {relative_path!r}")
    return f"{target_root.rstrip('/')}/{'/'.join(segments)}"


# The backend decomposes each document into a tree, turning section headings
# into path segments and appending a content hash, so one source file yields
# many nodes. It also synthesizes two kinds of node that are structure rather
# than content:
#
#   .overview.md — a directory stub, usually "[Directory overview is not
#                  generated]"
#   .abstract.md — a generated summary that restates its parent
#
# Both match a semantic query readily and neither is a pitfall, so they are
# dropped before results reach a caller.
_SYNTHETIC_NODES = (".overview.md", ".abstract.md")


def is_synthetic_node(uri: str) -> bool:
    """True when ``uri`` is a backend-generated stub rather than content."""
    return uri.rsplit("/", 1)[-1] in _SYNTHETIC_NODES


def source_document(uri: str, corpus_root: str) -> str:
    """The source document a fragment came from.

    The two halves of the corpus nest differently, so this cannot key on one
    rule:

    * a project memory is a file, and its fragments hang below it —
      ``…/<project>/memories/pitfalls.md/<chunk>.md``, so the first ``.md``
      segment is the document;
    * a central doc is decomposed under its *slug directory* —
      ``…/beril/docs/<slug>/<slug>/<Section>/<chunk>.md``, where every segment
      including the leaf ends in ``.md``, so the first-``.md`` rule would
      return the fragment itself and collapse nothing.

    Central docs are therefore cut at the slug directory, which is the unit a
    caller reads and cites. Returns ``uri`` unchanged when neither shape
    matches — better to report the node than to guess at a grouping.
    """
    if not uri.startswith(corpus_root):
        return uri
    segments = uri[len(corpus_root):].strip("/").split("/")

    def _join(count: int) -> str:
        return f"{corpus_root.rstrip('/')}/{'/'.join(segments[:count])}"

    # Central doc: <owner>/docs/<slug>/…
    if len(segments) >= 3 and segments[0] == HOUSE_ACCOUNT_ID and segments[1] == "docs":
        return _join(3)

    # Project memory: the first .md segment is the file itself.
    for index, segment in enumerate(segments):
        if segment.endswith(".md"):
            return _join(index + 1)
    return uri


def _glob_match(relative: str, pattern: str) -> bool:
    """Shell-style match, segment by segment, like the backend's glob.

    ``fnmatch`` alone lets ``*`` cross ``/``, so ``*/*/memories/pitfalls.md``
    would also match a file nested deeper; matching per segment keeps it to
    exactly the shape the pattern names.
    """
    parts, wanted = relative.split("/"), pattern.split("/")
    return len(parts) == len(wanted) and all(
        fnmatch.fnmatchcase(part, want) for part, want in zip(parts, wanted, strict=True)
    )


def _grep_nodes(payload: dict) -> list[dict]:
    """Normalize a grep payload onto the same node shape ``find`` produces.

    Grep returns ``{"matches": [{"line", "uri", "content"}]}`` and carries no
    relevance score, so every match scores 1.0 — an exact hit is an exact hit,
    and ranking them against each other would invent a judgement the backend
    did not make. Ordering then falls to match count, which ``_collapse_``
    ``fragments`` applies.
    """
    return [
        {
            "uri": match.get("uri") or "",
            "score": 1.0,
            "text": (match.get("content") or "").strip(),
        }
        for match in (payload.get("matches") or [])
    ]


def _collapse_fragments(nodes: list[dict], *, limit: int) -> list[dict]:
    """Group fragment nodes by source document, best score first.

    One document yields many fragments, so returning nodes directly floods a
    caller with pieces of the same file. A document's score is its best
    fragment's: a strong match anywhere in a pitfall entry makes that entry
    worth reading, and averaging would bury a precise hit inside a long doc.

    Synthetic nodes are dropped first — they match readily and say nothing.
    """
    corpus = USERS_TARGET_URI
    documents: dict[str, dict] = {}
    for node in nodes:
        uri = node.get("uri") or ""
        if not uri or is_synthetic_node(uri):
            continue
        doc_uri = source_document(uri, corpus)
        entry = documents.setdefault(
            doc_uri,
            {"uri": doc_uri, "score": 0.0, "excerpts": [], "fragment_uris": []},
        )
        entry["score"] = max(entry["score"], float(node.get("score") or 0.0))
        entry["fragment_uris"].append(uri)
        text = (node.get("text") or "").strip()
        # Keep a few excerpts, not every fragment: enough to judge relevance
        # without returning the document twice over.
        if text and len(entry["excerpts"]) < 3 and text not in entry["excerpts"]:
            entry["excerpts"].append(text)

    ranked = sorted(
        documents.values(),
        # Score first; then match count, which is the only signal grep gives.
        key=lambda d: (d["score"], len(d["fragment_uris"])),
        reverse=True,
    )
    return ranked[:limit]


# A central discovery entry names its project inline, as ``[<project_id>]`` —
# in an ``### [tag] Title`` heading centrally, and in an HTML-comment
# provenance line in a per-project memory. Project ids are the slug shape
# ``context_slugify`` produces.
_PROJECT_TAG = re.compile(r"\[([a-z0-9][a-z0-9_]*)\]")

# The precedence rule, quoted from `suggest-research` Step 4 so the two cannot
# drift silently:
#
#   per-project memory wins. If a project has any per-project
#   memories/discoveries.md, suppress matches in docs/discoveries.md tagged
#   with that same [<project_id>] (those are stale duplicates the project
#   already owns). Central entries tagged with project ids that have NO
#   per-project memory are still considered (legacy projects). Untagged
#   central entries are background context — always included.
PROJECT_MEMORY_WINS = True


def project_tags(text: str) -> set[str]:
    """Every ``[<project_id>]`` tag named in ``text``."""
    return set(_PROJECT_TAG.findall(text or ""))


def apply_discovery_precedence(
    documents: list[dict], *, projects_with_memory: set[str]
) -> tuple[list[dict], int]:
    """Classify discoveries and drop stale central duplicates.

    Returns ``(kept, suppressed_count)``. Implements the three-way rule once,
    server-side, instead of leaving each caller to re-read it from prose and
    get it slightly wrong.

    A central entry is suppressed only when it names a project that has its own
    memory — the project owns the current copy. A central entry naming a
    project with no memory is legacy content and still counts; an untagged one
    is background and always counts.
    """
    kept: list[dict] = []
    suppressed = 0
    for doc in documents:
        uri = doc.get("uri") or ""
        segments = uri.removeprefix(USERS_TARGET_URI).strip("/").split("/")
        owner = segments[0] if segments else None

        if owner != HOUSE_ACCOUNT_ID:
            # A project's own memory: current by construction.
            kept.append(
                {
                    **doc,
                    "origin": "project_memory",
                    "project": segments[1] if len(segments) > 1 else None,
                    "owner": owner,
                }
            )
            continue

        # Central. Its tags decide whether a project already owns this content.
        tags = project_tags(" ".join(doc.get("excerpts") or []))
        stale = tags & projects_with_memory
        if stale:
            suppressed += 1
            continue
        kept.append(
            {
                **doc,
                "origin": "central_legacy" if tags else "central_background",
                # Report one tag when the entry names exactly one project;
                # several tags make "the" project meaningless.
                "project": next(iter(tags)) if len(tags) == 1 else None,
                "owner": owner,
            }
        )
    return kept, suppressed


class _Budget:
    """One node budget spent across a fan-out of backend calls.

    A single-location read is passed through untouched — ``node_limit`` as the
    caller gave it, omitted when they omitted it — so the backend's own
    default applies exactly as before. Across several locations the limit is
    shared: each call is asked for what remains, and ``take`` trims a result
    to it in case the backend returns more than asked.
    """

    def __init__(self, node_limit: int | None, default: int, *, single: bool):
        self.single = single
        self._given = node_limit
        self.remaining = node_limit if node_limit is not None else default

    @property
    def spent(self) -> bool:
        return not self.single and self.remaining <= 0

    def for_call(self) -> int | None:
        return self._given if self.single else self.remaining

    def take(self, items: list) -> list:
        if self.single:
            return items
        kept = items[: self.remaining]
        self.remaining -= len(kept)
        return kept


class UnauthenticatedError(RuntimeError):
    """Raised when a context-manager call is made without an identified user."""


class ContextUnavailableError(RuntimeError):
    """The context store could not be used for this request, even after
    repairing the user's key.

    Raised by ``SelfHealingContextManager`` when rotating a refused key fails,
    or the rotated key is refused too. Mapped to a generic 502 by one app-level
    handler, so every route — current and future — reports a backing-store
    outage the same way instead of leaking a 500.
    """


class OvProvisioningError(RuntimeError):
    """Raised when a user's OpenViking credential can't be obtained or minted."""


def parse_address(address: str) -> tuple[str, str, str]:
    """Split a file address into ``(owner, project, path)``.

    An address is ``<owner>/<project>/<path>`` with ``path`` possibly nested
    (``figures/fig1.png``). Checked for traversal the same way every read
    target is (``target_uri``), so ``..`` cannot climb out of the project.
    Raises ``ValueError`` for anything shorter than three segments.
    """
    # Traversal-checked first; the URI itself is discarded.
    target_uri(corpus_root(), address)
    segments = [s for s in address.replace("\\", "/").split("/") if s]
    if len(segments) < 3:
        raise ValueError(f"Not a file address (owner/project/path): {address!r}")
    return segments[0], segments[1], "/".join(segments[2:])


class OpenVikingManager(ContextManager):
    def __init__(self, settings: Settings, api_key: str, *, archive=None):
        self.url = settings.ov_url
        self.api_key = api_key
        # The lakehouse copy of every submitted project — ``get_file``'s
        # fallback. Built lazily from settings so a manager that never reads
        # a file never touches the archive's configuration.
        self._archive = archive
        self._settings = settings

    @property
    def archive(self):
        if self._archive is None:
            # Imported here: clients.archive imports the base models, and
            # this module is imported by the routes before anything else.
            from app.clients.archive import LakehouseArchive

            self._archive = LakehouseArchive.from_settings(self._settings)
        return self._archive

    async def get_file(
        self, address: str, *, expected_sha256: str | None
    ) -> ContextFile:
        """One project file, whole and byte-exact, from whichever source has
        the bytes BERIL recorded.

        The store decomposes every document it ingests (headings become
        path segments, content becomes chunks) and its ``read`` reassembles
        one. Whether that round-trips the file byte for byte is not promised,
        and the wiki verifies quotes and offsets against source bytes, so the
        store's answer is served only when it hashes to ``expected_sha256`` —
        the sha256 BERIL recorded when the path last completed an ingest.
        Anything else — a differing hash, a path never ingested (``None``;
        figures never are), a store that has no such file — is served from the
        lakehouse archive ``/submit`` wrote, which holds the submitted bytes
        untouched. Which path was taken is logged and reported as ``source``.

        The store is asked on the **file** URI, never a fragment: the address
        names the uploaded file, and a fragment is a piece of it.

        Raises ``ContextFileNotFound`` when neither source has the file, and
        ``ArchiveUnavailableError`` when the archive was needed and could not
        be asked. Store errors other than not-found propagate as they are
        (``QUERY_FAILURES``), so a refused key is still repaired upstream.
        """
        owner, project, path = parse_address(address)
        file_uri = target_uri(listing_uri(owner, project), path)

        if expected_sha256 is not None:
            text = await self._read_from_store(file_uri)
            if text is not None:
                data = text.encode("utf-8")
                digest = hashlib.sha256(data).hexdigest()
                if digest == expected_sha256:
                    logger.info("Read %s from the context store (sha256 matched)", address)
                    return ContextFile.from_bytes(
                        data,
                        address=address,
                        owner=owner,
                        project=project,
                        path=path,
                        source=FILE_SOURCE_CONTEXT,
                        modified_at=await self._store_mod_time(file_uri),
                    )
                logger.warning(
                    "Context store copy of %s is not byte-exact (recorded %s, got %s); "
                    "serving the archive copy",
                    address, expected_sha256[:12], digest[:12],
                )
            else:
                logger.warning(
                    "Context store has no copy of %s though an ingest completed; "
                    "serving the archive copy",
                    address,
                )
        else:
            logger.info("%s was never ingested; serving the archive copy", address)

        archived = await asyncio.to_thread(self.archive.get, project, path)
        logger.info("Read %s from the lakehouse archive", address)
        return ContextFile.from_bytes(
            archived.data,
            address=address,
            owner=owner,
            project=project,
            path=path,
            source=FILE_SOURCE_ARCHIVE,
            content_type=archived.content_type,
            modified_at=archived.last_modified,
        )

    async def _read_from_store(self, file_uri: str) -> str | None:
        """The store's text for a file, or ``None`` when it has no such file."""
        ov_client = await OpenVikingClient.create(self.api_key, base_url=self.url)
        try:
            return await ov_client.read(file_uri)
        except SdkNotFoundError:
            return None
        finally:
            await ov_client.close()

    async def _store_mod_time(self, file_uri: str) -> datetime | None:
        """The store's ``modTime`` for a file, if it reports a readable one.

        Metadata only: a failure here must not fail a read whose content was
        already verified, so every expected error reads as "unknown".
        """
        ov_client = await OpenVikingClient.create(self.api_key, base_url=self.url)
        try:
            entry = await ov_client.stat(file_uri)
        except (*QUERY_FAILURES, SdkNotFoundError):
            return None
        finally:
            await ov_client.close()
        raw = (entry or {}).get("modTime")
        if isinstance(raw, datetime):
            return raw
        if isinstance(raw, str):
            try:
                return datetime.fromisoformat(raw[:-1] + "+00:00" if raw.endswith("Z") else raw)
            except ValueError:
                return None
        return None

    async def insert_files(
        self, files: list[ContextIngestFile], *, target_root: str
    ) -> ContextIngestResults:
        """Ingest a batch, reusing one client for the whole run.

        Files are submitted one at a time — each keeps its own relative path
        below ``target_root``, so they cannot be collapsed into a single
        directory upload. A failure is recorded against that file and the
        batch continues.

        A refused key escapes only while nothing has been accepted, so
        ``SelfHealingContextManager`` can rotate it and retry the whole call.
        Once a file is queued, a retry would submit it a second time and lose
        its first task id — an untracked job racing the retry for the same
        URI. So a refusal after that point stops the batch instead: accepted
        files keep their results, and the rest are recorded as failed. A
        resubmit sends only those, since the accepted ones skip as unchanged
        once they complete.
        """
        if not files:
            return ContextIngestResults(results=[], queued=0, failed=0)

        ov_client = await OpenVikingClient.create(self.api_key, base_url=self.url)
        results: list[IngestResult] = []
        try:
            for index, file in enumerate(files):
                try:
                    results.append(await self._insert_one(ov_client, file, target_root))
                except SdkUnauthenticatedError:
                    if not any(r.status == INGEST_QUEUED for r in results):
                        raise
                    logger.warning(
                        "Context key refused after %d file(s) were accepted; "
                        "stopping the batch rather than replaying them",
                        sum(1 for r in results if r.status == INGEST_QUEUED),
                    )
                    results.extend(
                        IngestResult(
                            relative_path=f.relative_path,
                            status=INGEST_FAILED,
                            reason=(
                                "The context key was refused partway through "
                                "this batch; resubmit to send this file."
                            ),
                        )
                        for f in files[index:]
                    )
                    break
        finally:
            await ov_client.close()

        queued = sum(1 for r in results if r.status == INGEST_QUEUED)
        return ContextIngestResults(
            results=results, queued=queued, failed=len(results) - queued
        )

    async def remove_files(
        self, relative_paths: list[str], *, target_root: str
    ) -> list[IngestResult]:
        """Delete each path below ``target_root``, one result per path.

        Never raises, like ``insert_files``: a failure is recorded against
        that path and the rest continue. ``target_root`` is the caller's own
        ingest root (``user_target_root``), so a removal can only reach the
        authenticated user's project.
        """
        if not relative_paths:
            return []
        ov_client = await OpenVikingClient.create(self.api_key, base_url=self.url)
        results: list[IngestResult] = []
        try:
            for relative_path in relative_paths:
                try:
                    uri = target_uri(target_root, relative_path)
                    await ov_client.rm(uri)
                except SdkConflictError as exc:
                    # The backend refuses to delete a path whose ingest is
                    # still pending or running (verified against 0.4.22).
                    # That refusal is what keeps a removal from being
                    # overtaken by an in-flight ingest: had the delete gone
                    # through, the ingest would land afterwards and the file
                    # would be searchable under a ``removed`` row. Recorded as
                    # failed — no ``removed`` row — so ownership still follows
                    # the ingest once it completes, and the caller is told to
                    # retry rather than given a generic failure.
                    logger.info("Removing %s deferred: %s", relative_path, exc)
                    results.append(
                        IngestResult(
                            relative_path=relative_path,
                            status=INGEST_FAILED,
                            reason=(
                                "This file is still being ingested; remove it "
                                "again once that finishes."
                            ),
                        )
                    )
                    continue
                except INGEST_FAILURES as exc:
                    logger.warning("Removing %s failed: %s", relative_path, exc)
                    results.append(
                        IngestResult(
                            relative_path=relative_path,
                            status=INGEST_FAILED,
                            reason="The context manager could not remove the file.",
                        )
                    )
                    continue
                results.append(
                    IngestResult(
                        relative_path=relative_path, status=INGEST_REMOVED, uri=uri
                    )
                )
        finally:
            await ov_client.close()
        return results

    async def task_statuses(self, task_ids: list[str]) -> dict[str, tuple[str, str | None]]:
        """Look up the current status of each task id.

        Returns ``{task_id: (status, error)}`` in BERIL's vocabulary. Two
        non-answers are kept distinct because they call for opposite
        reactions:

        * the backend **could not be asked** (transport or SDK error) →
          ``unknown``. Transient; the caller keeps its last recording and a
          later poll may resolve it.
        * the backend **no longer has the task** (``get_task`` → ``None``, the
          record aged out) → ``expired``. Permanent; re-polling can never
          learn more, so it is terminal and the caller stops asking.

        Conflating them left rows stuck non-terminal forever: an expired task
        reported ``unknown``, the status route discarded ``unknown``, and the
        row was re-polled on every call with no way to ever advance.

        A backend that is unreachable mid-poll yields ``unknown`` for every
        id, so the caller falls back to what it already recorded instead of
        failing the request. The one exception is a refused key, which is
        raised (``SdkUnauthenticatedError``) so the key can be repaired.
        """
        if not task_ids:
            return {}

        ov_client = await OpenVikingClient.create(self.api_key, base_url=self.url)
        try:
            tasks = await asyncio.gather(
                *(ov_client.get_task(task_id) for task_id in task_ids),
                return_exceptions=True,
            )
        finally:
            await ov_client.close()

        # A refused key is not "unreachable": every poll used the same key, so
        # one refusal settles it. Raised so SelfHealingContextManager can
        # rotate and retry — folded into "unknown" it was never repaired, and
        # the status route reported the last recorded state indefinitely.
        refused = next(
            (t for t in tasks if isinstance(t, SdkUnauthenticatedError)), None
        )
        if refused is not None:
            raise refused

        statuses: dict[str, tuple[str, str | None]] = {}
        for task_id, task in zip(task_ids, tasks):
            if isinstance(task, BaseException):
                logger.warning("Could not refresh task %s: %s", task_id, task)
                statuses[task_id] = (INGEST_UNKNOWN, None)
                continue
            if not task:
                # Gone, not unreachable: the backend answered and has no such
                # task. Nothing further can be learned by asking again.
                statuses[task_id] = (INGEST_EXPIRED, None)
                continue
            raw = str(task.get("status") or "").lower()
            status = _OV_STATUS_MAP.get(raw, INGEST_UNKNOWN)
            error = task.get("error")
            # A completed task can still have ingested only part of what it
            # was given (0.5.5+: a directory whose files partly failed to
            # parse). BERIL submits one file at a time, which the store does
            # not report this way today; if it ever does, it did not land.
            result = task.get("result")
            if status == INGEST_COMPLETED and isinstance(result, dict) and (
                result.get("status") == "partial" or result.get("import_complete") is False
            ):
                status, error = INGEST_FAILED, "only partly ingested"
            statuses[task_id] = (status, error)
        return statuses

    async def _insert_one(
        self, ov_client: OpenVikingClient, file: ContextIngestFile, target_root: str
    ) -> IngestResult:
        """Spill one file to disk, submit it, and clean up. Never raises.

        OpenViking's ingest takes a filesystem path — it uploads the file to a
        temp endpoint — so in-memory upload bytes have to land on disk first.
        The temp directory is removed even when the submission fails.
        """
        try:
            uri = target_uri(target_root, file.relative_path)
        except ValueError as exc:
            logger.warning("Rejected ingest path %r: %s", file.relative_path, exc)
            return IngestResult(
                relative_path=file.relative_path,
                status=INGEST_FAILED,
                reason="Invalid file path.",
            )

        try:
            with tempfile.TemporaryDirectory() as tmp_dir:
                # Mirror the full relative path, not just the basename:
                # OpenViking derives the resource's source_name from the path
                # it is handed, so a flat spill would index
                # "figure_1.png" for what the URI calls
                # "figures/figure_1.png".
                root = Path(tmp_dir).resolve()
                spill = (root / file.relative_path).resolve()
                # target_uri already rejected traversal, but this write must
                # not depend on that ordering: an absolute relative_path would
                # otherwise land outside the temp directory entirely.
                if not spill.is_relative_to(root):
                    raise ValueError(f"Unsafe relative path: {file.relative_path!r}")
                await asyncio.to_thread(
                    spill.parent.mkdir, parents=True, exist_ok=True
                )
                await asyncio.to_thread(spill.write_bytes, file.content)
                submitted = await ov_client.add_resource(str(spill), uri)
        except SdkUnauthenticatedError:
            # Not a bad file: the credential itself was refused, so every file
            # in the batch would fail identically. Let it escape so the caller
            # can rotate the key and retry the batch, instead of recording N
            # spurious "rejected" rows for a problem that is not per-file.
            raise
        except INGEST_FAILURES as exc:
            # One bad file must not abort the batch, so expected failures are
            # recorded rather than raised — including an unreachable backend.
            logger.warning("Context ingest failed for %s: %s", uri, exc)
            return IngestResult(
                relative_path=file.relative_path,
                status=INGEST_FAILED,
                uri=uri,
                reason="The context manager rejected the file.",
            )

        return IngestResult(
            relative_path=file.relative_path,
            status=INGEST_QUEUED,
            uri=uri,
            task_id=(submitted or {}).get("task_id"),
        )

    async def glob(
        self, pattern: str, uri: str, *, node_limit: int | None = None
    ) -> list[str]:
        """URIs beneath ``uri`` matching ``pattern``, as a plain list.

        ``uri`` is resolved by the caller (see ``listing_uri``); this method
        does not scope it. A ``uri`` the backend does not know yields no
        matches rather than an error — an empty corpus is a legitimate state.

        A directory match comes back with a trailing slash; it is stripped so
        an expanded URI has the same form ``listing_uri`` produces. The
        backend reads either form identically — this is for consistency of
        what the routes hand on, not correctness.
        """
        ov_client = await OpenVikingClient.create(self.api_key, base_url=self.url)
        try:
            results = await ov_client.glob(pattern, uri, node_limit=node_limit)
        except SdkNotFoundError:
            return []
        finally:
            await ov_client.close()
        return [
            m.rstrip("/")
            for m in (results or {}).get("matches") or []
            if isinstance(m, str) and m.rstrip("/")
        ]

    async def list_files(
        self,
        uri: str | list[str],
        *,
        recursive: bool = False,
        simple: bool = False,
        node_limit: int | None = None,
        depth: int | None = None,
    ) -> list:
        """List the resources at ``uri``, or at each of several in turn.

        ``uri`` is resolved by the caller (see ``listing_uri``) — this method
        does not scope it, so it must never be handed unvalidated caller input.
        Several URIs are listed one after another and concatenated; the backend
        lists one location at a time, so the fan-out lives here. ``node_limit``
        is one budget for the whole request, not per URI — each call gets what
        is left, and the fan-out stops once it is spent; omitted, the budget is
        the backend's own single-call default. An empty list
        is an empty listing and never reaches the backend — asking it to list
        nothing is not the same as asking it to list nowhere.

        A listing of a path the backend does not know is an empty list, not an
        error: an un-ingested project is a legitimate state, not a failure.
        """
        uris = [uri] if isinstance(uri, str) else list(uri)
        if not uris:
            return []
        budget = _Budget(node_limit, DEFAULT_LS_NODE_LIMIT, single=len(uris) == 1)
        ov_client = await OpenVikingClient.create(self.api_key, base_url=self.url)
        listed: list = []
        try:
            for one in uris:
                if budget.spent:
                    break
                try:
                    results = await ov_client.list_files(
                        one,
                        recursive=recursive,
                        simple=simple,
                        node_limit=budget.for_call(),
                        depth=depth,
                    )
                except SdkNotFoundError:
                    # The backend raises for a path it does not know. Per URI,
                    # so one owner's copy vanishing between the glob and this
                    # read does not fail the others.
                    continue
                listed.extend(budget.take(list(results or [])))
        finally:
            # Closed even when the listing raises, so a failure does not leak
            # the connection.
            await ov_client.close()
        return listed

    async def store_activity(self, *, task_limit: int = 50) -> dict:
        """What the store is working on: its queues, its models, and its
        pending, running and failed tasks (at most ``task_limit`` of each).

        An admin diagnostic — needs a key that can see every task (BERIL's
        admin key). Queue and model state are parsed from the store's status
        tables; task records are passed through as the store reports them.
        """
        ov_client = await OpenVikingClient.create(self.api_key, base_url=self.url)
        try:
            queue = await ov_client.queue_status()
            models = await ov_client.models_status()
            tasks = {
                status: await ov_client.list_tasks(status=status, limit=task_limit)
                for status in ("pending", "running", "failed")
            }
        finally:
            await ov_client.close()
        return {
            "healthy": bool(queue.get("is_healthy")) and bool(models.get("is_healthy")),
            "queues": parse_status_tables(queue.get("status") or "").get("table", []),
            "models": parse_status_tables(models.get("status") or ""),
            "task_counts": {status: len(found) for status, found in tasks.items()},
            "tasks": tasks,
        }

    async def find_pitfalls(
        self,
        query: str | None,
        *,
        memory_pattern: str,
        limit: int,
        exact: bool = False,
    ) -> tuple[list[dict], int, int]:
        """Search, or list, the pitfall documents.

        Returns ``(documents, fragments_scanned, total)`` — ``total`` counts
        the documents that qualified before ``limit``. See ``_find_documents``
        for the scope and the two modes.
        """
        documents, scanned = await self._find_documents(
            query, slug="pitfalls", memory_pattern=memory_pattern,
            # Over-fetch: fragments collapse, so N nodes yield fewer documents.
            fetch=min(limit * 5, FIND_CANDIDATE_WINDOW), exact=exact,
        )
        return documents[:limit], scanned, len(documents)

    async def find_discoveries(
        self,
        query: str | None,
        *,
        memory_pattern: str,
        limit: int,
        exact: bool = False,
    ) -> tuple[list[dict], int]:
        """Search, or list, the discovery documents — every one that qualifies.

        Untrimmed, unlike ``find_pitfalls``: the route applies the precedence
        rule first and the limit after, so a stale central duplicate cannot
        take a page slot and leave the current copy off it. Precedence lives
        above this because it needs BERIL's own record of which projects have
        a memory — a database fact the backend does not model.

        Always fetches the full candidate window, whatever ``limit`` is.
        Suppression happens after retrieval, so a window sized to the page
        (``limit * 5``) could be filled entirely by fragments of one stale
        central entry and miss the current copy ranked just below it. The
        backend's ``find`` has no offset, so retrieval cannot page on until
        enough documents survive; the guarantee is "precedence before the
        limit, within the window", and the window is as wide as allowed.
        ``limit`` is accepted for symmetry and applied by the route.
        """
        return await self._find_documents(
            query, slug="discoveries", memory_pattern=memory_pattern,
            fetch=FIND_CANDIDATE_WINDOW, exact=exact,
        )

    async def _find_documents(
        self,
        query: str | None,
        *,
        slug: str,
        memory_pattern: str,
        fetch: int,
        exact: bool = False,
    ) -> tuple[list[dict], int]:
        """Search, or list, one by-protocol corpus: ``slug`` is ``pitfalls``
        or ``discoveries``.

        Returns ``(documents, fragments_scanned)`` with every document that
        qualified (up to ``MAX_MEMORY_DOCUMENTS``); callers apply the limit.
        ``fetch`` is how many fragments a semantic search asks the backend
        for — the candidate window everything downstream works within.

        The scope is the corpus documents themselves, never the corpus at
        large: the central archive (``beril/docs/<slug>``) plus each project's
        memory matching ``memory_pattern`` — a glob relative to the corpus
        root, e.g. ``*/*/memories/<slug>.md``. Searching everything and
        classifying afterwards returned any file that matched — a REPORT
        fragment labelled a project memory, the performance guide labelled a
        central pitfall.

        With ``query`` omitted (``None``) nothing is searched: the documents
        in scope are returned unranked, central first. An empty string is the
        route's to reject — it is a malformed query, not a request to list.
        With a query, ``exact`` greps (it beats embeddings for the error
        strings and table names users paste) and otherwise the search is
        semantic. Hits are grouped into source documents and kept only if that
        document is one of the corpus documents — a second line of defense,
        and the only one when the scope falls back.

        Past ``MAX_MEMORY_DOCUMENTS`` memories the scope falls back to the
        narrowest directory enclosing the pattern (plus the archive), and the
        document filter does the narrowing.
        """
        central = f"{USERS_TARGET_URI}{HOUSE_ACCOUNT_ID}/docs/{slug}"
        root = corpus_root()
        memories = await self.glob(
            memory_pattern, root, node_limit=MAX_MEMORY_DOCUMENTS + 1
        )
        overflow = len(memories) > MAX_MEMORY_DOCUMENTS
        memory_set = set(memories)

        def is_corpus_document(doc_uri: str) -> bool:
            if doc_uri == central:
                return True
            if overflow:
                return _glob_match(doc_uri.removeprefix(root).strip("/"), memory_pattern)
            return doc_uri in memory_set

        if query is None:
            # A listing searches nothing. Past the cap the glob stopped early,
            # so the list is incomplete — said in the log and visible to the
            # caller as ``total`` hitting the cap.
            if overflow:
                logger.warning(
                    "%s listing stopped at %d memories", slug, MAX_MEMORY_DOCUMENTS
                )
            listed = [central, *sorted(memories)[:MAX_MEMORY_DOCUMENTS]]
            documents = [
                {"uri": uri, "score": None, "excerpts": [], "fragment_uris": []}
                for uri in listed
            ]
            return documents, 0

        if overflow:
            logger.warning(
                "%s query over %d memories; scoping to the enclosing directory",
                slug,
                len(memories),
            )
            prefix = memory_pattern.split("*", 1)[0].rstrip("/")
            enclosing = f"{root}/{prefix}" if prefix else root
            targets: list[str] = [central, enclosing] if enclosing != root else [root]
        else:
            targets = [central, *memories]

        if exact:
            nodes = _grep_nodes(
                await self.grep(targets, query, case_insensitive=True)
            )
        else:
            ov_client = await OpenVikingClient.create(self.api_key, base_url=self.url)
            try:
                raw = await ov_client.find(query, target_uri=targets, limit=fetch)
            finally:
                await ov_client.close()
            nodes = [
                {
                    "uri": r.get("uri") or "",
                    "score": float(r.get("score") or 0.0),
                    "text": r.get("abstract") or "",
                }
                for r in (raw.get("resources") or [])
            ]

        # Filtered before grouping and before any limit, so a match from some
        # other file can neither appear nor crowd a real one out of the page.
        nodes = [
            n for n in nodes
            if is_corpus_document(source_document(n.get("uri") or "", USERS_TARGET_URI))
        ]
        return _collapse_fragments(nodes, limit=MAX_MEMORY_DOCUMENTS + 1), len(nodes)

    async def grep(
        self,
        uri: str | list[str],
        pattern: str,
        *,
        case_insensitive: bool = False,
        exclude_uri: str | None = None,
        node_limit: int | None = None,
    ) -> dict:
        """Exact-pattern search beneath ``uri``, or beneath each of several.

        Both URIs are resolved by the caller (see ``listing_uri``); this method
        does not scope them, so it must never be handed unvalidated input.
        Several URIs are searched one after another and merged into one
        payload of the backend's own shape: ``matches`` concatenated,
        ``count``/``match_count`` recounted (the backend reports both, always
        equal to the number of matches), ``files_scanned`` summed.
        ``node_limit`` is one budget of matches for the whole request, spent
        across the URIs as ``list_files`` spends its own. It bounds what comes
        back, not what the backend reads: grep scans every candidate file under
        a target whatever the limit, so the scan cost of a fan-out grows with
        the number of URIs. An empty
        list is an empty result and never reaches the backend, and a path the
        backend does not know matches nothing rather than failing.

        Returns the backend's own payload shape. Unlike ``query``, there is no
        mapping layer: grep results are structural (matching nodes and their
        lines), and inventing a BERIL-side schema for them would be guesswork
        until a consumer needs one.
        """
        uris = [uri] if isinstance(uri, str) else list(uri)
        if not uris:
            return _EMPTY_GREP.copy()
        budget = _Budget(node_limit, DEFAULT_GREP_NODE_LIMIT, single=len(uris) == 1)
        ov_client = await OpenVikingClient.create(self.api_key, base_url=self.url)
        try:
            payloads = []
            for one in uris:
                if budget.spent:
                    break
                try:
                    payload = await ov_client.grep(
                        one,
                        pattern,
                        case_insensitive=case_insensitive,
                        exclude_uri=exclude_uri,
                        node_limit=budget.for_call(),
                    )
                except SdkNotFoundError:
                    # Same as list_files: an unknown path matches nothing.
                    payload = _EMPTY_GREP.copy()
                payload = payload or {}
                if not budget.single:
                    payload = {
                        **payload,
                        "matches": budget.take(list(payload.get("matches") or [])),
                    }
                payloads.append(payload)
        finally:
            await ov_client.close()
        if len(payloads) == 1:
            return payloads[0]
        matches = [m for p in payloads for m in p.get("matches") or []]
        return {
            "matches": matches,
            "count": len(matches),
            "match_count": len(matches),
            "files_scanned": sum(int(p.get("files_scanned") or 0) for p in payloads),
        }

    async def query(
        self, query: ContextQuery, *, target_uri: str | list[str]
    ) -> ContextQueryResults:
        """Search below ``target_uri``.

        The target is resolved by the caller (see ``listing_uri``) — the query
        carries addressing fields, but this method never derives a backend
        location from them. Several URIs are searched as one scope: the backend
        ranks across them, which a fan-out here could not reproduce. An empty
        list is an empty result and never reaches the backend — a missing
        target would fall back to the backend's own default scope, which is
        wider than the corpus.
        """
        if not isinstance(target_uri, str) and not target_uri:
            return ContextQueryResults(query=query.query, results=[], total=0)
        # ``limit`` is how many results come back. The backend's own budget
        # counts nodes, several of which can collapse into one result, so a
        # budget of ``limit`` comes back short — and an explicit node_limit
        # replaces ``limit`` there entirely. So the budget is set here, wider
        # than ``limit``, and the results are trimmed to ``limit`` below.
        node_limit = query.node_limit or min(
            query.limit * FIND_NODE_OVERFETCH, MAX_FIND_NODE_LIMIT
        )
        ov_client = await OpenVikingClient.create(self.api_key, base_url=self.url)
        try:
            results = await ov_client.find(
                query.query,
                target_uri=target_uri,
                limit=query.limit,
                score_threshold=query.score_threshold,
                since=query.since,
                until=query.until,
                time_field=query.time_field,
                node_limit=node_limit,
                read_content=query.read_content,
            )
        finally:
            # Closed even when the search raises, so a failed query does not
            # leak the connection.
            await ov_client.close()

        resources = results.get("resources") or []
        return ContextQueryResults(
            query=query.query,
            results=[
                QueryResult(
                    uri=r.get("uri") or "",
                    context_type=r.get("context_type") or "",
                    score=r.get("score") or 0.0,
                    # The abstract is a summary; `content` is the document, and
                    # only present when the caller asked to read it.
                    text=r.get("abstract") or "",
                    match_reason=r.get("match_reason"),
                    content=r.get("content"),
                )
                for r in resources[: query.limit]
            ],
            # How many results the search reached, before the trim to
            # ``limit`` — more than were returned means more ranked results
            # exist. (The backend's ``total`` counts what it returned.)
            total=max(results.get("total") or 0, len(resources)),
        )

async def get_user_ov_api_key(db: AsyncSession, user: BerilUser) -> str:
    """
    Fetches the OpenViking api key for an authenticated user.
    If user is None or doesn't have an id, raises an UnauthenticatedError.
    If the user has no OpenViking api key, this creates the user in
    OpenViking (and locally) and returns the api key.

    Provisioning is transparent to the caller: the OpenViking account is an
    implementation detail, so a user who already exists upstream but has no key
    stored here is silently issued a fresh one rather than surfacing a conflict.
    That invalidates any prior key for that OV user — acceptable because BERIL
    is the only legitimate holder, and a key BERIL cannot read is unusable here.

    Raises OvProvisioningError if OpenViking is unreachable or returns no key.
    """
    if user is None or not getattr(user, "id", None):
        raise UnauthenticatedError(
            "An authenticated user is required to access OpenViking."
        )

    settings = get_settings()
    # Refuse a bad encryption key before touching the store: past this point a
    # failure to read or write the credential would mint or rotate an upstream
    # key that can never be saved. Startup refuses it too; this is the second
    # line, for a process whose settings were changed or never checked.
    validate_key(settings.ov_credential_key)

    existing = await get_ov_credential(db, user.id)
    if existing is not None:
        try:
            return decrypt_secret(existing.encrypted_key, settings.ov_credential_key)
        except InvalidEncryptionKeyError:
            # Validated above, so unreachable in practice — but never treat a
            # bad key as a bad row.
            raise
        except CredentialEncryptionError as exc:
            # The row exists but is unreadable — the Fernet key was rotated, or
            # the ciphertext is corrupt. Functionally that is "no credential":
            # a key BERIL cannot read is unusable here. Re-provision over the
            # dead row rather than 500 on every call. (A key that is not
            # configured at all is refused at startup, so that is not this.)
            logger.warning(
                "Stored context credential for %s is unreadable (%s); re-provisioning",
                user.id,
                exc,
            )

    # ov_user_id is always the authenticated user's ORCiD — never caller input.
    try:
        result = await register_ov_user(user.orcid_id)
    except OpenVikingError as exc:
        if exc.status_code != 409 and exc.code != "ALREADY_EXISTS":
            logger.warning("OpenViking register_user failed for %s: %s", user.id, exc)
            raise OvProvisioningError(f"OpenViking user creation failed: {exc}") from exc
        # The OV user outlives BERIL's copy of its key (a dropped credential
        # row, a restored backup, a rotated encryption key). Mint a replacement
        # so the user never has to know OpenViking is involved.
        logger.info(
            "OpenViking user %s exists without a stored BERIL key; regenerating",
            user.orcid_id,
        )
        result = await _regenerate(user)

    return await _store_key(db, user, result, settings)


async def regenerate_user_ov_api_key(db: AsyncSession, user: BerilUser) -> str:
    """Mint a fresh key for ``user`` and store it, invalidating the old one.

    The repair path for a stored key the store no longer accepts — revoked out
    of band, or left stale by a provisioning race. Unlike
    :func:`get_user_ov_api_key` it never returns what is stored: the point is
    that what is stored is wrong.

    Raises :class:`UnauthenticatedError` without a persisted user, and
    :class:`OvProvisioningError` if the store will not mint a key.
    """
    if user is None or not getattr(user, "id", None):
        raise UnauthenticatedError(
            "An authenticated user is required to access OpenViking."
        )
    settings = get_settings()
    # Before rotating: with a bad encryption key the new key could not be
    # stored, and the old one would already be invalidated.
    validate_key(settings.ov_credential_key)
    result = await _regenerate(user)
    return await _store_key(db, user, result, settings)


async def _regenerate(user: BerilUser) -> dict:
    try:
        return await regenerate_ov_user_key(user.orcid_id)
    except OpenVikingError as exc:
        logger.warning("OpenViking regenerate_key failed for %s: %s", user.id, exc)
        raise OvProvisioningError(
            f"OpenViking key regeneration failed: {exc}"
        ) from exc


async def _store_key(
    db: AsyncSession, user: BerilUser, result: dict | None, settings: Settings
) -> str:
    """Persist the key from a register/regenerate envelope; return it plain."""
    user_key = (result or {}).get("user_key")
    if not user_key:
        raise OvProvisioningError("OpenViking did not return a user key.")

    await upsert_ov_credential(
        db,
        user.id,
        account_id=settings.ov_account_id,
        ov_user_id=user.orcid_id,
        encrypted_key=encrypt_secret(user_key, settings.ov_credential_key),
    )
    logger.info(
        "Stored OpenViking credential for BERIL user %s (orcid %s)",
        user.id,
        user.orcid_id,
    )
    return user_key


class SelfHealingContextManager:
    """A manager that rotates its key and retries once when the store refuses it.

    A stored key can be dead through no fault of the current request: revoked
    out of band, or left stale by a race. Before this, such a user got a 502
    on every call forever, with nothing pointing them at the fix. Now the
    first refusal mints a replacement and the call is retried transparently.

    Retried **once**, and only on the store's own ``UnauthenticatedError`` —
    never on a 404, an outage, or a bad file. Rotating a key on those would be
    both pointless and destructive. If two workers hit a dead key together,
    both rotate and the loser's retry fails once more; the next call uses the
    stored (winning) key and succeeds. Self-correcting within one extra
    failure, so no lock is needed here.

    Proxies every attribute of the wrapped manager, so new methods inherit the
    behaviour without being listed.
    """

    def __init__(self, inner: OpenVikingManager, *, rotate) -> None:
        self._inner = inner
        self._rotate = rotate

    def __getattr__(self, name: str):
        attr = getattr(self._inner, name)
        if not callable(attr):
            return attr

        async def call(*args, **kwargs):
            try:
                return await attr(*args, **kwargs)
            except SdkUnauthenticatedError:
                logger.warning(
                    "Context store refused the stored key during %s; "
                    "rotating and retrying once",
                    name,
                )
            # Both ways the repair can fail are outages, not bugs: the store
            # would not mint a key (or it could not be saved), or it refused
            # the fresh one too. Normalized so no route sees a raw 500.
            try:
                self._inner.api_key = await self._rotate()
            except (OvProvisioningError, CredentialEncryptionError) as exc:
                logger.warning("Rotating the refused key failed during %s: %s", name, exc)
                raise ContextUnavailableError("Could not repair the context key.") from exc
            try:
                return await getattr(self._inner, name)(*args, **kwargs)
            except SdkUnauthenticatedError as exc:
                logger.warning("Context store refused the rotated key during %s", name)
                raise ContextUnavailableError("The rotated context key was refused.") from exc

        return call


async def backfill_ov_credentials(
    db: AsyncSession, *, dry_run: bool = False
) -> tuple[list[str], list[tuple[str, str]]]:
    """Provision a credential for every user who has none.

    Returns ``(attempted, failed)`` as ORCiDs — with ``dry_run`` the worklist is
    returned as ``attempted`` and nothing is provisioned. Runs serially in one
    process, so it is race-free by construction; and it reuses
    :func:`get_user_ov_api_key`, so a user already present upstream is handled
    by the same 409-then-regenerate path as first use.
    """
    attempted: list[str] = []
    failed: list[tuple[str, str]] = []
    for user in await users_without_ov_credential(db):
        attempted.append(user.orcid_id)
        if dry_run:
            continue
        try:
            await get_user_ov_api_key(db, user)
        except (OvProvisioningError, CredentialEncryptionError) as exc:
            logger.warning("Backfill failed for %s: %s", user.orcid_id, exc)
            failed.append((user.orcid_id, str(exc)))
    return attempted, failed

