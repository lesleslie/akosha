"""Optional DuckDB query log, for crash forensics.

The akosha MCP server aborted on 2026-12-06 with a native heap corruption
inside DuckDB's ``PhysicalBlockwiseNLJoin``. The crash report names the
operator precisely -- the frames run through ``CrossProductExecutor`` into
``ColumnDataCollection::Scan`` -- but it does not name the *statement*,
because DuckDB does not log the statement it was executing when the process
died.

DuckDB's ``log_query_path`` setting closes that gap natively: every
statement is appended to the file **at submission**, before it runs. A
statement that raises is still logged, so a statement that *kills the
process* is the last line in the file. That is the statement to look at.

It is OFF by default. The log grows without bound, and it is only wanted
while chasing a recurrence -- a permanent query log on the hot tier would
fill a disk for a crash that may never come back.

Enable it by pointing ``AKOSHA_DUCKDB_QUERY_LOG_DIR`` at a directory::

    AKOSHA_DUCKDB_QUERY_LOG_DIR=/tmp/akosha-duckdb-queries

Each tier writes its own file there (``hot_queries.log``,
``warm_queries.log``), so the two connections do not interleave their
statements. The setting is logged once per connection, so an operator reading
the server log can tell whether the query log on disk came from a logged run
or from a crash dump collected without it.
"""

from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import Any, Protocol

logger = logging.getLogger(__name__)


class Executable(Protocol):
    """The slice of a DuckDB connection this module needs.

    The substrate's connection is a lock-serialized wrapper, not a raw
    ``DuckDBPyConnection``, so the parameter is typed by what this module
    actually calls rather than by the concrete class -- which is private to
    oneiric and would change under us.
    """

    def execute(self, sql: str, parameters: list[Any], /) -> object:
        """Run one parameterised statement.

        Positional-only: DuckDB names its own parameters ``query`` and
        ``parameters``, and a named parameter here would make the raw
        ``DuckDBPyConnection`` incompatible with this protocol.
        """
        ...


#: Environment variable naming the directory the query logs go to.
QUERY_LOG_DIR_ENV = "AKOSHA_DUCKDB_QUERY_LOG_DIR"


def apply_query_log(conn: Executable | None, source: str) -> Path | None:
    """Point DuckDB's query log at a file when the env var asks for it.

    Args:
        conn: The DuckDB connection to log. The substrate's serialized
            connection wrapper satisfies :class:`Executable`. ``None`` means
            there is no DuckDB connection to log -- the pgvector-backed store
            has none -- and is not an error.
        source: A short label for this connection ("hot", "warm"), used to
            name the log file so the two tiers stay apart.

    Returns:
        The log file's path, or ``None`` when the query log is off, there is
        no connection, or it could not be enabled.
    """
    if conn is None:
        return None

    raw = os.environ.get(QUERY_LOG_DIR_ENV)
    if not raw:
        return None

    directory = Path(raw).expanduser()
    try:
        directory.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        # A diagnostic aid must never stop the server from serving.
        logger.warning(
            "duckdb query log requested but %s is unusable (%s); continuing unlogged",
            directory,
            exc,
        )
        return None

    log_path = directory / f"{source}_queries.log"
    try:
        # The path is BOUND, not interpolated. DuckDB's SET accepts a
        # prepared-statement parameter, so the log path never becomes part
        # of the SQL text -- there is no quoting to get wrong and no
        # injection surface even though the path comes from the
        # environment.
        conn.execute("SET log_query_path = ?", [str(log_path)])
    except Exception as exc:  # noqa: BLE001, RUF100 - background_task: optional DuckDB query logging is best-effort and continues unlogged
        logger.warning(
            "duckdb query log could not be enabled on the %s connection (%s); continuing unlogged",
            source,
            exc,
        )
        return None

    logger.info(
        "duckdb query log ENABLED on the %s connection; statements in %s",
        source,
        log_path,
    )
    return log_path


__all__ = ["QUERY_LOG_DIR_ENV", "Executable", "apply_query_log"]
