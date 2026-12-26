"""Real temporary SQLite scenarios exercising the public memory tools."""

from collections.abc import Iterator
from pathlib import Path

import pytest

from codex_memory_agent.memory import MemoryConflict, Record, TaxonomyMemory


@pytest.fixture
def memory(tmp_path: Path) -> Iterator[TaxonomyMemory]:
    with TaxonomyMemory(tmp_path / "memory.sqlite") as store:
        store.ingest([" raw ", "raw", "다른 원문"])
        yield store


def edit(
    store: TaxonomyMemory,
    action: str = "create",
    ids: tuple[int, ...] = (),
    versions: tuple[int, ...] = (),
    names: tuple[str, ...] = ("A",),
) -> Record:
    return store.call_tool(
        "edit_categories",
        {
            "expected_revision": store.snapshot()["revision"],
            "actions": [
                {
                    "action": action,
                    "category_ids": list(ids),
                    "expected_versions": list(versions),
                    "categories": [{"name": n, "definition": n + " definition"} for n in names],
                    "evidence_ids": [1],
                    "reason": "Observed raw item evidence",
                }
            ],
        },
    )


def assign(
    store: TaxonomyMemory,
    items: tuple[int, ...] = (1, 2, 3),
    category_id: int = 1,
    version: int = 1,
) -> Record:
    return store.call_tool(
        "assign_items",
        {
            "expected_revision": store.snapshot()["revision"],
            "assignments": [
                {
                    "item_id": item,
                    "category_id": category_id,
                    "category_version": version,
                    "reason": "Definition matches this raw text",
                }
                for item in items
            ],
        },
    )


def test_raw_text_and_dataset_fingerprint_survive_resume(tmp_path: Path) -> None:
    # Given immutable strings with meaningful spaces and duplicate source rows.
    path = tmp_path / "resume.sqlite"
    with TaxonomyMemory(path) as store:
        store.ingest([" raw ", "raw", "raw"])
    # When the identical unique dataset is resumed in a different order.
    with TaxonomyMemory(path) as store:
        store.ingest(["raw", " raw "])
        rows = store.call_tool("next_items", {"queue": "all"})["rows"]
    # Then stable IDs preserve both distinct raw strings.
    assert [(r["item_id"], r["raw_text"]) for r in rows] == [(1, " raw "), (2, "raw")]



@pytest.mark.parametrize(
    ("winner", "competing"),
    [
        (["alpha", "beta"], ["beta", "alpha", "alpha"]),
        (["alpha"], ["beta"]),
        (["alpha", "beta"], ["beta", "gamma"]),
        ([], ["alpha"]),
        (["alpha"], []),
        ([], []),
    ],
)
def test_concurrent_first_ingest_is_idempotent_or_rejects_other_dataset(
    tmp_path: Path, winner: list[str], competing: list[str]
) -> None:
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    path = tmp_path / "concurrent-first-ingest.sqlite"
    with TaxonomyMemory(path) as first, TaxonomyMemory(path) as second:
        assert first.db.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        assert first.snapshot()["fingerprint"] is None
        writer_ready = Event()
        contender_reached_write_gate = Event()
        coordination_failed = Event()

        def hold_first_before_fingerprint_write(statement: str) -> None:
            if statement.startswith("UPDATE state SET fingerprint="):
                writer_ready.set()
                if not contender_reached_write_gate.wait(5):
                    coordination_failed.set()

        def observe_contender_gate(statement: str) -> None:
            # The repaired path waits before reading the fingerprint. On the
            # old path the contender has already read the uncommitted winner's
            # obsolete state and is about to insert, so this also releases it.
            if statement == "BEGIN IMMEDIATE" or statement.startswith(
                ("INSERT INTO items(raw_text)", "INSERT INTO item_search")
            ):
                contender_reached_write_gate.set()

        first.db.set_trace_callback(hold_first_before_fingerprint_write)
        second.db.set_trace_callback(observe_contender_gate)
        with ThreadPoolExecutor(max_workers=2) as workers:
            winning_job = workers.submit(first.ingest, winner)
            try:
                assert writer_ready.wait(5), "first connection never acquired its transaction"
                competing_job = workers.submit(second.ingest, competing)
                winning_status = winning_job.result(timeout=10)
                if set(winner) == set(competing):
                    assert competing_job.result(timeout=10) == winning_status
                else:
                    with pytest.raises(MemoryConflict, match="Dataset fingerprint mismatch"):
                        competing_job.result(timeout=10)
            finally:
                contender_reached_write_gate.set()
        first.db.set_trace_callback(None)
        second.db.set_trace_callback(None)
        assert not coordination_failed.is_set()
        assert not first.db.in_transaction and not second.db.in_transaction
        expected = sorted(set(winner))
        state = second.snapshot()
        assert state == winning_status
        assert [row["raw_text"] for row in second.exports()["assignments"]] == expected
        assert [tuple(row) for row in second.db.execute(
            "SELECT rowid,raw_text FROM item_search ORDER BY rowid"
        )] == list(enumerate(expected, 1))
        # Both already-open connections can resume the winning fingerprint.
        assert first.ingest(winner) == second.ingest(winner) == state


def test_interrupted_first_ingest_rolls_back_items_fts_and_fingerprint(tmp_path: Path) -> None:
    import sqlite3

    path = tmp_path / "interrupted-first-ingest.sqlite"
    with TaxonomyMemory(path) as store:
        armed = False
        interrupted = False

        def arm_after_items_and_fts(statement: str) -> None:
            nonlocal armed
            if statement.startswith("UPDATE state SET fingerprint="):
                armed = True

        def interrupt_fingerprint_write() -> int:
            nonlocal armed, interrupted
            if armed:
                armed, interrupted = False, True
                return 1  # Real SQLite interruption of the final write.
            return 0

        store.db.set_trace_callback(arm_after_items_and_fts)
        store.db.set_progress_handler(interrupt_fingerprint_write, 1)
        try:
            with pytest.raises(sqlite3.OperationalError, match="interrupted"):
                store.ingest(["alpha", "beta"])
        finally:
            store.db.set_progress_handler(None, 0)
            store.db.set_trace_callback(None)
        assert interrupted
        assert not store.db.in_transaction
        assert store.snapshot()["fingerprint"] is None
        assert store.exports()["assignments"] == []
        assert store.db.execute("SELECT count(*) FROM item_search").fetchone()[0] == 0
        # A second connection can claim the untouched dataset immediately.
        with TaxonomyMemory(path) as retry:
            claimed = retry.ingest(["gamma"])
            assert store.ingest(["gamma"]) == claimed
            assert [row["raw_text"] for row in store.exports()["assignments"]] == ["gamma"]


def test_first_ingest_respects_busy_timeout_and_reuses_connection(tmp_path: Path) -> None:
    import sqlite3
    import time

    path = tmp_path / "first-ingest-busy.sqlite"
    with TaxonomyMemory(path) as writer, TaxonomyMemory(path) as contender:
        contender.db.execute("PRAGMA busy_timeout=50")
        writer.db.execute("BEGIN IMMEDIATE")
        try:
            started = time.monotonic()
            with pytest.raises(sqlite3.OperationalError, match="locked"):
                contender.ingest(["alpha"])
            assert time.monotonic() - started < 3
            assert not contender.db.in_transaction
            assert writer.db.in_transaction
        finally:
            writer.db.rollback()
        assert contender.snapshot()["fingerprint"] is None
        expected = contender.ingest(["alpha"])
        assert writer.ingest(["alpha"]) == expected
    with TaxonomyMemory(path) as reopened:
        assert reopened.ingest(["alpha"]) == expected


@pytest.mark.parametrize("populated", [False, True])
@pytest.mark.parametrize("commit_outer", [False, True])
def test_ingest_rejects_outer_write_without_ending_caller_transaction(
    tmp_path: Path, populated: bool, commit_outer: bool
) -> None:
    path = tmp_path / "outer-ingest.sqlite"
    with TaxonomyMemory(path) as store, TaxonomyMemory(path) as observer:
        if populated:
            store.ingest(["alpha"])
        original = observer.snapshot()
        store.db.execute("UPDATE state SET revision=71")
        assert store.db.in_transaction
        caller_snapshot = store.snapshot()
        assert caller_snapshot["revision"] == 71
        with pytest.raises(MemoryConflict, match="existing SQLite transaction"):
            store.ingest(["alpha"])
        assert store.db.in_transaction
        assert store.snapshot() == caller_snapshot
        assert observer.snapshot() == original
        # Only the caller can decide which revision will become durable.
        if commit_outer:
            store.db.commit()
        else:
            store.db.rollback()
        assert not store.db.in_transaction
        assert observer.snapshot()["revision"] == (71 if commit_outer else original["revision"])
        assert observer.snapshot()["fingerprint"] == original["fingerprint"]
        result = store.ingest(["alpha"])
        assert result["total"] == 1
        assert result == observer.snapshot()
        assert not store.db.in_transaction


def test_ingest_rejects_outer_read_without_ending_caller_transaction(tmp_path: Path) -> None:
    path = tmp_path / "outer-read-ingest.sqlite"
    with TaxonomyMemory(path) as reader, TaxonomyMemory(path) as writer:
        reader.db.execute("BEGIN")
        before = reader.snapshot()
        writer.ingest(["alpha"])
        with pytest.raises(MemoryConflict, match="existing SQLite transaction"):
            reader.ingest(["alpha"])
        assert reader.db.in_transaction
        assert reader.snapshot() == before
        reader.db.rollback()
        assert reader.ingest(["alpha"]) == writer.snapshot()


def test_resume_rejects_changed_dataset(memory: TaxonomyMemory) -> None:
    # Given a populated memory.
    before = memory.exports()
    # When a different dataset attempts to resume.
    with pytest.raises(MemoryConflict, match="fingerprint"):
        memory.ingest(["changed"])
    # Then persistent content is unchanged.
    assert memory.exports() == before


def test_assignment_batch_rolls_back_on_unknown_item(memory: TaxonomyMemory) -> None:
    # Given an active category and unassigned items.
    edit(memory)
    before = memory.exports()
    # When a later row in one batch is invalid.
    with pytest.raises(MemoryConflict, match="Unknown item"):
        assign(memory, items=(1, 999))
    # Then neither the earlier assignment nor its history persists.
    assert memory.exports() == before


def test_edit_batch_rolls_back_versions_revision_and_history(
    memory: TaxonomyMemory,
) -> None:
    # Given an existing category.
    edit(memory)
    before, status = memory.exports(), memory.snapshot()
    action = {
        "action": "revise",
        "category_ids": [1],
        "expected_versions": [1],
        "categories": [{"name": "updated", "definition": "updated definition"}],
        "evidence_ids": [1],
        "reason": "revision evidence",
    }
    # When the second edit uses a now-obsolete version in the same transaction.
    with pytest.raises(MemoryConflict, match="version conflict"):
        memory.call_tool("edit_categories", {"expected_revision": 1, "actions": [action, action]})
    # Then no part of either edit remains.
    assert (memory.exports(), memory.snapshot()) == (before, status)


def test_revision_invalidates_audits_in_other_categories(
    memory: TaxonomyMemory,
) -> None:
    # Given completed audits spanning two categories.
    edit(memory)
    edit(memory, names=("B",))
    assign(memory, items=(1, 2))
    assign(memory, items=(3,), category_id=2)
    memory.call_tool("review_control", {"action": "begin"})
    assign(memory, items=(1, 2))
    assign(memory, items=(3,), category_id=2)
    # When only category A is revised.
    edit(memory, "revise", (1,), (1,), ("A revised",))
    # Then all audits expire but only A's memberships are stale.
    status = memory.snapshot()
    assert (status["needs_review"], status["stale"], status["stage"]) == (
        3,
        2,
        "building",
    )
    assert len(memory.exports()["category_versions"]) == 3


@pytest.mark.parametrize(
    ("operation", "sources", "names"),
    [("merge", (1, 2), ("combined",)), ("split", (1,), ("left", "right"))],
)
def test_merge_and_split_queue_affected_memberships(
    memory: TaxonomyMemory,
    operation: str,
    sources: tuple[int, ...],
    names: tuple[str, ...],
) -> None:
    # Given assigned source categories.
    edit(memory)
    edit(memory, names=("B",))
    assign(memory, items=(1, 2))
    assign(memory, items=(3,), category_id=2)
    # When category topology changes.
    edit(memory, operation, sources, tuple(1 for _ in sources), names)
    # Then retired-source memberships are explicitly returned for reconsideration.
    rows = memory.call_tool("next_items", {"queue": "work"})["rows"]
    expected = [1, 2, 3] if operation == "merge" else [1, 2]
    assert [row["item_id"] for row in rows] == expected
    assert all(row["stale"] == 1 for row in rows)


def test_finalize_refuses_incomplete_global_review(memory: TaxonomyMemory) -> None:
    # Given all assignments but only a partial final audit.
    edit(memory)
    assign(memory)
    memory.call_tool("review_control", {"action": "begin"})
    assign(memory, items=(1, 2))
    # When finalization is requested.
    with pytest.raises(MemoryConflict, match="Exhaustive"):
        memory.call_tool("review_control", {"action": "finalize"})
    # Then the remaining item stays visible for review.
    assert [r["item_id"] for r in memory.call_tool("next_items", {"queue": "review"})["rows"]] == [
        3
    ]


def test_finalize_freezes_assignments_until_reopen(memory: TaxonomyMemory) -> None:
    # Given an exhaustively audited and finalized taxonomy.
    edit(memory)
    assign(memory)
    memory.call_tool("review_control", {"action": "begin"})
    assign(memory)
    memory.call_tool("review_control", {"action": "finalize"})
    # When an assignment attempts to change a frozen result.
    with pytest.raises(MemoryConflict, match="frozen"):
        assign(memory, items=(1,))
    # Then completion remains persisted.
    assert memory.snapshot()["complete"] is True


def test_reopen_resets_audits(memory: TaxonomyMemory) -> None:
    # Given a finalized memory.
    edit(memory)
    assign(memory)
    memory.call_tool("review_control", {"action": "begin"})
    assign(memory)
    memory.call_tool("review_control", {"action": "finalize"})
    # When explicitly reopened.
    result = memory.call_tool("review_control", {"action": "reopen"})
    # Then a fresh exhaustive review is required.
    assert (result["complete"], result["needs_review"], result["phase"]) == (
        False,
        3,
        "discovery",
    )


@pytest.mark.parametrize("mode", ["literal", "fts"])
def test_search_pagination_reports_exhaustive_total(memory: TaxonomyMemory, mode: str) -> None:
    # Given two exact raw strings matching the term.
    # When retrieving one result at a time.
    first = memory.call_tool("search_memory", {"mode": mode, "query": "raw", "limit": 1})
    second = memory.call_tool(
        "search_memory", {"mode": mode, "query": "raw", "limit": 1, "offset": 1}
    )
    # Then total exposes the untruncated scope and pages are distinct.
    assert (first["total"], second["total"]) == (2, 2)
    assert first["rows"][0]["item_id"] != second["rows"][0]["item_id"]


def test_worker_thread_can_write_while_main_reads(memory: TaxonomyMemory) -> None:
    # Given memory constructed by the notebook's main thread.
    from concurrent.futures import ThreadPoolExecutor

    edit(memory)
    # When the background executor writes and the main thread polls progress.
    with ThreadPoolExecutor(max_workers=1) as worker:
        future = worker.submit(assign, memory)
        snapshots = [memory.snapshot() for _ in range(10)]
        result = future.result()
    # Then cross-thread access succeeds and each read sees a complete transaction.
    assert result["pending"] == 0
    assert all(status["pending"] in (0, 3) for status in snapshots)


def test_category_evidence_available_in_current_and_version_exports(
    memory: TaxonomyMemory,
) -> None:
    # Given an evidence-backed category.
    edit(memory)
    # When its definition is revised.
    edit(memory, "revise", (1,), (1,), ("revised",))
    # Then both definitions retain their raw evidence IDs for replay.
    versions = memory.exports()["category_versions"]
    assert [(r["version"], r["evidence_ids"]) for r in versions] == [(1, [1]), (2, [1])]
    assert memory.call_tool("read_categories", {})["rows"][0]["evidence_ids"] == [1]


def test_review_refuses_unseen_items(memory: TaxonomyMemory) -> None:
    # Given all raw items remain unassigned.
    # When a final review is requested.
    with pytest.raises(MemoryConflict, match="Unassigned"):
        memory.call_tool("review_control", {"action": "begin"})
    # Then no item has disappeared from the work queue.
    assert memory.call_tool("next_items", {"queue": "work"})["total"] == 3


def test_obsolete_global_revision_rejects_assignment(memory: TaxonomyMemory) -> None:
    # Given taxonomy revision advanced after the caller observed zero.
    edit(memory)
    # When the old request arrives.
    with pytest.raises(MemoryConflict, match="Global revision"):
        memory.call_tool(
            "assign_items",
            {
                "expected_revision": 0,
                "assignments": [
                    {
                        "item_id": 1,
                        "category_id": 1,
                        "category_version": 1,
                        "reason": "old request",
                    }
                ],
            },
        )
    # Then the stale caller cannot modify membership.
    assert memory.snapshot()["pending"] == 3


def test_history_tool_paginates_prior_definitions(memory: TaxonomyMemory) -> None:
    # Given a category whose definition was revised.
    edit(memory)
    edit(memory, "revise", (1,), (1,), ("revised",))
    # When the model requests the retained first definition.
    page = memory.call_tool("read_categories", {"category_ids": [1], "history": True, "limit": 1})
    # Then the old definition and the total version count remain accessible.
    assert (page["total"], page["rows"][0]["version"], page["rows"][0]["name"]) == (
        2,
        1,
        "A",
    )


def test_k_counts_only_active_categories_with_members(memory: TaxonomyMemory) -> None:
    # Given two active categories but only one receives members.
    edit(memory)
    edit(memory, names=("empty",))
    # When items are assigned to the first category.
    result = assign(memory)
    # Then k reflects used categories while catalog size remains available.
    assert (result["k"], result["active_categories"]) == (1, 2)



def test_snapshot_occupied_category_count_matches_legacy_across_taxonomy_changes(
    tmp_path: Path,
) -> None:
    path = tmp_path / "occupied.sqlite"
    legacy = (
        "SELECT count(*) FROM categories c WHERE active=1 AND EXISTS "
        "(SELECT 1 FROM items i WHERE i.category_id=c.category_id)"
    )
    with TaxonomyMemory(path) as store:
        assert store.snapshot()["k"] == 0
        store.ingest(["a", "b", "c", "d", "e"])

        def check(k: int, active: int, pending: int) -> None:
            snapshot = store.snapshot()
            assert (snapshot["k"], snapshot["active_categories"], snapshot["pending"]) == (
                k, active, pending,
            )
            assert snapshot["k"] == store.db.execute(legacy).fetchone()[0]

        check(0, 0, 5)
        edit(store, names=("A",))
        edit(store, names=("B",))
        edit(store, names=("unused",))
        check(0, 3, 5)
        assign(store, items=(1, 2), category_id=1)
        assign(store, items=(3,), category_id=2)
        check(2, 3, 2)
        # Stale memberships still count when their category remains active.
        edit(store, "revise", (2,), (1,), ("B revised",))
        check(2, 3, 2)
        # Retired categories retain stale assignments, but do not count toward k.
        edit(store, "split", (1,), (1,), ("left", "right"))
        check(1, 4, 2)
        assign(store, items=(1, 2), category_id=4)
        check(2, 4, 2)
        before = store.snapshot()
    with TaxonomyMemory(path) as resumed:
        assert resumed.snapshot() == before
        assert resumed.snapshot()["k"] == resumed.db.execute(legacy).fetchone()[0]

def test_taxonomy_edit_preserves_audit_history_but_invalidates_review(
    memory: TaxonomyMemory,
) -> None:
    # Given all items audited at revision one.
    edit(memory)
    assign(memory)
    memory.call_tool("review_control", {"action": "begin"})
    assign(memory)
    # When a new category advances the global taxonomy revision.
    edit(memory, names=("new category",))
    # Then old audit stamps remain readable while every item requires review.
    rows = memory.call_tool("next_items", {"queue": "review"})["rows"]
    assert len(rows) == 3
    assert {row["audit_revision"] for row in rows} == {1}
    assert memory.snapshot()["revision"] == 2


def test_page_budget_preserves_all_raw_strings_across_offsets(tmp_path: Path) -> None:
    # Given rows whose combined JSON exceeds a page, including one oversized row.
    import json

    texts = ["a" * 70_000, "b" * 35_000, "c" * 35_000, "d" * 100]
    with TaxonomyMemory(tmp_path / "large.sqlite") as store:
        store.ingest(texts)
        pages = []
        offset = 0
        # When every page is fetched using the explicit continuation offset.
        while offset is not None:
            page = store.call_tool("next_items", {"queue": "all", "offset": offset})
            pages.append(page)
            offset = page["next_offset"]
    # Then no raw characters or items are lost and large singleton rows are explicit.
    assert [row["raw_text"] for page in pages for row in page["rows"]] == texts
    assert all(
        len(json.dumps(page, ensure_ascii=True)) <= 60_000
        or (page["oversized"] is True and len(page["rows"]) == 1)
        for page in pages
    )
    assert pages[0]["oversized"] is True
    assert len(pages) == 3


@pytest.mark.parametrize("mode", ["literal", "fts"])
def test_category_search_replaces_obsolete_definition(memory: TaxonomyMemory, mode: str) -> None:
    # Given a category with an old searchable definition.
    edit(memory, names=("stable",))
    # When only its definition is revised while its name stays the same.
    memory.call_tool(
        "edit_categories",
        {
            "expected_revision": 1,
            "actions": [
                {
                    "action": "revise",
                    "category_ids": [1],
                    "expected_versions": [1],
                    "categories": [{"name": "stable", "definition": "currentmeaning"}],
                    "evidence_ids": [1],
                    "reason": "Updated semantic boundary",
                }
            ],
        },
    )
    # Then current definition search succeeds and obsolete terms disappear.
    current = memory.call_tool(
        "search_memory",
        {"target": "categories", "mode": mode, "query": "currentmeaning"},
    )
    obsolete = memory.call_tool(
        "search_memory", {"target": "categories", "mode": mode, "query": "definition"}
    )
    assert (current["total"], obsolete["total"]) == (1, 0)
    assert current["rows"][0]["version"] == 2


@pytest.mark.parametrize("mode", ["literal", "fts"])
@pytest.mark.parametrize(
    ("operation", "sources", "names"),
    [
        ("merge", (1, 2), ("replacement",)),
        ("split", (1,), ("replacement1", "replacement2")),
    ],
)
def test_category_search_excludes_retired_categories(
    memory: TaxonomyMemory,
    mode: str,
    operation: str,
    sources: tuple[int, ...],
    names: tuple[str, ...],
) -> None:
    # Given source categories with searchable names and definitions.
    edit(memory, names=("retiring",))
    edit(memory, names=("other",))
    # When merge or split retires a source.
    edit(memory, operation, sources, tuple(1 for _ in sources), names)
    # Then neither lexical nor FTS search returns the retired definition.
    result = memory.call_tool(
        "search_memory", {"target": "categories", "mode": mode, "query": "retiring"}
    )
    assert result["total"] == 0
    assert memory.call_tool("read_categories", {"history": True, "category_ids": [1]})["total"] == 2


def test_exports_preserve_generic_raw_values_and_assignment_provenance(
    memory: TaxonomyMemory,
) -> None:
    # Given exact source strings assigned to an evidence-backed category.
    edit(memory)
    assign(memory)
    # When a downstream consumer exports assignments.
    assignments = memory.exports()["assignments"]
    # Then raw values and versioned decisions are usable without domain adapters.
    assert [row["raw_text"] for row in assignments] == [" raw ", "raw", "다른 원문"]
    assert all(
        row["category_name"] == "A"
        and row["category_version"] == 1
        and row["reason"] == "Definition matches this raw text"
        and "node_name" not in row
        for row in assignments
    )


def test_second_connection_rejects_an_obsolete_taxonomy_revision(tmp_path: Path) -> None:
    # Given two clients that opened the same persisted dataset.
    path = tmp_path / "shared.sqlite"
    with TaxonomyMemory(path) as writer, TaxonomyMemory(path) as reader:
        writer.ingest(["one"])
        reader.ingest(["one"])
        old_revision = reader.snapshot()["revision"]
        edit(writer)
        # When the second client submits its obsolete decision.
        with pytest.raises(MemoryConflict, match="Global revision"):
            reader.call_tool(
                "assign_items",
                {
                    "expected_revision": old_revision,
                    "assignments": [
                        {
                            "item_id": 1,
                            "category_id": 1,
                            "category_version": 1,
                            "reason": "Decision based on an obsolete catalog",
                        }
                    ],
                },
            )
        # Then the shared item remains pending with no assignment audit event.
        assert writer.snapshot()["pending"] == 1
        assert [change["kind"] for change in writer.exports()["changes"]] == ["create"]



def test_snapshot_keeps_one_wal_view_across_connections(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "atomic-snapshot.sqlite"
    with TaxonomyMemory(path) as writer, TaxonomyMemory(path) as reader:
        writer.ingest(["one"])
        reader.ingest(["one"])
        assert reader.db.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        before = reader.snapshot()
        original_state = reader._state
        changed = False

        def interleave() -> Record:
            nonlocal changed
            state = original_state()
            if not changed:
                changed = True
                edit(writer)
                assign(writer, items=(1,))
            return state

        with monkeypatch.context() as patch:
            patch.setattr(reader, "_state", interleave)
            during = reader.snapshot()
        assert changed
        assert during == before
        assert not reader.db.in_transaction
        assert reader.snapshot() == writer.snapshot()
        assert reader.snapshot()["revision"] == 1
        assert reader.snapshot()["pending"] == 0


def test_page_total_and_rows_share_one_wal_view(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "atomic-page.sqlite"
    with TaxonomyMemory(path) as writer, TaxonomyMemory(path) as reader:
        writer.ingest(["one"])
        edit(writer)
        reader.ingest(["one"])
        original_rows = reader._rows
        changed = False

        def interleave(sql: str, params: tuple = ()) -> list[Record]:
            nonlocal changed
            if "LIMIT ? OFFSET ?" in sql and not changed:
                changed = True
                assign(writer, items=(1,))
            return original_rows(sql, params)

        with monkeypatch.context() as patch:
            patch.setattr(reader, "_rows", interleave)
            page = reader.call_tool("next_items", {"queue": "work", "limit": 1})
        assert changed
        assert page["total"] == 1
        assert [row["raw_text"] for row in page["rows"]] == ["one"]
        assert page["next_offset"] is None
        assert not reader.db.in_transaction
        fresh = reader.call_tool("next_items", {"queue": "work"})
        assert (fresh["total"], fresh["rows"], fresh["next_offset"]) == (0, [], None)


def test_exports_keep_one_wal_view_across_tables(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "atomic-export.sqlite"
    with TaxonomyMemory(path) as writer, TaxonomyMemory(path) as reader:
        writer.ingest(["one"])
        reader.ingest(["one"])
        before = reader.exports()
        original_rows = reader._rows
        changed = False

        def interleave(sql: str, params: tuple = ()) -> list[Record]:
            nonlocal changed
            rows = original_rows(sql, params)
            if sql == "SELECT * FROM categories" and not changed:
                changed = True
                edit(writer)
                assign(writer, items=(1,))
            return rows

        with monkeypatch.context() as patch:
            patch.setattr(reader, "_rows", interleave)
            during = reader.exports()
        assert changed
        assert during == before
        assert not reader.db.in_transaction
        assert reader.exports() == writer.exports()
        assert reader.exports()["categories"]


def test_exports_and_status_share_one_wal_view(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "atomic-export-status.sqlite"
    with TaxonomyMemory(path) as writer, TaxonomyMemory(path) as reader:
        writer.ingest(["one"])
        reader.ingest(["one"])
        before = reader.exports_with_snapshot()
        original_exports = reader.exports
        changed = False

        def interleave() -> Record:
            nonlocal changed
            exports = original_exports()
            if not changed:
                changed = True
                edit(writer)
                assign(writer, items=(1,))
            return exports

        with monkeypatch.context() as patch:
            patch.setattr(reader, "exports", interleave)
            during = reader.exports_with_snapshot()
        assert changed
        assert during == before
        assert not reader.db.in_transaction
        assert reader.exports_with_snapshot() == writer.exports_with_snapshot()


def test_read_failure_releases_only_its_own_transaction(
    memory: TaxonomyMemory, monkeypatch: pytest.MonkeyPatch
) -> None:
    original_rows = memory._rows

    def fail_after_state(sql: str, params: tuple = ()) -> list[Record]:
        if sql != "SELECT * FROM state":
            raise RuntimeError("synthetic read failure")
        return original_rows(sql, params)

    with monkeypatch.context() as patch:
        patch.setattr(memory, "_rows", fail_after_state)
        with pytest.raises(RuntimeError, match="synthetic read failure"):
            memory.snapshot()
    assert not memory.db.in_transaction
    before = memory.snapshot()
    # A read nested in the review/write transaction must not commit or roll it back.
    with pytest.raises(RuntimeError, match="rollback outer"):
        with memory.db:
            memory.db.execute("BEGIN IMMEDIATE")
            memory.db.execute("UPDATE state SET stage='final_review'")
            assert memory.snapshot()["stage"] == "final_review"
            assert memory.db.in_transaction
            with monkeypatch.context() as patch:
                patch.setattr(memory, "_rows", fail_after_state)
                with pytest.raises(RuntimeError, match="synthetic read failure"):
                    memory.snapshot()
            assert memory.db.in_transaction
            assert memory.snapshot()["stage"] == "final_review"
            raise RuntimeError("rollback outer")
    assert not memory.db.in_transaction
    assert memory.snapshot() == before

def test_failed_edit_leaves_category_search_consistent(memory: TaxonomyMemory) -> None:
    # Given a searchable current category.
    edit(memory, names=("original",))
    # When a later edit in the same batch fails after the first changed FTS data.
    action = {
        "action": "revise",
        "category_ids": [1],
        "expected_versions": [1],
        "categories": [{"name": "replacement", "definition": "changed meaning"}],
        "evidence_ids": [1],
        "reason": "New evidence",
    }
    with pytest.raises(MemoryConflict, match="version conflict"):
        memory.call_tool("edit_categories", {"expected_revision": 1, "actions": [action, action]})
    # Then search observes the rolled-back definition, including its FTS index.
    original = memory.call_tool(
        "search_memory",
        {
            "target": "categories",
            "mode": "fts",
            "query": "original",
        },
    )
    replacement = memory.call_tool(
        "search_memory",
        {
            "target": "categories",
            "mode": "fts",
            "query": "replacement",
        },
    )
    assert (original["total"], replacement["total"]) == (1, 0)


def test_page_budget_does_not_repeatedly_serialize_discarded_rows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import json

    original_dumps = json.dumps
    serialized_rows = 0

    def count_serialized_rows(value: object, **kwargs: object) -> str:
        nonlocal serialized_rows
        if isinstance(value, dict) and "rows" in value:
            serialized_rows += len(value["rows"])
        return original_dumps(value, **kwargs)

    # 200 moderate multilingual records exceed the serialized page budget.
    texts = [f"{i:03d} " + "검토할 원문 " * 100 for i in range(200)]
    with TaxonomyMemory(tmp_path / "budget-work.sqlite") as store:
        store.ingest(texts)
        with monkeypatch.context() as patch:
            patch.setattr(json, "dumps", count_serialized_rows)
            page = store.call_tool("next_items", {"queue": "all", "limit": 200})

        assert len(page["rows"]) == 17
        assert page["next_offset"] == 17
        assert page["oversized"] is False
        assert len(original_dumps(page, ensure_ascii=True)) <= 60_000
        # Shrinking a page must not serialize almost the entire prefix 184 times.
        assert serialized_rows <= 4 * 200


@pytest.mark.parametrize("offset", [0, 1, 9, 10, 24, 30])
@pytest.mark.parametrize("limit", [1, 7, 200])
def test_page_budget_matches_exact_largest_prefix(tmp_path: Path, offset: int, limit: int) -> None:
    import json

    # Escapes, Unicode, decimal offset boundaries, and an oversized singleton.
    texts = [f"{i:02d} " + ('한\\\"\n' * (20, 800, 2500, 12000)[i % 4]) for i in range(25)]
    with TaxonomyMemory(tmp_path / "budget-equivalence.sqlite") as store:
        store.ingest(texts)
        expected = {
            "total": 25,
            "offset": offset,
            "rows": [dict(row) for row in store.db.execute(
                "SELECT * FROM items ORDER BY item_id LIMIT ? OFFSET ?", (limit, offset)
            )],
            "next_offset": None,
            "oversized": False,
        }
        # The original public contract: largest bounded prefix, but never truncate
        # one raw record even if that singleton exceeds the budget.
        while True:
            count = len(expected["rows"])
            expected["next_offset"] = offset + count if offset + count < 25 else None
            if len(json.dumps(expected, ensure_ascii=True)) <= 60_000:
                break
            if count <= 1:
                expected["oversized"] = True
                break
            expected["rows"].pop()
        actual = store.call_tool("next_items", {"queue": "all", "offset": offset, "limit": limit})
        assert actual == expected


def test_oversized_singleton_is_serialized_only_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import json
    from unittest.mock import Mock

    with TaxonomyMemory(tmp_path / "singleton.sqlite") as store:
        store.ingest(["x" * 70_000])
        dumps = Mock(wraps=json.dumps)
        with monkeypatch.context() as patch:
            patch.setattr(json, "dumps", dumps)
            page = store.call_tool("next_items", {"queue": "all"})
        assert page["oversized"] is True
        assert len(page["rows"]) == 1
        assert dumps.call_count == 1


@pytest.mark.parametrize("tool", ["edit_categories", "assign_items", "review_control"])
@pytest.mark.parametrize("outer", ["read", "write_commit", "write_rollback"])
def test_tool_write_rejects_caller_transaction_without_ending_it(
    tmp_path: Path, tool: str, outer: str
) -> None:
    path = tmp_path / "outer-tool-write.sqlite"
    with TaxonomyMemory(path) as store, TaxonomyMemory(path) as observer:
        store.ingest(["alpha"])
        edit(store)
        assign(store, items=(1,))
        original = observer.exports_with_snapshot()

        if outer == "read":
            store.db.execute("BEGIN")
            pinned = store.exports_with_snapshot()
            # A read transaction must retain its WAL snapshot even when another
            # connection commits new data.
            edit(observer, names=("concurrent",))
            after_caller = observer.exports_with_snapshot()
            assert after_caller != pinned
        else:
            store.db.execute("BEGIN IMMEDIATE")
            store.db.execute("UPDATE items SET reason=? WHERE item_id=1", ("caller-owned write",))
            pinned = store.exports_with_snapshot()
            assert observer.exports_with_snapshot() == original
            after_caller = pinned if outer == "write_commit" else original

        def attempt_write() -> Record:
            if tool == "edit_categories":
                return edit(store, names=("new category",))
            if tool == "assign_items":
                return assign(store, items=(1,))
            return store.call_tool("review_control", {"action": "begin"})

        with pytest.raises(MemoryConflict, match="existing SQLite transaction"):
            attempt_write()
        assert store.db.in_transaction
        assert store.exports_with_snapshot() == pinned

        # The original transaction owner, not the memory tool, decides what
        # makes it to disk. After releasing it, the same public API is reusable.
        if outer == "write_commit":
            store.db.commit()
        else:
            store.db.rollback()
        assert not store.db.in_transaction
        assert store.exports_with_snapshot() == observer.exports_with_snapshot() == after_caller
        result = attempt_write()
        assert result == observer.snapshot()
        assert not store.db.in_transaction


@pytest.mark.parametrize("tool", [None, "edit_categories", "assign_items", "review_control"])
def test_rejected_mutation_does_not_pin_caller_deferred_wal_snapshot(
    tmp_path: Path, tool: str | None
) -> None:
    path = tmp_path / "deferred-guard.sqlite"
    with TaxonomyMemory(path) as caller, TaxonomyMemory(path) as writer:
        caller.ingest(["alpha"])
        edit(caller)
        assign(caller, items=(1,))
        requests = {
            "edit_categories": {
                "expected_revision": 1,
                "actions": [
                    {
                        "action": "create",
                        "category_ids": [],
                        "expected_versions": [],
                        "categories": [{"name": "new", "definition": "synthetic"}],
                        "evidence_ids": [1],
                        "reason": "Synthetic mutation",
                    }
                ],
            },
            "assign_items": {
                "expected_revision": 1,
                "assignments": [
                    {
                        "item_id": 1,
                        "category_id": 1,
                        "category_version": 1,
                        "reason": "Synthetic mutation",
                    }
                ],
            },
            "review_control": {"action": "begin"},
        }
        # Neither BEGIN DEFERRED nor in_transaction establishes a read snapshot.
        caller.db.execute("BEGIN DEFERRED")
        statements: list[str] = []
        caller.db.set_trace_callback(statements.append)
        try:
            if tool is not None:
                with pytest.raises(MemoryConflict, match="existing SQLite transaction"):
                    caller.call_tool(tool, requests[tool])
        finally:
            caller.db.set_trace_callback(None)
        assert caller.db.in_transaction

        # This commit would invalidate a snapshot accidentally pinned by the
        # rejected tool. With no tool call, the deferred write succeeds.
        edit(writer, names=("concurrent commit",))
        caller.db.execute("UPDATE items SET reason=? WHERE item_id=1", ("caller-owned write",))
        caller.db.commit()
        assert not caller.db.in_transaction
        assert writer.exports()["assignments"][0]["reason"] == "caller-owned write"
        assert statements == []


@pytest.mark.parametrize("tool", ["edit_categories", "assign_items", "review_control"])
def test_tool_write_guard_preserves_validation_without_reading_caller_transaction(
    tmp_path: Path, tool: str
) -> None:
    with TaxonomyMemory(tmp_path / "deferred-uningested.sqlite") as store:
        # Outside a caller-owned transaction, dataset validation is unchanged.
        with pytest.raises(MemoryConflict, match="Call ingest first"):
            store.call_tool(tool, {})
        store.db.execute("BEGIN DEFERRED")
        statements: list[str] = []
        store.db.set_trace_callback(statements.append)
        try:
            # Non-object arguments still fail prior to the ownership check.
            with pytest.raises(MemoryConflict, match="arguments must be an object"):
                store.call_tool(tool, [])
            # Dataset state must not be read to choose a different error from
            # within the caller's as-yet unpinned transaction.
            with pytest.raises(MemoryConflict, match="existing SQLite transaction"):
                store.call_tool(tool, {})
        finally:
            store.db.set_trace_callback(None)
        assert store.db.in_transaction
        assert statements == []
        store.db.rollback()


def test_read_tools_keep_caller_deferred_wal_snapshot(tmp_path: Path) -> None:
    path = tmp_path / "deferred-read-tools.sqlite"
    with TaxonomyMemory(path) as writer, TaxonomyMemory(path) as reader:
        writer.ingest(["alpha"])
        edit(writer)
        requests = [
            ("memory_status", {}),
            ("next_items", {"queue": "work"}),
            ("search_memory", {"mode": "literal", "query": "alpha"}),
            ("search_memory", {"mode": "fts", "query": "alpha"}),
            ("read_categories", {}),
        ]

        def read_all() -> list[Record]:
            return [reader.call_tool(name, arguments) for name, arguments in requests]

        reader.db.execute("BEGIN DEFERRED")
        before = read_all()
        assign(writer, items=(1,))
        edit(writer, names=("concurrent definition",))
        assert read_all() == before
        assert reader.db.in_transaction
        reader.db.rollback()
        after = read_all()
        assert all(old != new for old, new in zip(before, after, strict=True))
        assert not reader.db.in_transaction
