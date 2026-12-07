"""Tests for the optional DuckDB query log.

The switch exists for crash forensics: the 2026-12-06 abort was a heap
corruption inside DuckDB's PhysicalBlockwiseNLJoin, and the crash report
named the operator but not the statement. These tests pin the two properties
that make it useful for that: it is OFF unless asked for, and when it is on,
every statement lands in the log -- including one that fails, because the
log is written at submission, so a statement that kills the process is the
last line in the file.
"""

from __future__ import annotations

import logging

import duckdb
import pytest

from akosha.storage.duckdb_query_log import (
    QUERY_LOG_DIR_ENV,
    apply_query_log,
)


class TestDisabledByDefault:
    """The query log must cost nothing unless an operator asks for it."""

    def test_returns_none_without_the_env_var(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv(QUERY_LOG_DIR_ENV, raising=False)
        conn = duckdb.connect()
        assert apply_query_log(conn, "hot") is None

    def test_writes_no_file_without_the_env_var(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path
    ) -> None:
        monkeypatch.delenv(QUERY_LOG_DIR_ENV, raising=False)
        conn = duckdb.connect()
        apply_query_log(conn, "hot")
        conn.execute("SELECT 1").fetchall()
        assert list(tmp_path.iterdir()) == []


class TestEnabled:
    """When on, the statement must actually reach the disk."""

    def test_returns_none_without_a_connection(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path
    ) -> None:
        """The pgvector-backed store has no DuckDB connection to log."""
        monkeypatch.setenv(QUERY_LOG_DIR_ENV, str(tmp_path / "queries"))
        assert apply_query_log(None, "hot") is None

    def test_returns_the_log_path(self, monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
        target = tmp_path / "queries"
        monkeypatch.setenv(QUERY_LOG_DIR_ENV, str(target))
        conn = duckdb.connect()
        path = apply_query_log(conn, "hot")
        assert path == target / "hot_queries.log"
        assert target.is_dir()

    def test_records_every_statement(self, monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
        target = tmp_path / "queries"
        monkeypatch.setenv(QUERY_LOG_DIR_ENV, str(target))
        conn = duckdb.connect()
        path = apply_query_log(conn, "hot")

        conn.execute("CREATE TABLE t (id INTEGER)").fetchall()
        conn.execute("INSERT INTO t VALUES (1)").fetchall()
        conn.execute("SELECT * FROM t WHERE id = ?", [1]).fetchall()
        conn.close()

        body = path.read_text(encoding="utf-8")
        assert "CREATE TABLE t (id INTEGER)" in body
        assert "INSERT INTO t VALUES (1)" in body
        assert "SELECT * FROM t WHERE id = ?" in body

    def test_records_a_statement_that_fails(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path
    ) -> None:
        """The log is written at submission, so a failing statement is in it.

        That is what makes the log usable for a crash: a statement that
        kills the process is the last line, exactly like a statement that
        merely raises is here.
        """
        target = tmp_path / "queries"
        monkeypatch.setenv(QUERY_LOG_DIR_ENV, str(target))
        conn = duckdb.connect()
        path = apply_query_log(conn, "hot")

        conn.execute("CREATE TABLE t (id INTEGER PRIMARY KEY)").fetchall()
        conn.execute("INSERT INTO t VALUES (1)").fetchall()
        with pytest.raises(duckdb.ConstraintException):
            conn.execute("INSERT INTO t VALUES (1)")
        conn.close()

        body = path.read_text(encoding="utf-8")
        assert body.count("INSERT INTO t VALUES (1)") == 2

    def test_each_tier_gets_its_own_file(self, monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
        target = tmp_path / "queries"
        monkeypatch.setenv(QUERY_LOG_DIR_ENV, str(target))
        hot = duckdb.connect()
        warm = duckdb.connect()
        hot_path = apply_query_log(hot, "hot")
        warm_path = apply_query_log(warm, "warm")

        hot.execute("SELECT 1").fetchall()
        warm.execute("SELECT 2").fetchall()
        hot.close()
        warm.close()

        assert hot_path != warm_path
        assert "SELECT 1" in hot_path.read_text(encoding="utf-8")
        assert "SELECT 2" in warm_path.read_text(encoding="utf-8")


class TestFailuresAreNotFatal:
    """A diagnostic aid must never stop the server from serving."""

    def test_unusable_directory_is_survivable(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path, caplog
    ) -> None:
        # A regular file where a directory should be: mkdir must fail.
        blocker = tmp_path / "not-a-dir"
        blocker.write_text("x", encoding="utf-8")
        monkeypatch.setenv(QUERY_LOG_DIR_ENV, str(blocker / "queries"))

        conn = duckdb.connect()
        with caplog.at_level(logging.WARNING):
            assert apply_query_log(conn, "hot") is None
        assert any("continuing unlogged" in r.message for r in caplog.records)

    def test_a_connection_that_refuses_the_setting_is_survivable(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path, caplog
    ) -> None:
        monkeypatch.setenv(QUERY_LOG_DIR_ENV, str(tmp_path / "queries"))

        class _Refuses:
            def execute(self, *_args: object, **_kwargs: object) -> None:
                raise RuntimeError("no query log here")

        with caplog.at_level(logging.WARNING):
            assert apply_query_log(_Refuses(), "hot") is None
        assert any("continuing unlogged" in r.message for r in caplog.records)


class TestThePathIsBoundNotInterpolated:
    """The log path must never become part of the SQL text.

    DuckDB's SET accepts a prepared-statement parameter, so the path is
    bound rather than interpolated: there is no quoting to get wrong, and
    no injection surface even though the path comes from the environment.
    """

    def test_a_path_with_a_quote_is_taken_literally(self, monkeypatch, tmp_path) -> None:
        awkward = tmp_path / "it's queries"
        monkeypatch.setenv(QUERY_LOG_DIR_ENV, str(awkward))
        conn = duckdb.connect()
        path = apply_query_log(conn, "hot")
        assert path is not None
        assert path.name == "hot_queries.log"
        # The statement ran, and it wrote where it was told to.
        conn.execute("SELECT 1").fetchall()
        conn.close()
        assert path.exists()
        assert "SELECT 1" in path.read_text(encoding="utf-8")
