from __future__ import annotations

import sqlite3
import sys
import threading
from collections.abc import Callable
from contextlib import closing
from pathlib import Path

import pytest

from codex_memory_agent import AgentStateError, MemoryConflict, TaxonomyAgent
from codex_memory_agent.transport import JSON, CodexConnection, Message, TurnCancelled


def mapping(value: JSON) -> Message:
    assert isinstance(value, dict)
    return value


def rows(value: JSON) -> list[Message]:
    assert isinstance(value, list)
    return [mapping(row) for row in value]


class MemoryDrivenConnection(CodexConnection):
    """In-process model substitute exercising the real SQLite tool contract."""

    def __init__(self, mode: str = "complete") -> None:
        self.mode = mode
        self.calls = 0
        self.was_closed = False
        self.entered = threading.Event()
        self.revised = False
        self.unread_attempts: list[JSON] = []

    def run_turn(
        self,
        prompt: str,
        dynamic_tools: list[Message],
        tool_handler: Callable[[str, Message], JSON],
        model: str | None = None,
        timeout: float = 300,
        cancel_event: threading.Event | None = None,
        on_event: Callable[[Message], None] | None = None,
    ) -> str:
        self.calls += 1
        status = mapping(tool_handler("memory_status", {}))
        if self.mode == "stall":
            return "No decisions."
        if self.mode == "block":
            self.entered.set()
            assert cancel_event is not None
            assert cancel_event.wait(timeout=5)
            raise TurnCancelled("Stopped")
        if status["active_categories"] == 0:
            tool_handler(
                "edit_categories",
                {
                    "expected_revision": status["revision"],
                    "actions": [
                        {
                            "action": "create",
                            "category_ids": [],
                            "expected_versions": [],
                            "categories": [
                                {"name": "Writing", "definition": "Produce written material."}
                            ],
                            "evidence_ids": [1],
                            "reason": "The first original is a writing task.",
                        }
                    ],
                },
            )
            status = mapping(tool_handler("memory_status", {}))
        category = rows(mapping(tool_handler("read_categories", {}))["rows"])[0]
        if status["phase"] == "review" and self.mode == "revise" and not self.revised:
            tool_handler("review_control", {"action": "reopen"})
            tool_handler(
                "edit_categories",
                {
                    "expected_revision": status["revision"],
                    "actions": [
                        {
                            "action": "revise",
                            "category_ids": [category["category_id"]],
                            "expected_versions": [category["version"]],
                            "categories": [
                                {
                                    "name": "Writing",
                                    "definition": "Create or edit written material.",
                                }
                            ],
                            "evidence_ids": [1],
                            "reason": "Refine the boundary after review.",
                        }
                    ],
                },
            )
            self.revised = True
            status = mapping(tool_handler("memory_status", {}))
            category = rows(mapping(tool_handler("read_categories", {}))["rows"])[0]
        if self.mode == "unread":
            self.unread_attempts.append(
                tool_handler(
                    "assign_items",
                    {
                        "expected_revision": status["revision"],
                        "assignments": [
                            {
                                "item_id": 1,
                                "category_id": category["category_id"],
                                "category_version": category["version"],
                                "reason": "Unread attempt.",
                            }
                        ],
                    },
                )
            )
        queue = "review" if status["phase"] == "review" else "work"
        items = rows(mapping(tool_handler("next_items", {"queue": queue, "limit": 200}))["rows"])
        assignments: list[JSON] = [
            {
                "item_id": item["item_id"],
                "category_id": category["category_id"],
                "category_version": category["version"],
                "reason": "The original requires writing.",
            }
            for item in items
        ]
        response = mapping(
            tool_handler(
                "assign_items",
                {
                    "expected_revision": status["revision"],
                    "assignments": assignments,
                },
            )
        )
        assert "error" not in response
        return "Decisions saved."

    def close(self) -> None:
        self.was_closed = True


def test_run_returns_results_after_all_item_final_review(tmp_path: Path) -> None:
    # Given
    connection = MemoryDrivenConnection()
    with TaxonomyAgent(connection) as agent:
        # When
        result = agent.run(["Write reports", "Write manuals"], "Group writing", directory=tmp_path)
        # Then
        assert mapping(result["status"])["complete"] is True
        assert mapping(result["status"])["reviewed"] == 2
        assert connection.calls == 2
        assert {row["raw_text"] for row in rows(result["assignments"])} == {
            "Write reports",
            "Write manuals",
        }
        assert result["k"] == 1


def test_same_raw_strings_and_prompt_resume_without_model_calls(tmp_path: Path) -> None:
    # Given
    connection = MemoryDrivenConnection()
    with TaxonomyAgent(connection) as agent:
        agent.run([" Write reports ", "Write manuals"], "Group writing", directory=tmp_path)
        previous_database = agent.database
        # When
        result = agent.run(
            ["Write manuals", " Write reports ", "Write manuals"],
            "Group writing",
            directory=tmp_path,
        )
        # Then
        assert agent.database == previous_database
        assert connection.calls == 2
        assert mapping(result["status"])["complete"] is True
        assert {row["raw_text"] for row in rows(result["assignments"])} == {
            " Write reports ",
            "Write manuals",
        }


@pytest.mark.parametrize(
    "texts,prompt", [(["Write reports"], "By output"), (["write reports"], "By purpose")]
)
def test_changed_input_gets_separate_empty_taxonomy(
    tmp_path: Path, texts: list[str], prompt: str
) -> None:
    # Given
    with TaxonomyAgent(MemoryDrivenConnection()) as agent:
        agent.prepare(["Write reports"], "By purpose", directory=tmp_path)
        previous_database = agent.database
        # When
        state = agent.prepare(texts, prompt, directory=tmp_path)
        # Then
        assert agent.database != previous_database
        assert state["pending"] == 1
        assert state["active_categories"] == 0
        assert state["k"] == 0


@pytest.mark.parametrize(
    "failure,error,message",
    [
        ("open", sqlite3.OperationalError, "unable to open database file"),
        ("ingest", MemoryConflict, "Dataset fingerprint mismatch"),
    ],
)
def test_failed_prepare_keeps_previous_job(
    tmp_path: Path, failure: str, error: type[Exception], message: str
) -> None:
    with TaxonomyAgent(MemoryDrivenConnection()) as probe:
        probe.prepare(["Write manuals"], "Group writing", directory=tmp_path)
        candidate = probe.database
        assert candidate is not None
    if failure == "open":
        candidate.rename(candidate.with_suffix(".saved"))
        candidate.mkdir()  # A directory occupies the expected database path.
    else:
        with closing(sqlite3.connect(candidate)) as db, db:
            db.execute("UPDATE state SET fingerprint='different-dataset'")

    with TaxonomyAgent(MemoryDrivenConnection()) as agent:
        previous = agent.run(["Write reports"], "Group writing", directory=tmp_path)
        previous_path = agent.database
        with pytest.raises(error, match=message):
            agent.prepare(["Write manuals"], "Group writing", directory=tmp_path)

        assert agent.status() == previous["status"]
        assert agent.results() == previous
        assert agent.wait() == previous
        assert agent.database == previous_path
        recovered = agent.prepare(["Write letters"], "Group writing", directory=tmp_path)
        assert recovered["pending"] == 1
        assert agent.database != previous_path


def test_wait_propagates_stall_without_claiming_completion(tmp_path: Path) -> None:
    # Given
    with TaxonomyAgent(MemoryDrivenConnection("stall")) as agent:
        agent.start(["Write reports"], "Group work", directory=tmp_path)
        # When
        with pytest.raises(AgentStateError, match="no persisted progress"):
            agent.wait(timeout=5)
        # Then
        assert agent.status()["complete"] is False
        assert agent.status()["pending"] == 1
        assert agent.status()["turns"] == 3
        assert str(agent.status()["error"]).startswith("AgentStateError:")


def test_each_turn_must_fetch_originals_before_assigning(tmp_path: Path) -> None:
    # Given
    connection = MemoryDrivenConnection("unread")
    with TaxonomyAgent(connection) as agent:
        # When
        result = agent.run(["Write reports"], "Group work", directory=tmp_path)
        # Then
        assert len(connection.unread_attempts) == 2
        assert all("error" in mapping(response) for response in connection.unread_attempts)
        assert mapping(result["status"])["complete"] is True


def test_category_search_does_not_mark_items_as_read(tmp_path: Path) -> None:
    # Given
    with TaxonomyAgent(MemoryDrivenConnection()) as agent:
        agent.prepare(["Write reports"], "Group work", directory=tmp_path)
        agent._handle_tool(
            "edit_categories",
            {
                "expected_revision": 0,
                "actions": [
                    {
                        "action": "create",
                        "category_ids": [],
                        "expected_versions": [],
                        "categories": [
                            {"name": "Writing", "definition": "Produce written material."}
                        ],
                        "evidence_ids": [1],
                        "reason": "Example evidence.",
                    }
                ],
            },
        )
        # When
        response = agent._handle_tool(
            "search_memory", {"target": "categories", "query": "Writing", "mode": "literal"}
        )
        # Then
        assert len(rows(response["rows"])) == 1
        assert agent._seen_items == set()


def test_item_search_allows_read_before_assign(tmp_path: Path) -> None:
    # Given
    with TaxonomyAgent(MemoryDrivenConnection()) as agent:
        agent.prepare(["Write reports"], "Group work", directory=tmp_path)
        # When
        response = agent._handle_tool(
            "search_memory", {"target": "items", "query": "reports", "mode": "literal"}
        )
        # Then
        assert len(rows(response["rows"])) == 1
        assert agent._seen_items == {1}


def test_revision_restarts_review_against_new_category_version(tmp_path: Path) -> None:
    # Given
    connection = MemoryDrivenConnection("revise")
    with TaxonomyAgent(connection) as agent:
        # When
        result = agent.run(["Write reports", "Write manuals"], "Group work", directory=tmp_path)
        # Then
        assert connection.calls == 3
        assert mapping(result["status"])["complete"] is True
        assert mapping(result["status"])["reviewed"] == 2
        assert {row["category_version"] for row in rows(result["assignments"])} == {2}


def test_stop_preserves_incomplete_results(tmp_path: Path) -> None:
    # Given
    connection = MemoryDrivenConnection("block")
    with TaxonomyAgent(connection) as agent:
        agent.start(["Write reports"], "Group work", directory=tmp_path)
        assert connection.entered.wait(timeout=5)
        # When
        stopped = agent.stop(timeout=5)
        # Then
        assert stopped["running"] is False
        assert stopped["complete"] is False
        assert mapping(agent.wait()["status"])["pending"] == 1


def test_wait_timeout_does_not_cancel_active_job(tmp_path: Path) -> None:
    # Given
    connection = MemoryDrivenConnection("block")
    with TaxonomyAgent(connection) as agent:
        agent.start(["Write reports"], "Group work", directory=tmp_path)
        assert connection.entered.wait(timeout=5)
        # When
        with pytest.raises(TimeoutError):
            agent.wait(timeout=0)
        # Then
        assert agent.running
        assert not agent._cancel.is_set()


@pytest.mark.parametrize("own_connection", [False, True])
def test_context_manager_respects_connection_ownership(own_connection: bool) -> None:
    # Given
    connection = MemoryDrivenConnection()
    # When
    with TaxonomyAgent(connection, own_connection=own_connection) as agent:
        assert not agent.closed
    # Then
    assert agent.closed
    assert connection.was_closed is own_connection


def test_caller_supplied_connection_remains_open_by_default() -> None:
    # Given
    connection = MemoryDrivenConnection()
    # When
    with TaxonomyAgent(connection):
        pass
    # Then
    assert not connection.was_closed


def test_constructed_connection_is_owned(monkeypatch: pytest.MonkeyPatch) -> None:
    # Given
    connection = MemoryDrivenConnection()
    monkeypatch.setattr("codex_memory_agent.agent.CodexConnection", lambda: connection)
    # When
    with TaxonomyAgent():
        pass
    # Then
    assert connection.was_closed


def test_owned_connection_close_failure_releases_agent_resources(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    connection = MemoryDrivenConnection()
    agent = TaxonomyAgent(connection, own_connection=True)
    result = agent.run(["Write reports"], "Group writing", directory=tmp_path)
    memory = agent._memory()
    original_close = connection.close
    attempts = 0

    def fail_close() -> None:
        nonlocal attempts
        attempts += 1
        raise OSError("App Server cleanup failed")

    monkeypatch.setattr(connection, "close", fail_close)
    try:
        with pytest.raises(OSError, match="App Server cleanup failed"):
            agent.close()

        assert agent.closed
        with pytest.raises(RuntimeError, match="cannot schedule new futures"):
            agent._executor.submit(lambda: None)
        with pytest.raises(sqlite3.ProgrammingError, match="closed database"):
            memory.snapshot()
        with pytest.raises(AgentStateError):
            agent.prepare(["Write letters"], "Group writing", directory=tmp_path)
        agent.close()
        assert attempts == 1
    finally:
        monkeypatch.setattr(connection, "close", original_close)
        agent.close()

    with TaxonomyAgent(MemoryDrivenConnection()) as restored:
        resumed = restored.run(["Write reports"], "Group writing", directory=tmp_path)
        assert resumed["assignments"] == result["assignments"]
        assert mapping(resumed["status"])["complete"] is True


@pytest.mark.parametrize("own_connection", [False, True])
def test_close_timeout_leaves_running_job_intact_for_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, own_connection: bool
) -> None:
    release = threading.Event()

    class GatedConnection(MemoryDrivenConnection):
        def run_turn(
            self,
            prompt: str,
            dynamic_tools: list[Message],
            tool_handler: Callable[[str, Message], JSON],
            model: str | None = None,
            timeout: float = 300,
            cancel_event: threading.Event | None = None,
            on_event: Callable[[Message], None] | None = None,
        ) -> str:
            self.entered.set()
            assert release.wait(timeout=5)
            assert cancel_event is not None and cancel_event.is_set()
            assert mapping(tool_handler("memory_status", {}))["pending"] == 1
            raise TurnCancelled("Stopped")

    connection = GatedConnection()
    agent = TaxonomyAgent(connection, own_connection=own_connection)
    agent.start(["Write reports"], "Group writing", directory=tmp_path)
    memory = agent._memory()
    stop = agent.stop
    try:
        assert connection.entered.wait(timeout=5)
        with monkeypatch.context() as patch:
            patch.setattr(agent, "stop", lambda: stop(timeout=0))
            with pytest.raises(TimeoutError):
                agent.close()

        assert agent.running
        assert not agent.closed
        assert not connection.was_closed
        assert memory.snapshot()["pending"] == 1
        release.set()
        agent.wait(timeout=5)
        agent.close()
        assert agent.closed
        assert connection.was_closed is own_connection
        with pytest.raises(sqlite3.ProgrammingError, match="closed database"):
            memory.snapshot()
    finally:
        release.set()
        agent.close()


def test_close_propagates_worker_failure_and_releases_resources(tmp_path: Path) -> None:
    class FailingConnection(MemoryDrivenConnection):
        def run_turn(
            self,
            prompt: str,
            dynamic_tools: list[Message],
            tool_handler: Callable[[str, Message], JSON],
            model: str | None = None,
            timeout: float = 300,
            cancel_event: threading.Event | None = None,
            on_event: Callable[[Message], None] | None = None,
        ) -> str:
            self.entered.set()
            assert cancel_event is not None and cancel_event.wait(timeout=5)
            raise OSError("Worker failed during cancellation")

    connection = FailingConnection()
    agent = TaxonomyAgent(connection, own_connection=True)
    agent.start(["Write reports"], "Group writing", directory=tmp_path)
    memory = agent._memory()
    assert connection.entered.wait(timeout=5)
    with pytest.raises(OSError, match="Worker failed during cancellation"):
        agent.close()
    assert agent.closed
    assert connection.was_closed
    with pytest.raises(sqlite3.ProgrammingError, match="closed database"):
        memory.snapshot()
    agent.close()


def test_wait_requires_started_job() -> None:
    # Given
    with TaxonomyAgent(MemoryDrivenConnection()) as agent:
        # When / Then
        with pytest.raises(AgentStateError, match="Start a job"):
            agent.wait()


def test_monitor_reports_optional_dependency_install_hint(monkeypatch: pytest.MonkeyPatch) -> None:
    # Given
    monkeypatch.setitem(sys.modules, "IPython.display", None)
    with TaxonomyAgent(MemoryDrivenConnection()) as agent:
        # When / Then
        with pytest.raises(AgentStateError, match=r"codex-memory-agent\[notebook\]"):
            agent.monitor()


@pytest.mark.parametrize("target", ["items", "categories"])
@pytest.mark.parametrize("query", ["pre-flight", "owner's", '"checklist'])
def test_invalid_fts_query_can_retry_as_literal(tmp_path: Path, target: str, query: str) -> None:
    original = "The owner's pre-flight \"checklist"
    with TaxonomyAgent(MemoryDrivenConnection()) as agent:
        agent.prepare([original], "Group work", directory=tmp_path)
        agent._handle_tool(
            "edit_categories",
            {
                "expected_revision": 0,
                "actions": [
                    {
                        "action": "create",
                        "category_ids": [],
                        "expected_versions": [],
                        "categories": [{"name": "Safety", "definition": original}],
                        "evidence_ids": [1],
                        "reason": "Use the original item as evidence.",
                    }
                ],
            },
        )
        status = agent._handle_tool("memory_status", {})
        request = {"target": target, "query": query, "mode": "fts"}
        error = agent._handle_tool("search_memory", request)
        assert 'mode="literal"' in str(error["error"])
        assert error["status"] == status
        assert agent._seen_items == set()

        literal = agent._handle_tool("search_memory", {**request, "mode": "literal"})
        assert len(rows(literal["rows"])) == 1
        valid_fts = agent._handle_tool("search_memory", {**request, "query": "checklist"})
        assert valid_fts["rows"] == literal["rows"]


def test_unavailable_fts_table_is_not_a_query_error(tmp_path: Path) -> None:
    with TaxonomyAgent(MemoryDrivenConnection()) as agent:
        agent.prepare(["checklist"], "Group work", directory=tmp_path)
        agent._memory().db.execute("DROP TABLE item_search")
        with pytest.raises(sqlite3.OperationalError, match="no such table"):
            agent._handle_tool("search_memory", {"mode": "fts", "query": "checklist"})


def test_results_keeps_assignments_and_completion_in_one_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    release = threading.Event()

    class GatedConnection(MemoryDrivenConnection):
        def run_turn(
            self,
            prompt: str,
            dynamic_tools: list[Message],
            tool_handler: Callable[[str, Message], JSON],
            model: str | None = None,
            timeout: float = 300,
            cancel_event: threading.Event | None = None,
            on_event: Callable[[Message], None] | None = None,
        ) -> str:
            self.entered.set()
            assert release.wait(timeout=5)
            return super().run_turn(
                prompt, dynamic_tools, tool_handler, model, timeout, cancel_event, on_event
            )

    connection = GatedConnection()
    with TaxonomyAgent(connection) as agent:
        agent.start(["Write reports"], "Group writing", directory=tmp_path)
        try:
            assert connection.entered.wait(timeout=5)
            status = agent.status

            def finish_before_separate_status_read() -> Message:
                # The old results() exported rows before it called status().
                # Let the real worker finish exactly at that boundary.
                release.set()
                assert agent._future is not None
                agent._future.result(timeout=5)
                return status()

            with monkeypatch.context() as patch:
                patch.setattr(agent, "status", finish_before_separate_status_read)
                result = agent.results()

            assert rows(result["assignments"])[0]["category_id"] is None
            assert mapping(result["status"])["complete"] is False
            assert mapping(result["status"])["pending"] == 1
            assert result["k"] == 0
        finally:
            release.set()

        final = agent.wait(timeout=5)
        assert mapping(final["status"])["complete"] is True
        assert rows(final["assignments"])[0]["category_id"] is not None
        assert final["k"] == 1
