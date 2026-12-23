import json
from pathlib import Path

import pytest

from observatory_context.config import (
    DOCS_TARGET_URI,
    LEGACY_DOCS_TARGET_URI,
    ContextConfig,
)
from observatory_context.ingest import (
    FAILED_INGEST_MARKER,
    MANIFEST_FILENAME,
    ingest_all,
    ingest_changed,
    ingest_docs,
    ingest_project,
    ingest_projects,
)


class FakeClient:
    """Stands in for the pinned ``openviking.SyncHTTPClient``.

    Signatures mirror the real ones — keyword-only extras, no ``reason`` —
    so a call the real client would reject fails here too. A fake that
    accepted ``reason=`` is how a 0.4.22 signature change shipped unnoticed.
    """

    def __init__(self) -> None:
        self.added: list[tuple[str, str]] = []
        self.add_options: list[dict | None] = []
        self.removed: list[tuple[str, bool]] = []
        self.wait_count = 0
        self.task_targets: dict[str, str | None] = {}

    def add_resource(
        self,
        path: str,
        to: str | None = None,
        parent: str | None = None,
        wait: bool = False,
        timeout: float | None = None,
        options: dict | None = None,
    ):
        self.added.append((path, to))
        self.add_options.append(options)
        # As the real store answers a queued ingest: a task to check later.
        task_id = f"task-{len(self.task_targets)}"
        self.task_targets[task_id] = to
        return {"status": "success", "task_id": task_id, "root_uri": to}

    def get_task(self, task_id: str):
        return {"status": "completed", "result": {"status": "success"}}

    def wait_processed(self):
        self.wait_count += 1

    def rm(self, uri: str, recursive: bool = False):
        self.removed.append((uri, recursive))



def write(path: Path, text: str = "x") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def make_config(repo_root: Path) -> ContextConfig:
    return ContextConfig(repo_root=repo_root)


def test_ingest_all_adds_project_and_docs(tmp_path: Path) -> None:
    write(tmp_path / "projects" / "demo" / "README.md", "# Demo\n")
    write(tmp_path / "docs" / "pitfalls.md", "# Pitfalls\n")
    client = FakeClient()

    ingest_all(make_config(tmp_path), client)

    targets = [target for _, target in client.added]
    assert "viking://resources/projects/demo/" in targets
    assert f"{DOCS_TARGET_URI}pitfalls/" in targets
    assert client.wait_count == 1


def test_ingest_changed_skips_unchanged_then_ingests_modified(tmp_path: Path) -> None:
    readme = tmp_path / "projects" / "demo" / "README.md"
    write(readme, "# Demo\n")
    config = make_config(tmp_path)
    client = FakeClient()

    ingest_changed(config, client)
    client.added.clear()
    ingest_changed(config, client)
    assert client.added == []

    write(readme, "# Demo changed\n")
    ingest_changed(config, client)

    assert [target for _, target in client.added] == [
        "viking://resources/projects/demo/",
    ]


def test_ingest_changed_removes_deleted_project(tmp_path: Path) -> None:
    project = tmp_path / "projects" / "demo"
    write(project / "README.md", "# Demo\n")
    config = make_config(tmp_path)
    client = FakeClient()

    ingest_changed(config, client)
    client.added.clear()
    project.joinpath("README.md").unlink()
    project.rmdir()
    ingest_changed(config, client)

    assert client.removed == [("viking://resources/projects/demo/", True)]
    assert client.added == []


def test_ingest_projects_uploads_only_listed_projects(tmp_path: Path) -> None:
    write(tmp_path / "projects" / "alpha" / "README.md", "# A\n")
    write(tmp_path / "projects" / "beta" / "README.md", "# B\n")
    write(tmp_path / "projects" / "gamma" / "README.md", "# G\n")
    client = FakeClient()

    ingest_projects(make_config(tmp_path), client, ["alpha", "beta"])

    targets = [target for _, target in client.added]
    assert "viking://resources/projects/alpha/" in targets
    assert "viking://resources/projects/beta/" in targets
    assert "viking://resources/projects/gamma/" not in targets
    assert client.wait_count == 1


def test_ingest_project_keeps_other_pending_changes_visible_to_changed(tmp_path: Path) -> None:
    write(tmp_path / "projects" / "alpha" / "README.md", "# A\n")
    write(tmp_path / "projects" / "beta" / "README.md", "# B\n")
    write(tmp_path / "docs" / "pitfalls.md", "# P\n")
    config = make_config(tmp_path)
    ingest_all(config, FakeClient())

    # Edit beta and the central doc, then ingest ONLY alpha.
    write(tmp_path / "projects" / "beta" / "README.md", "# B changed\n")
    write(tmp_path / "docs" / "pitfalls.md", "# P changed\n")
    ingest_project(config, FakeClient(), "alpha")

    followup = FakeClient()
    ingest_changed(config, followup)
    targets = [target for _, target in followup.added]

    assert "viking://resources/projects/beta/" in targets
    assert f"{DOCS_TARGET_URI}pitfalls/" in targets
    # alpha was just ingested; its manifest entry is current, so it is not re-done.
    assert "viking://resources/projects/alpha/" not in targets


def test_ingest_docs_keeps_pending_project_changes_visible_to_changed(tmp_path: Path) -> None:
    write(tmp_path / "projects" / "alpha" / "README.md", "# A\n")
    write(tmp_path / "docs" / "pitfalls.md", "# P\n")
    config = make_config(tmp_path)
    ingest_all(config, FakeClient())

    write(tmp_path / "projects" / "alpha" / "README.md", "# A changed\n")
    ingest_docs(config, FakeClient())

    followup = FakeClient()
    ingest_changed(config, followup)
    targets = [target for _, target in followup.added]

    assert "viking://resources/projects/alpha/" in targets


def test_ingest_all_with_limit_ingests_first_n_projects_and_skips_docs(tmp_path: Path) -> None:
    for name in ("alpha", "beta", "gamma"):
        write(tmp_path / "projects" / name / "README.md", f"# {name}\n")
    write(tmp_path / "docs" / "pitfalls.md", "# Pitfalls\n")
    client = FakeClient()

    ingest_all(make_config(tmp_path), client, limit=2)

    targets = [target for _, target in client.added]
    assert "viking://resources/projects/alpha/" in targets
    assert "viking://resources/projects/beta/" in targets
    assert "viking://resources/projects/gamma/" not in targets
    assert f"{DOCS_TARGET_URI}pitfalls/" not in targets


def test_ingest_all_with_limit_writes_partial_manifest_so_changed_picks_up_remainder(
    tmp_path: Path,
) -> None:
    for name in ("alpha", "beta", "gamma"):
        write(tmp_path / "projects" / name / "README.md", f"# {name}\n")
    config = make_config(tmp_path)

    ingest_all(config, FakeClient(), limit=2)
    followup = FakeClient()
    ingest_changed(config, followup)

    targets = [target for _, target in followup.added]
    assert "viking://resources/projects/gamma/" in targets
    assert "viking://resources/projects/alpha/" not in targets
    assert "viking://resources/projects/beta/" not in targets


def test_ingest_sends_no_reason(tmp_path: Path) -> None:
    """A ``reason`` makes the store run an LLM memory-extraction commit per
    file on one shared, strictly ordered session; a large ingest made it spin
    (2.1M requeues on dev). Nothing reads those memories, so none is sent."""
    write(tmp_path / "projects" / "alpha" / "README.md", "# A\n")
    write(tmp_path / "docs" / "pitfalls.md", "# P\n")
    client = FakeClient()

    ingest_all(make_config(tmp_path), client)

    assert client.add_options and all(
        "reason" not in (options or {}) for options in client.add_options
    )


def test_ingest_ignores_related_projects_in_beril_yaml(tmp_path: Path) -> None:
    """The pinned client has no relations API, so ``related_projects`` is not
    turned into links — ingest must not reach for one."""
    write(tmp_path / "projects" / "alpha" / "README.md", "# A\n")
    write(
        tmp_path / "projects" / "alpha" / "beril.yaml",
        "project_id: alpha\nrelated_projects:\n  - beta\n",
    )
    write(tmp_path / "projects" / "beta" / "README.md", "# B\n")
    client = FakeClient()

    ingest_projects(make_config(tmp_path), client, ["alpha"])

    assert [to for _, to in client.added] == ["viking://resources/projects/alpha/"]


def test_ingest_changed_with_limit_caps_project_targets(tmp_path: Path) -> None:
    for name in ("alpha", "beta", "gamma"):
        write(tmp_path / "projects" / name / "README.md", f"# {name}\n")
    config = make_config(tmp_path)
    client = FakeClient()

    ingest_changed(config, client, limit=2)

    targets = [target for _, target in client.added]
    project_targets = [t for t in targets if t.startswith("viking://resources/projects/")]
    assert len(project_targets) == 2
    assert project_targets == [
        "viking://resources/projects/alpha/",
        "viking://resources/projects/beta/",
    ]




# --- retiring the pre-house-account docs root -------------------------------


class OrderedClient(FakeClient):
    """Records every call in order, to check cleanup comes after processing."""

    def __init__(self) -> None:
        super().__init__()
        self.events: list[str] = []

    def add_resource(self, path: str, to: str | None = None, **kwargs):
        self.events.append(f"add {to}")
        return super().add_resource(path, to, **kwargs)

    def wait_processed(self):
        self.events.append("wait")
        super().wait_processed()

    def rm(self, uri: str, recursive: bool = False):
        self.events.append(f"rm {uri}")
        super().rm(uri, recursive)


def _seed_manifest(config: ContextConfig, entries: dict) -> None:
    path = config.state_dir / MANIFEST_FILENAME
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(entries), encoding="utf-8")


def test_ingest_docs_retires_the_legacy_root_after_processing(tmp_path: Path) -> None:
    """The cutover is "run --docs once": the old root is deleted, recursively,
    and only once the new copies are written and processed — the docs are
    never missing from both roots."""
    write(tmp_path / "docs" / "pitfalls.md", "# Pitfalls\n")
    client = OrderedClient()

    ingest_docs(make_config(tmp_path), client)

    assert (LEGACY_DOCS_TARGET_URI, True) in client.removed
    legacy = client.events.index(f"rm {LEGACY_DOCS_TARGET_URI}")
    assert client.events.index(f"add {DOCS_TARGET_URI}pitfalls/") < legacy
    assert client.events.index("wait") < legacy


def test_ingest_docs_reconciles_legacy_manifest_entries_away(tmp_path: Path) -> None:
    """Old-root entries the manifest recorded are removed and dropped from the
    manifest; project entries are left untouched."""
    write(tmp_path / "docs" / "pitfalls.md", "# Pitfalls\n")
    config = make_config(tmp_path)
    project_uri = "viking://resources/projects/demo/"
    legacy_uri = f"{LEGACY_DOCS_TARGET_URI}pitfalls/"
    _seed_manifest(config, {legacy_uri: {"x": "1"}, project_uri: {"x": "2"}})
    client = FakeClient()
    ingest_docs(config, client)

    assert (legacy_uri, True) in client.removed
    saved = json.loads((config.state_dir / MANIFEST_FILENAME).read_text())
    assert legacy_uri not in saved
    assert saved[project_uri] == {"x": "2"}
    assert f"{DOCS_TARGET_URI}pitfalls/" in saved


def test_ingest_docs_leaves_the_legacy_root_when_ingest_fails(tmp_path: Path) -> None:
    write(tmp_path / "docs" / "pitfalls.md", "# Pitfalls\n")

    class Failing(FakeClient):
        def add_resource(self, *args, **kwargs):
            raise RuntimeError("backend down")

    client = Failing()
    with pytest.raises(RuntimeError):
        ingest_docs(make_config(tmp_path), client)

    assert client.removed == []


def test_ingest_all_retires_the_legacy_root(tmp_path: Path) -> None:
    write(tmp_path / "projects" / "demo" / "README.md", "# Demo\n")
    write(tmp_path / "docs" / "pitfalls.md", "# Pitfalls\n")
    client = FakeClient()

    ingest_all(make_config(tmp_path), client)

    assert (LEGACY_DOCS_TARGET_URI, True) in client.removed


def test_ingest_all_with_limit_skips_docs_and_their_cleanup(tmp_path: Path) -> None:
    """A limited run writes no docs, so it has no business retiring the old root."""
    write(tmp_path / "projects" / "demo" / "README.md", "# Demo\n")
    write(tmp_path / "docs" / "pitfalls.md", "# Pitfalls\n")
    client = FakeClient()

    ingest_all(make_config(tmp_path), client, limit=1)

    assert all(uri != LEGACY_DOCS_TARGET_URI for uri, _ in client.removed)


def test_ingest_docs_removes_legacy_manifest_entries_only_after_processing(
    tmp_path: Path,
) -> None:
    """Regression (Codex, #441): manifest-driven deletes ran before the wait,
    so a cutover could briefly leave a doc in neither root."""
    write(tmp_path / "docs" / "pitfalls.md", "# Pitfalls\n")
    config = make_config(tmp_path)
    legacy_uri = f"{LEGACY_DOCS_TARGET_URI}pitfalls/"
    _seed_manifest(config, {legacy_uri: {"x": "1"}})
    client = OrderedClient()

    ingest_docs(config, client)

    assert client.events.index("wait") < client.events.index(f"rm {legacy_uri}")


def test_ingest_all_removes_stale_entries_only_after_processing(tmp_path: Path) -> None:
    write(tmp_path / "projects" / "demo" / "README.md", "# Demo\n")
    write(tmp_path / "docs" / "pitfalls.md", "# Pitfalls\n")
    config = make_config(tmp_path)
    legacy_uri = f"{LEGACY_DOCS_TARGET_URI}pitfalls/"
    _seed_manifest(config, {legacy_uri: {"x": "1"}})
    client = OrderedClient()

    ingest_all(config, client)

    assert client.events.index("wait") < client.events.index(f"rm {legacy_uri}")


def test_ingest_changed_removes_retired_docs_only_after_processing(tmp_path: Path) -> None:
    """Regression (Codex, #441): on a machine whose manifest predates the house
    account, ``--changed`` sees each house-account doc as new and each retired-
    root doc as removed — and deleted the old copies before the replacements
    were processed."""
    write(tmp_path / "docs" / "pitfalls.md", "# Pitfalls\n")
    config = make_config(tmp_path)
    legacy_uri = f"{LEGACY_DOCS_TARGET_URI}pitfalls/"
    _seed_manifest(config, {legacy_uri: {"x": "1"}})
    client = OrderedClient()

    ingest_changed(config, client)

    assert f"add {DOCS_TARGET_URI}pitfalls/" in client.events
    assert client.events.index("wait") < client.events.index(f"rm {legacy_uri}")


# --- task outcomes: only a target whose task landed is recorded -------------

_PARTIAL = {
    "status": "completed",
    "result": {
        "status": "partial",
        "import_complete": False,
        "failed_files": [{"path": "notebooks/big.ipynb", "error": "parse error"}],
    },
}


class TaskClient(FakeClient):
    """Answers ``get_task`` with ``outcomes[target]`` (default: completed,
    success)."""

    def __init__(self, outcomes: dict | None = None) -> None:
        super().__init__()
        self.outcomes = outcomes or {}

    def get_task(self, task_id: str):
        target = self.task_targets[task_id]
        return self.outcomes.get(target, super().get_task(task_id))


def _saved(config: ContextConfig) -> dict:
    return json.loads((config.state_dir / MANIFEST_FILENAME).read_text())


def _marked_failed(config: ContextConfig, uri: str) -> bool:
    return FAILED_INGEST_MARKER in _saved(config).get(uri, {})


ALPHA = "viking://resources/projects/alpha/"
BETA = "viking://resources/projects/beta/"


def test_a_partly_ingested_project_is_reported_and_not_recorded(tmp_path: Path) -> None:
    """Regression (OpenViking 0.5.5+): a directory import whose files partly
    fail to parse completes its task with a "partial" result. Recorded as
    current, ``--changed`` would never retry it."""
    write(tmp_path / "projects" / "alpha" / "README.md", "# A\n")
    write(tmp_path / "projects" / "beta" / "README.md", "# B\n")
    config = make_config(tmp_path)
    client = TaskClient({BETA: _PARTIAL})

    failed = ingest_all(config, client)

    assert set(failed) == {BETA}
    assert "only partly ingested" in failed[BETA] and "notebooks/big.ipynb" in failed[BETA]
    saved = _saved(config)
    assert ALPHA in saved and not _marked_failed(config, ALPHA) and _marked_failed(config, BETA)

    # The next --changed run retries beta, and only beta.
    client.outcomes.clear()
    client.added.clear()
    assert ingest_changed(config, client) == {}
    assert [target for _, target in client.added if target.startswith("viking://resources/projects/")] == [BETA]
    assert BETA in _saved(config)


@pytest.mark.parametrize(
    ("task", "reason"),
    [
        ({"status": "failed", "error": "VLM quota exhausted"}, "VLM quota exhausted"),
        ({"status": "cancelled"}, "task cancelled"),
        ({"status": "running"}, "still running"),
        (None, "no record"),
    ],
)
def test_a_project_whose_task_did_not_complete_is_marked_failed(tmp_path: Path, task, reason) -> None:
    """Marked failed, not the old entry: the store may now hold the partial
    copy, and the old entry could match unchanged sources and stop the retry."""
    write(tmp_path / "projects" / "alpha" / "README.md", "# A changed\n")
    config = make_config(tmp_path)
    _seed_manifest(config, {ALPHA: {"README.md": "old"}})
    client = TaskClient()
    client.get_task = lambda task_id: task  # type: ignore[method-assign]

    failed = ingest_projects(config, client, ["alpha"])

    assert reason in failed[ALPHA]
    assert _saved(config)[ALPHA] == {FAILED_INGEST_MARKER: failed[ALPHA]}


def test_the_legacy_docs_root_stays_until_every_doc_lands(tmp_path: Path) -> None:
    """A doc that did not land in the new root may exist only in the old one."""
    write(tmp_path / "docs" / "pitfalls.md", "# Pitfalls\n")
    config = make_config(tmp_path)
    doc = f"{DOCS_TARGET_URI}pitfalls/"
    client = TaskClient({doc: _PARTIAL})

    failed = ingest_docs(config, client)

    assert set(failed) == {doc}
    assert (LEGACY_DOCS_TARGET_URI, True) not in client.removed
    assert _marked_failed(config, doc)


def test_an_unchanged_project_that_fails_to_reingest_is_still_retried(tmp_path: Path) -> None:
    """``--all`` re-ingests a project whose sources match its last good
    ingest, and the re-ingest ends partial. Restoring the old entry would
    make it look current, and ``--changed`` would skip it; it is retried."""
    write(tmp_path / "projects" / "alpha" / "README.md", "# A\n")
    config = make_config(tmp_path)
    assert ingest_all(config, TaskClient()) == {}  # a good ingest first

    assert set(ingest_all(config, TaskClient({ALPHA: _PARTIAL}))) == {ALPHA}

    client = TaskClient()
    assert ingest_changed(config, client) == {}
    assert [t for _, t in client.added if t.startswith("viking://resources/projects/")] == [ALPHA]


def test_a_retired_doc_copy_stays_until_its_replacement_lands(tmp_path: Path) -> None:
    """``--changed`` removes the old-root copy of a doc only once the new
    copy has landed; until then the old one may be the only searchable copy,
    and its entry stays so a later run still removes it."""
    write(tmp_path / "docs" / "pitfalls.md", "# Pitfalls\n")
    config = make_config(tmp_path)
    legacy = f"{LEGACY_DOCS_TARGET_URI}pitfalls/"
    doc = f"{DOCS_TARGET_URI}pitfalls/"
    _seed_manifest(config, {legacy: {"x": "1"}})

    client = TaskClient({doc: _PARTIAL})
    assert set(ingest_changed(config, client)) == {doc}
    assert (legacy, True) not in client.removed
    assert legacy in _saved(config) and _marked_failed(config, doc)

    client = TaskClient()
    assert ingest_changed(config, client) == {}
    assert (legacy, True) in client.removed
    assert legacy not in _saved(config) and doc in _saved(config) and not _marked_failed(config, doc)


@pytest.mark.parametrize("run", ["all", "docs"])
def test_stale_retired_doc_entries_wait_for_their_replacement(tmp_path: Path, run) -> None:
    write(tmp_path / "docs" / "pitfalls.md", "# Pitfalls\n")
    config = make_config(tmp_path)
    legacy = f"{LEGACY_DOCS_TARGET_URI}pitfalls/"
    doc = f"{DOCS_TARGET_URI}pitfalls/"
    _seed_manifest(config, {legacy: {"x": "1"}})
    client = TaskClient({doc: _PARTIAL})

    (ingest_all if run == "all" else ingest_docs)(config, client)

    assert client.removed == []  # neither the entry nor the whole old root
    assert legacy in _saved(config)


def test_a_submission_the_store_gave_no_task_for_is_not_recorded(tmp_path: Path) -> None:
    write(tmp_path / "projects" / "alpha" / "README.md", "# A\n")
    config = make_config(tmp_path)

    class NoTask(FakeClient):
        def add_resource(self, path, to=None, **kwargs):
            super().add_resource(path, to, **kwargs)
            return {"root_uri": to}

    failed = ingest_projects(config, NoTask(), ["alpha"])

    assert "no task to check" in failed[ALPHA]
    assert _marked_failed(config, ALPHA)


def test_a_failed_project_deleted_before_its_retry_is_still_removed(tmp_path: Path) -> None:
    """The store may hold part of a failed ingest. If the project is then
    deleted, the next ``--changed`` must remove that content; a manifest
    that forgot the target would leave it searchable for good."""
    import shutil

    write(tmp_path / "projects" / "alpha" / "README.md", "# A\n")
    config = make_config(tmp_path)
    assert set(ingest_all(config, TaskClient({ALPHA: _PARTIAL}))) == {ALPHA}

    shutil.rmtree(tmp_path / "projects" / "alpha")
    client = TaskClient()
    assert ingest_changed(config, client) == {}

    assert (ALPHA, True) in client.removed
    assert ALPHA not in _saved(config)
