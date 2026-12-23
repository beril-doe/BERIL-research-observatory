"""Async HTTP client for a deployed OpenViking (OV) instance.

BERIL authenticates as the ``beril_admin`` ADMIN of the pre-existing
``settings.ov_account_id`` account, using ``settings.ov_admin_key`` as a Bearer
token. All admin calls are scoped to that single account.

OpenViking responses use a ``{status, result, error}`` envelope. On a non-2xx
status the body carries ``error: {code, message}``; we raise
:class:`OpenVikingError` with the HTTP status and that error code so callers can
distinguish cases like ``409 / ALREADY_EXISTS``.

The OV ``user_key`` (the credential we hand back to users) is returned in
plaintext only at user creation and key regeneration — never logged here.
"""

import asyncio
import logging

import httpx
from openviking_sdk import AsyncHTTPClient
from openviking_sdk.errors import (
    DeadlineExceededError,
    EmbeddingFailedError,
    InternalError,
    InvalidArgumentError,
    ProcessingError,
    ResourceExhaustedError,
    UnavailableError,
    VLMFailedError,
)

from app.config import get_settings
from app.context_manager.base import MAX_LS_DEPTH

logger = logging.getLogger(__name__)

_TIMEOUT = httpx.Timeout(10.0)

# The fields of one entry in the store's listing. ``stat`` returns these plus
# a few of its own; a file listed directly is trimmed to the listing's shape.
_LS_ENTRY_FIELDS = ("name", "size", "mode", "modTime", "isDir", "uri")

# Errors that usually clear on a retry — OV's temp tier collides under
# back-to-back uploads. Same set the batch CLI ingest retries on.
TRANSIENT_OV_ERRORS: tuple[type[Exception], ...] = (
    DeadlineExceededError,
    EmbeddingFailedError,
    InternalError,
    ProcessingError,
    ResourceExhaustedError,
    UnavailableError,
    VLMFailedError,
)

# Deliberately tighter than the CLI's 3 attempts / 5s linear backoff: this runs
# inside a request, so the whole retry budget has to stay well under a
# request timeout. Submissions use wait=False, so an attempt is just a queue
# handoff — a retry here is cheap.
ADD_RESOURCE_RETRIES = 2
ADD_RESOURCE_BACKOFF_SECONDS = 1.0


class OpenVikingError(RuntimeError):
    """An OpenViking request failed (transport error or error envelope)."""

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        code: str | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code



class OpenVikingClient:
    def __init__(self, api_key: str, base_url: str | None = None):
        settings = get_settings()
        self._api_key = api_key
        self._base_url = base_url or settings.ov_url
        self._client: AsyncHTTPClient = AsyncHTTPClient(
            url=self._base_url,
            api_key=self._api_key
        )

    @classmethod
    async def create(cls, api_key: str, base_url: str | None = None):
        client = cls(api_key, base_url=base_url)
        await client._client.initialize()
        return client

    async def close(self):
        await self._client.close()

    async def find(
        self,
        query: str,
        target_uri: str | list[str] | None = None,
        limit: int = 10,
        score_threshold: float | None = None,
        *,
        since: str | None = None,
        until: str | None = None,
        time_field: str | None = None,
        node_limit: int | None = None,
        read_content: bool = False,
    ) -> dict:
        """Semantic search.

        ``target_uri`` may be several URIs, searched as one scope and ranked
        together — the backend accepts a list natively. Callers resolve it and
        must already have scoped it; this wrapper does not constrain it.

        Options are built by omission: a key absent from the dict lets the
        backend apply its own default, which is not the same as passing None.
        The time bounds are handed over as given — the backend owns that
        grammar, so translating it here would only add a second thing to keep
        in sync.
        """
        options = {
            key: value
            for key, value in (
                ("score_threshold", score_threshold),
                ("since", since),
                ("until", until),
                ("time_field", time_field),
                ("node_limit", node_limit),
                # Sent only when asked: the default is the backend's, and
                # False is a meaningful value we must not imply.
                ("read_content", read_content or None),
            )
            if value is not None
        }
        return await self._client.find(
            query,
            limit=limit,
            target_uri=target_uri,
            options=options or None,
        )

    async def list_files(
        self,
        uri: str,
        *,
        recursive: bool = False,
        simple: bool = False,
        node_limit: int | None = None,
        depth: int | None = None,
    ) -> list:
        """List resources at a full ``viking://`` URI.

        Takes a complete URI rather than a bare path: callers now resolve the
        target themselves (scoping it to the authenticated user), so prepending
        a scheme here would mean parsing it back off again.

        A recursive listing goes through the store's ``tree``, not
        ``ls(recursive=True)``: the store's recursive ``ls`` stops 3 levels
        below its root with no way to ask for more (``level_limit=3``,
        hard-coded in 0.4.22), which drops the fragments documents are indexed
        as. ``tree`` takes the depth (``depth``, default ``MAX_LS_DEPTH``) and
        returns entries of the same shape; ``simple`` keeps only their URIs.

        A file lists as itself: its one entry, as its directory's listing would
        show it, since every address a listing returns must be listable in
        turn. The store (0.5+) answers ``ls``/``tree`` on a file with the
        file's whole ``stat`` record; that is trimmed to the listing's fields.
        A store before 0.5 refused instead ("not a directory"), and the
        refusal is still answered with the file's ``stat``.
        """
        try:
            if recursive:
                options = {"output": "original", "level_limit": depth or MAX_LS_DEPTH}
                if node_limit is not None:
                    options["node_limit"] = node_limit
                entries = await self._client.tree(uri, **options)
                if (own := _own_file_entry(uri, entries)) is not None:
                    return _file_listing(own, simple)
                return [e.get("uri") for e in entries] if simple else entries
            options = {"recursive": False, "simple": simple}
            if node_limit is not None:
                options["node_limit"] = node_limit
            entries = await self._client.ls(uri, **options)
            if (own := _own_file_entry(uri, entries)) is not None:
                return _file_listing(own, simple)
            return entries
        except InvalidArgumentError:
            entry = await self._client.stat(uri)
            # Decided by the store's own answer, not the error's wording: a
            # directory refused for some other reason keeps its error.
            if entry.get("isDir"):
                raise
            return _file_listing(entry, simple)

    async def grep(
        self,
        uri: str,
        pattern: str,
        *,
        case_insensitive: bool = False,
        exclude_uri: str | None = None,
        node_limit: int | None = None,
    ) -> dict:
        """Exact-pattern search beneath a full ``viking://`` URI.

        Both URIs are resolved by the caller and must already be scoped to the
        authenticated user — this wrapper does not constrain them.
        """
        options: dict = {"case_insensitive": case_insensitive}
        if exclude_uri is not None:
            options["exclude_uri"] = exclude_uri
        if node_limit is not None:
            options["node_limit"] = node_limit
        return await self._client.grep(uri, pattern, **options)

    async def glob(
        self, pattern: str, uri: str, *, node_limit: int | None = None
    ) -> dict:
        """Match resource URIs beneath ``uri`` by shell-style ``pattern``.

        Used to expand a wildcard segment — "every owner's copy of this
        project" — into concrete URIs before a read. The backend answers
        ``{"matches": [<uri>, ...], "count": n}``, and raises not-found when
        ``uri`` itself does not exist; the manager normalizes both.
        """
        options = {}
        if node_limit is not None:
            options["node_limit"] = node_limit
        return await self._client.glob(pattern, uri=uri, **options)

    async def read(self, uri: str) -> str:
        """The whole content of the resource at a full ``viking://`` URI.

        The store's ``content/read`` answers with text, not bytes: a document
        is served as the store holds it. Whether that is the file as it was
        uploaded is not promised here — the caller hashes the result against
        what it recorded at ingest and decides (``OpenVikingManager.get_file``).
        A URI naming a directory, or nothing, raises the SDK's own error.

        The SDK's ``offset``/``limit`` are left at their defaults (everything):
        a partial read cannot be checked for byte-exactness.
        """
        result = await self._client.read(uri)
        # A plain string in SDK 0.1.12 and 0.1.25 (without ``with_meta``);
        # tolerate an envelope that wraps it, rather than hashing a dict's repr.
        if isinstance(result, dict):
            result = result.get("content")
        return result if isinstance(result, str) else ""

    async def stat(self, uri: str) -> dict:
        """The store's metadata for ``uri``: ``{name, size, mode, modTime,
        isDir, uri}``, as the listing shows it."""
        return await self._client.stat(uri)

    async def rm(self, uri: str) -> None:
        """Delete ``uri`` and everything beneath it.

        Always recursive: the backend decomposes an ingested file into a
        directory of fragments, and refuses a non-recursive delete of one.
        Deleting a path that does not exist is not an error on the backend
        (verified against server 0.4.22). ``wait=True`` so the index no longer
        serves the file once this returns.
        """
        await self._client.rm(uri, recursive=True, wait=True)

    async def list_tasks(self, *, status: str | None = None, limit: int = 50) -> list[dict]:
        """Async task records, optionally of one status (``pending``,
        ``running``, ``completed``, ``failed``), newest first, at most ``limit``."""
        return await self._client.list_tasks(status=status, limit=limit)

    async def queue_status(self) -> dict:
        """The processing queues' state: ``{is_healthy, has_errors, status}``,
        ``status`` being a text table (pending / in progress / processed / errors
        per queue). Private in SDK 0.1.12 and 0.1.25 (``_get_queue_status``), which the
        server's own status endpoint uses; there is no public equivalent."""
        return await self._client._get_queue_status()

    async def models_status(self) -> dict:
        """The models' state, same shape: VLM and embedding usage tables with
        each model's last call time. Private in the SDK too."""
        return await self._client._get_models_status()

    async def get_task(self, task_id: str) -> dict | None:
        """Fetch an async task record, or None if the backend no longer has it.

        OpenViking expires task records (24h completed / 7d failed), so None
        means "expired or never existed" — it is not proof of failure.
        """
        return await self._client.get_task(task_id)

    async def add_resource(self, path: str, target_uri: str) -> dict:
        """Submit a file on disk for ingestion at ``target_uri``.

        No ``reason``: the store turns one into an LLM memory-extraction commit on
        a shared session (``__openviking_resource_reason__``), and those commits run
        strictly in order. A large ingest built a long chain that the queue spun on
        (dev, 2026-10-26: 2.1M requeues, ~46 completed) for memories BERIL never
        reads. Omitted, the store skips memory linking entirely (``empty_reason``).

        ``wait=False`` returns as soon as OpenViking queues the work — indexing
        finishes asynchronously. Callers must not block on completion inside a
        request; draining the queue can take minutes.

        Retries transient errors with linear backoff. Any other error, and the
        final transient one, propagate to the caller.
        """
        for attempt in range(1, ADD_RESOURCE_RETRIES + 1):
            try:
                return await self._client.add_resource(path=path, to=target_uri, wait=False)
            except TRANSIENT_OV_ERRORS:
                if attempt == ADD_RESOURCE_RETRIES:
                    raise
                logger.info(
                    f"Transient OpenViking error adding {target_uri} ",
                    f"(attempt {attempt}/{ADD_RESOURCE_RETRIES}); retrying"
                )
                await asyncio.sleep(ADD_RESOURCE_BACKOFF_SECONDS * attempt)


def _own_file_entry(uri: str, entries) -> dict | None:
    """The entry a listing of ``uri`` returns when ``uri`` is a file: the
    store's one non-directory entry for ``uri`` itself. ``None`` for a
    directory's listing, even one holding a single file (its entry is the
    child's ``uri``, not ``uri``)."""
    if not isinstance(entries, list) or len(entries) != 1:
        return None
    entry = entries[0]
    if not isinstance(entry, dict) or entry.get("isDir"):
        return None
    if str(entry.get("uri") or "").rstrip("/") != uri.rstrip("/"):
        return None
    return entry


def _file_listing(entry: dict, simple: bool) -> list:
    """A file's listing of itself, in the listing's shape: its URI when
    ``simple``, else its entry trimmed to :data:`_LS_ENTRY_FIELDS`."""
    trimmed = {key: entry.get(key) for key in _LS_ENTRY_FIELDS}
    return [trimmed["uri"]] if simple else [trimmed]


def _admin_headers() -> dict[str, str]:
    return {"Authorization": f"Bearer {get_settings().ov_admin_key}"}


def _parse_result(response: httpx.Response) -> dict:
    """Validate an OV response and return its ``result`` payload.

    Raises :class:`OpenVikingError` on non-2xx status or an error envelope,
    carrying the OV error code and message (never the request/auth headers).
    """
    try:
        body = response.json()
    except ValueError:
        body = None

    if response.is_success and isinstance(body, dict) and body.get("status") == "ok":
        return body.get("result")

    code = None
    message = f"OpenViking returned HTTP {response.status_code}"
    if isinstance(body, dict) and isinstance(body.get("error"), dict):
        err = body["error"]
        code = err.get("code")
        message = err.get("message") or message
    raise OpenVikingError(message, status_code=response.status_code, code=code)


# The store version the pinned SDK (openviking_sdk 0.1.25) is written for. The
# store refuses request fields it does not know (extra="forbid"), so a store
# older than this may reject some of BERIL's requests: prod once ran 0.4.15
# against SDK 0.1.12, and every ``read_content`` find failed. Pinned to the
# root pyproject's ``openviking==`` by a test.
EXPECTED_STORE_VERSION = "0.5.10"


def _version_tuple(version: str) -> tuple[int, ...]:
    parts = []
    for piece in version.split("."):
        digits = "".join(ch for ch in piece if ch.isdigit())
        if not digits:
            break
        parts.append(int(digits))
    return tuple(parts)


def store_version_ok(version: str | None) -> bool:
    """Whether a store reporting ``version`` is at least the expected one.
    An unknown version is not ok: it cannot be shown to be compatible."""
    if not version:
        return False
    return _version_tuple(version) >= _version_tuple(EXPECTED_STORE_VERSION)


async def store_version_report() -> dict:
    """``{store_version, expected_store_version, store_version_ok}`` from the
    store's public health check; ``store_version`` is None if unreachable."""
    try:
        version = (await ov_health()).get("version")
    except (OpenVikingError, ValueError):
        version = None
    return {
        "store_version": version,
        "expected_store_version": EXPECTED_STORE_VERSION,
        "store_version_ok": store_version_ok(version),
    }


async def ov_health() -> dict:
    """Hit the public ``GET /health`` endpoint (no auth). Returns the body."""
    settings = get_settings()
    try:
        async with httpx.AsyncClient(base_url=settings.ov_url, timeout=_TIMEOUT) as client:
            response = await client.get("/health")
            response.raise_for_status()
            return response.json()
    except httpx.HTTPError as exc:
        raise OpenVikingError(f"OpenViking health check failed: {exc}") from exc


async def register_ov_user(ov_user_id: str, role: str = "user") -> dict:
    """Register ``ov_user_id`` in the BERIL account. Returns the result payload.

    The result includes ``user_key`` (plaintext) when the OV server is not in
    key-hashing mode. Raises ``OpenVikingError`` with code ``ALREADY_EXISTS``
    (status 409) if the user already exists.
    """
    settings = get_settings()
    url = f"/api/v1/admin/accounts/{settings.ov_account_id}/users"
    try:
        async with httpx.AsyncClient(base_url=settings.ov_url, timeout=_TIMEOUT) as client:
            response = await client.post(
                url, json={"user_id": ov_user_id, "role": role}, headers=_admin_headers()
            )
    except httpx.HTTPError as exc:
        raise OpenVikingError(f"OpenViking register_user request failed: {exc}") from exc
    return _parse_result(response)


async def regenerate_ov_user_key(ov_user_id: str) -> dict:
    """Regenerate ``ov_user_id``'s API key. Returns the result (incl. ``user_key``).

    This immediately invalidates the user's previous key.
    """
    settings = get_settings()
    url = f"/api/v1/admin/accounts/{settings.ov_account_id}/users/{ov_user_id}/key"
    try:
        async with httpx.AsyncClient(base_url=settings.ov_url, timeout=_TIMEOUT) as client:
            response = await client.post(url, headers=_admin_headers())
    except httpx.HTTPError as exc:
        raise OpenVikingError(f"OpenViking regenerate_key request failed: {exc}") from exc
    return _parse_result(response)


async def ov_user_exists(ov_user_id: str) -> bool:
    """Return True if ``ov_user_id`` exists in the BERIL account.

    Informational only — not used to gate creation (avoids a TOCTOU race).
    """
    settings = get_settings()
    url = f"/api/v1/admin/accounts/{settings.ov_account_id}/users"
    try:
        async with httpx.AsyncClient(base_url=settings.ov_url, timeout=_TIMEOUT) as client:
            response = await client.get(
                url, params={"name": ov_user_id}, headers=_admin_headers()
            )
    except httpx.HTTPError as exc:
        raise OpenVikingError(f"OpenViking list_users request failed: {exc}") from exc
    users = _parse_result(response) or []
    return any(u.get("user_id") == ov_user_id for u in users)
