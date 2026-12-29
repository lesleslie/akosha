"""Akosha universal memory aggregation MCP tools.

This module provides MCP tool implementations for cross-system memory intelligence,
including semantic search, analytics, anomaly detection, and knowledge graph queries.

All tools are organized into categories and registered with the FastMCP registry.
Tools use validation schemas to ensure input safety and provide clear error messages.

Example:
    >>> from akosha.mcp.tools import register_all_tools
    >>> from mcp_common.fastmcp import FastMCP
    >>> app = FastMCP("my-app")
    >>> register_all_tools(app, embedding_service, analytics_service, graph_builder)
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from akosha.mcp.tools.tool_registry import FastMCPToolRegistry
    from akosha.processing.analytics import TimeSeriesAnalytics
    from akosha.processing.embeddings import EmbeddingService
    from akosha.processing.knowledge_graph import KnowledgeGraphBuilder
    from akosha.processing.rerank import RerankStage

from akosha.mcp.validation import (
    AddEvalMetricRequest,
    AnalyzeTrendsRequest,
    CorrelateSystemsRequest,
    DetectAnomaliesRequest,
    FindPathRequest,
    GenerateBatchEmbeddingsRequest,
    GenerateEmbeddingRequest,
    GetSystemMetricsRequest,
    QueryKnowledgeGraphRequest,
    SearchAllSystemsRequest,
    is_eval_metric_name,
    validate_request,
)
from akosha.observability import record_counter
from akosha.processing.relevance_decay import apply_relevance_decay
from akosha.processing.rerank import resolve_rerank_stage
from akosha.security import require_auth


def register_akosha_tools(
    registry: FastMCPToolRegistry,
    embedding_service: EmbeddingService | None = None,
    analytics_service: TimeSeriesAnalytics | None = None,
    graph_builder: KnowledgeGraphBuilder | None = None,
    hot_store: Any | None = None,
    rerank_stage: RerankStage | None = None,
) -> None:
    """Register all Akosha MCP tools.

    This is the main entry point for tool registration, orchestrating the
    registration of all tool categories (embedding, search, analytics, graph, system).

    Note: the historical ``changepoint_analytics`` parameter and
    ``analyze_changepoints`` tool were removed in 2026-09-26 (they
    queried KV-backed time-series data via pytrendy).

    Args:
        registry: FastMCPToolRegistry instance for tool registration
        embedding_service: Embedding generation service for semantic search.
            When ``None`` (e.g. lite mode), embedding + search tools are skipped.
        analytics_service: Time-series analytics service for trend analysis.
            When ``None`` (e.g. lite mode), analytics tools are skipped.
        graph_builder: Knowledge graph builder for relationship queries.
            When ``None`` (e.g. lite mode), knowledge-graph tools are skipped.
        hot_store: Optional HotStore for ``akosha_search_all_systems`` to query. When
            ``None`` (lite mode / CI), ``akosha_search_all_systems`` falls back to an
            informational result instead of crashing.
        rerank_stage: Optional configured rerank stage for the search pipeline.
            When ``None``, the stage is resolved from layered config (a
            pass-through while the ranker populator is deferred).

    Example:
        >>> from mcp_common.fastmcp import FastMCP
        >>> from akosha.processing.embeddings import get_embedding_service
        >>> from akosha.processing.analytics import TimeSeriesAnalytics
        >>> from akosha.processing.knowledge_graph import KnowledgeGraphBuilder
        >>>
        >>> app = FastMCP("akosha")
        >>> register_akosha_tools(
        ...     app,
        ...     get_embedding_service(),
        ...     TimeSeriesAnalytics(),
        ...     KnowledgeGraphBuilder(),
        ... )
    """
    register_embedding_tools(registry, embedding_service)
    register_search_tools(
        registry, embedding_service, hot_store=hot_store, rerank_stage=rerank_stage
    )
    register_analytics_tools(registry, analytics_service)
    register_graph_tools(registry, graph_builder)


def register_embedding_tools(
    registry: FastMCPToolRegistry,
    embedding_service: EmbeddingService | None,
) -> None:
    """Register embedding generation tools.

    Registers tools for generating semantic embeddings from text using
    the local AI model (all-MiniLM-L6-v2). Supports both single text
    and batch processing.

    Args:
        registry: FastMCP tool registry instance
        embedding_service: Embedding generation service

    Tools registered:
        - akosha_generate_embedding: Generate embedding for single text
        - akosha_generate_batch_embeddings: Generate embeddings for multiple texts
    """
    logger = logging.getLogger(__name__)

    if embedding_service is None:
        logger.warning(
            "Skipping embedding tool registration: embedding_service is None "
            "(likely lite mode). akosha_generate_embedding and akosha_generate_batch_embeddings "
            "will be unavailable."
        )
        return

    from akosha.mcp.tools.tool_registry import ToolCategory, ToolMetadata

    @registry.register(
        ToolMetadata(
            name="akosha_generate_embedding",
            description="Generate semantic embedding for text using local AI model",
            category=ToolCategory.SEARCH,
            examples=[
                {
                    "text": "how to implement JWT authentication in FastAPI",
                    "description": "Generate a fleet-width (1024-dim) vector embedding",
                }
            ],
        )
    )
    async def akosha_generate_embedding(
        text: str,
    ) -> dict[str, Any]:
        """Generate semantic embedding for text.

        Creates a semantic vector embedding using the Oneiric hybrid
        embedding chain (OpenAI ``text-embedding-3-large`` at the fleet
        width of 1024 dimensions by default). The embedding captures
        semantic meaning of the text for similarity search and retrieval.

        There is no local ONNX/MiniLM model and no mock fallback: the
        service reports ``mode: real`` only when a backend probed
        successfully.

        Args:
            text: Input text to embed. Should be a meaningful phrase or sentence.
                Longer texts may be truncated internally. Empty strings will
                produce zero embeddings.

        Returns:
            dict[str, Any]: Embedding result containing:
                - text (str): Original input text
                - embedding_dim (int): Dimension of embedding vector (fleet width, 1024)
                - embedding (list[float]): Embedding vector as list
                - mode (str): "real" if using actual model, "fallback" if using mock

        Raises:
            ValueError: If text is empty or validation fails. This is handled
                by the validate_request wrapper.

        Example:
            >>> result = await akosha_generate_embedding(
            ...     "how to implement JWT authentication in FastAPI"
            ... )
            >>> embedding = result["embedding"]
            >>> len(embedding)
            1024
            >>> result["mode"]
            'real'
        """
        # Validate input
        params = validate_request(GenerateEmbeddingRequest, text=text)
        text = params.text

        logger.info(f"Generating embedding for text: {text[:50]}...")

        embedding = await embedding_service.generate_embedding(text)

        return {
            "text": text,
            "embedding_dim": len(embedding),
            "embedding": embedding.tolist(),
            "mode": "real" if embedding_service.is_available() else "fallback",
        }

    @registry.register(
        ToolMetadata(
            name="akosha_generate_batch_embeddings",
            description="Generate embeddings for multiple texts at once",
            category=ToolCategory.SEARCH,
        )
    )
    async def akosha_generate_batch_embeddings(
        texts: list[str],
        batch_size: int = 32,
    ) -> dict[str, Any]:
        """Generate embeddings for multiple texts.

        Efficiently processes multiple texts in batches for better throughput.
        Uses the same active embedding backend as ``akosha_generate_embedding``
        with vectorized operations for improved performance.

        Args:
            texts: List of input texts to embed. Each text will be processed
                independently. Empty list returns empty results.
            batch_size: Number of texts to process in each batch. Default is 32.
                Larger batches may be more efficient but use more memory.
                Recommended range: 8-128.

        Returns:
            dict[str, Any]: Batch embedding result containing:
                - count (int): Number of embeddings generated
                - embedding_dim (int): Dimension of each embedding (fleet width, 1024)
                - embeddings (list[list[float]]): List of embedding vectors
                - mode (str): "real" or "fallback" mode indicator

        Raises:
            ValueError: If texts is empty or batch_size is invalid.

        Example:
            >>> result = await akosha_generate_batch_embeddings(
            ...     texts=["hello world", "goodbye moon"],
            ...     batch_size=16
            ... )
            >>> result["count"]
            2
            >>> len(result["embeddings"][0])
            1024
        """
        # Validate input
        params = validate_request(
            GenerateBatchEmbeddingsRequest, texts=texts, batch_size=batch_size
        )
        texts = params.texts
        batch_size = params.batch_size

        logger.info(f"Generating batch embeddings for {len(texts)} texts")

        embeddings = await embedding_service.generate_batch_embeddings(
            texts=texts,
            batch_size=batch_size,
        )

        return {
            "count": len(embeddings),
            "embedding_dim": len(embeddings[0]) if embeddings else 0,
            "embeddings": [emb.tolist() for emb in embeddings],
            "mode": "real" if embedding_service.is_available() else "fallback",
        }


def register_search_tools(
    registry: FastMCPToolRegistry,
    embedding_service: EmbeddingService | None,
    hot_store: Any | None = None,
    rerank_stage: RerankStage | None = None,
) -> None:
    """Register cross-system search tools.

    Registers tools for searching across all system memories using semantic
    similarity backed by the optional ``HotStore``. When ``hot_store`` is
    ``None`` (lite mode / CI), ``akosha_search_all_systems`` returns an
    informational fallback rather than crashing.

    Args:
        registry: FastMCP tool registry instance
        embedding_service: Embedding generation service for query encoding
        hot_store: Optional HotStore for vector retrieval. When ``None``,
            ``akosha_search_all_systems`` returns a single informational fallback
            row instead of a crash. Defaults to ``None``.
        rerank_stage: Optional configured rerank stage. When ``None``, the
            stage is resolved from layered config. The stage is a
            documented pass-through while the ranker populator is deferred.

    Tools registered:
        - akosha_search_all_systems: Semantic search across all system memories
    """
    logger = logging.getLogger(__name__)

    if embedding_service is None:
        logger.warning(
            "Skipping search tool registration: embedding_service is None "
            "(likely lite mode). akosha_search_all_systems will be unavailable."
        )
        return

    stage = rerank_stage if rerank_stage is not None else resolve_rerank_stage()

    from akosha.mcp.tools.tool_registry import ToolCategory, ToolMetadata

    @registry.register(
        ToolMetadata(
            name="akosha_search_all_systems",
            description="Search across all system memories using semantic similarity",
            category=ToolCategory.SEARCH,
            examples=[
                {
                    "query": "how to implement JWT authentication",
                    "limit": 10,
                    "description": "Find conversations about JWT auth across all systems",
                }
            ],
        )
    )
    @require_auth
    async def akosha_search_all_systems(
        query: str,
        limit: int = 10,
        threshold: float = 0.7,
        system_id: str | None = None,
    ) -> dict[str, Any]:
        """Search across all system memories.

        Performs semantic search across all ingested system memories to find
        conversations similar to the query. Uses vector embeddings to match
        meaning rather than just keywords.

        Note: Currently returns mock results until the hot store is fully
        implemented. The query embedding is generated but not yet used
        for actual retrieval.

        Args:
            query: Search query text. Natural language queries work best.
                Example: "how to implement JWT authentication"
            limit: Maximum number of results to return. Default is 10.
                Higher values may impact performance. Recommended range: 1-100.
            threshold: Minimum similarity score for results (0-1). Default is 0.7.
                Higher thresholds return only more similar results. Not yet used.
            system_id: Optional filter to search only a specific system.
                If None, searches across all systems. Not yet used.

        Returns:
            dict[str, Any]: Search results containing:
                - query (str): Original search query
                - total_results (int): Number of results found
                - results (list[dict]): List of result objects, each containing:
                    - system_id (str): Source system identifier
                    - conversation_id (str): Conversation identifier
                    - content (str): Relevant content snippet
                    - similarity (float): Raw semantic similarity score (0-1)
                    - score (float | None): Ranking score after the shared
                      per-category relevance half-life factor
                      (``similarity * decay_factor``, or the fused ``score``
                      decayed when Phase 2 fusion supplies one)
                    - timestamp (str): ISO timestamp of conversation
                    - decay_policy_id (str): Shared half-life id that ranked
                      this row (e.g. ``sessions-5d``)
                    - decay_factor (float): Computed ``0.5 ** (age /
                      half_life)`` factor applied to this row. Ranking only:
                      decay never removes or expires a row.
                - mode (str): "real" or "fallback" embedding mode
                - rerank (dict): Rerank stage metadata —
                  ``{"model": str, "applied": bool, "reordered": bool}``.
                  ``applied`` and ``reordered`` are False while the rerank
                  populator is deferred and the stage passes candidates
                  through unchanged.

        Raises:
            ValueError: If query is empty or validation fails.
            PermissionError: If authentication fails (via @require_auth).

        Example:
            >>> result = await akosha_search_all_systems(
            ...     query="JWT authentication best practices",
            ...     limit=5,
            ...     threshold=0.8
            ... )
            >>> result["total_results"]
            5
            >>> top_result = result["results"][0]
            >>> top_result["similarity"]
            0.92
        """
        # Validate input
        params = validate_request(
            SearchAllSystemsRequest,
            query=query,
            limit=limit,
            threshold=threshold,
            system_id=system_id,
        )
        query = params.query
        limit = params.limit
        threshold = params.threshold
        system_id = params.system_id

        logger.info(f"Searching all systems: query='{query}', limit={limit}")

        # Generate the query embedding and normalise to list[float] for DuckDB.
        query_vec = await embedding_service.generate_embedding(query)
        query_embedding = query_vec.tolist() if hasattr(query_vec, "tolist") else list(query_vec)

        mode = "fallback"
        raw_results: list[dict[str, Any]] = []
        if hot_store is not None:
            try:
                # Filter to websocket invocations (system_id="mahavishnu"); ignore
                # user-supplied system_id so the operator query always hits the
                # websocket corpus. (Sub-plan C of
                # docs/plans/2026-08-29-akosha-websocket-search.md)
                raw_results = await hot_store.search_similar(
                    query_embedding=query_embedding,
                    system_id="mahavishnu",
                    limit=limit,
                    threshold=threshold,
                )
            except Exception as exc:  # noqa: BLE001, RUF100 - mcp_tool_handler: hot-store query failure falls back to empty search results
                logger.warning("akosha_search_all_systems: hot_store query failed: %s", exc)
                mode = "fallback"

        # Relevance half-life decay (Phase 3, REQ-FLEETMEM-003): a ranking
        # score factor applied after retrieval/fusion and before the rerank
        # stage truncates to ``top_k``. It multiplies the score only and never
        # removes a row — see akosha/processing/relevance_decay.py for the
        # ordering and the shared Oneiric policy table. Applied to the raw
        # rows so a record's own metadata can select a shared category.
        decayed_results = apply_relevance_decay(raw_results)
        results = [
            {
                "system_id": r["system_id"],
                "conversation_id": r["conversation_id"],
                "content": r["content"],
                "similarity": r.get("similarity"),
                "score": r.get("score"),
                "timestamp": (
                    r["timestamp"].isoformat()
                    if hasattr(r["timestamp"], "isoformat")
                    else r["timestamp"]
                ),
                "decay_policy_id": r["decay_policy_id"],
                "decay_factor": r["decay_factor"],
            }
            for r in decayed_results
        ]
        # Only flip ``mode`` to ``"real"`` when we actually surfaced rows.
        # Empty result sets are indistinguishable from "store online but no
        # data" — treat as informational.
        if results:
            mode = "real"

        if not results:
            # Informational fallback — never return the hard-coded mock.
            # Decayed like any other row so every returned row carries its
            # half-life id and factor.
            results = apply_relevance_decay(
                [
                    {
                        "system_id": "mahavishnu",
                        "conversation_id": "none",
                        "content": (
                            "No websocket invocations indexed yet. Ensure the "
                            "WebSocketInvocationsSubscriber is enabled and "
                            "Mahavishnu has emitted audit rows."
                        ),
                        "similarity": None,
                        "timestamp": datetime.now(UTC).isoformat(),
                    }
                ]
            )

        # Rerank stage (fleet standardisation §3.4): pass-through today, but
        # the stage boundary and its observability fields are always present.
        outcome = await stage.rerank(query, results, top_k=limit)
        results = outcome.candidates

        return {
            "query": query,
            "total_results": len(results),
            "results": results,
            "mode": mode,
            "rerank": outcome.metadata(),
        }


def register_analytics_tools(
    registry: FastMCPToolRegistry,
    analytics_service: TimeSeriesAnalytics | None,
) -> None:
    """Register analytics tools.

    Registers tools for time-series analytics including trend analysis,
    anomaly detection, and cross-system correlation analysis.

    Note: the historical ``analyze_changepoints`` tool (pytrendy-backed
    changepoint detection over KV-backed time-series data) was removed in
    2026-09-26.

    Args:
        registry: FastMCP tool registry instance
        analytics_service: Time-series analytics service. When ``None`` (e.g.
            lite mode where the lifespan skips construction), no analytics
            tools are registered and a warning is logged.

    Tools registered:
        - akosha_get_system_metrics: Get available metrics and statistics
        - akosha_analyze_trends: Analyze trends for a metric over time (single linear slope)
        - akosha_detect_anomalies: Detect statistical anomalies in metrics
        - akosha_correlate_systems: Analyze correlations between systems
        - akosha_add_eval_metric: Post a per-(adapter, fixture) eval pass rate
    """
    logger = logging.getLogger(__name__)

    if analytics_service is None:
        logger.warning(
            "Skipping analytics tool registration: analytics_service is None "
            "(likely lite mode). akosha_detect_anomalies, akosha_analyze_trends, akosha_correlate_systems, "
            "and akosha_get_system_metrics will be unavailable."
        )
        return

    from akosha.mcp.tools.tool_registry import ToolCategory, ToolMetadata

    @registry.register(
        ToolMetadata(
            name="akosha_get_system_metrics",
            description="Get metrics and statistics for all systems",
            category=ToolCategory.ANALYTICS,
        )
    )
    @require_auth
    async def akosha_get_system_metrics(
        time_range_days: int = 30,
    ) -> dict[str, Any]:
        """Get system metrics.

        Retrieves a list of all available metrics being tracked across systems,
        along with summary statistics for the specified time range.

        Args:
            time_range_days: Time range in days to look back for metrics.
                Default is 30 days. Determines which metrics are considered
                "active" based on recent data.

        Returns:
            dict[str, Any]: System metrics containing:
                - time_range_days (int): Requested time range
                - total_metrics (int): Number of available metrics
                - metric_names (list[str]): List of metric names being tracked

        Raises:
            ValueError: If time_range_days is invalid.

        Example:
            >>> metrics = await akosha_get_system_metrics(time_range_days=7)
            >>> metrics["total_metrics"]
            15
            >>> metrics["metric_names"][:3]
            ['conversation_count', 'quality_score', 'error_rate']
        """
        # Validate input
        params = validate_request(GetSystemMetricsRequest, time_range_days=time_range_days)
        time_range_days = params.time_range_days

        logger.info(f"Getting system metrics: range={time_range_days} days")

        metric_names = analytics_service.get_metric_names()

        return {
            "time_range_days": time_range_days,
            "total_metrics": len(metric_names),
            "metric_names": metric_names,
        }

    @registry.register(
        ToolMetadata(
            name="akosha_analyze_trends",
            description="Analyze trends across systems over time",
            category=ToolCategory.ANALYTICS,
            examples=[
                {
                    "metric_name": "conversation_count",
                    "system_id": "system-1",
                    "time_window_days": 7,
                    "description": "Check if conversation count is increasing",
                }
            ],
        )
    )
    @require_auth
    async def akosha_analyze_trends(
        metric_name: str,
        system_id: str | None = None,
        time_window_days: int = 7,
    ) -> dict[str, Any]:
        """Analyze trends for a metric.

        Performs linear regression analysis on metric data to detect trends
        (increasing, decreasing, or stable) over the specified time window.
        Provides statistical measures of trend strength and confidence.

        Args:
            metric_name: Name of the metric to analyze. Must be a metric
                that has been tracked via add_metric. Examples include
                "conversation_count", "quality_score", "error_rate".
            system_id: Optional filter to analyze only a specific system.
                If None, aggregates data across all systems.
            time_window_days: Time window for analysis in days. Default is 7.
                Larger windows provide more confidence but may smooth out
                recent changes. Recommended range: 3-90 days.

        Returns:
            dict[str, Any]: Trend analysis results containing:
                - metric_name (str): Analyzed metric name
                - trend_direction (str): "increasing", "decreasing", or "stable"
                - trend_strength (float): R-squared value (0-1), higher = stronger trend
                - percent_change (float): Percent change from start to end of window
                - confidence (float): Confidence score (0-1) based on data point count
                - time_range (tuple[str, str]): Start and end ISO timestamps
                - system_id (str | None): System filter used

            Or if insufficient data:
                - metric_name (str): Requested metric name
                - error (str): "Insufficient data for trend analysis"
                - system_id (str | None): System filter used
                - time_window_days (int): Requested time window

        Raises:
            ValueError: If metric_name is empty or parameters are invalid.
            PermissionError: If authentication fails.

        Example:
            >>> result = await akosha_analyze_trends(
            ...     metric_name="conversation_count",
            ...     system_id="system-1",
            ...     time_window_days=7
            ... )
            >>> result["trend_direction"]
            'increasing'
            >>> result["trend_strength"]
            0.87
            >>> result["percent_change"]
            23.5
        """
        # Validate input
        params = validate_request(
            AnalyzeTrendsRequest,
            metric_name=metric_name,
            system_id=system_id,
            time_window_days=time_window_days,
        )
        metric_name = params.metric_name
        system_id = params.system_id
        time_window_days = params.time_window_days

        logger.info(
            f"Analyzing trends: metric={metric_name}, "
            f"system={system_id}, window={time_window_days} days"
        )

        trend = await analytics_service.analyze_trend(
            metric_name=metric_name,
            system_id=system_id,
            time_window=timedelta(days=time_window_days),
        )

        if trend is None:
            return {
                "metric_name": metric_name,
                "error": "Insufficient data for trend analysis",
                "system_id": system_id,
                "time_window_days": time_window_days,
            }

        return {
            "metric_name": trend.metric_name,
            "trend_direction": trend.trend_direction,
            "trend_strength": trend.trend_strength,
            "percent_change": trend.percent_change,
            "confidence": trend.confidence,
            "time_range": (
                trend.time_range[0].isoformat(),
                trend.time_range[1].isoformat(),
            ),
            "system_id": system_id,
        }

    @registry.register(
        ToolMetadata(
            name="akosha_detect_anomalies",
            description="Detect statistical anomalies in system metrics",
            category=ToolCategory.ANALYTICS,
            examples=[
                {
                    "metric_name": "error_rate",
                    "threshold_std": 3.0,
                    "description": "Find unusual error rate spikes",
                }
            ],
        )
    )
    @require_auth
    async def akosha_detect_anomalies(
        metric_name: str,
        system_id: str | None = None,
        time_window_days: int = 7,
        threshold_std: float = 3.0,
    ) -> dict[str, Any]:
        """Detect anomalies in metrics.

        Uses statistical analysis (Z-score) to detect data points that deviate
        significantly from the norm. Anomalies are values that fall beyond
        the specified number of standard deviations from the mean.

        Args:
            metric_name: Name of the metric to analyze. Must be a tracked metric.
            system_id: Optional filter to analyze only a specific system.
                If None, analyzes data across all systems.
            time_window_days: Time window for analysis in days. Default is 7.
                Larger windows provide better baseline statistics but may
                miss short-term anomalies.
            threshold_std: Standard deviation threshold for anomaly detection.
                Default is 3.0 (covers 99.7% of normal distribution).
                Lower values detect more anomalies, higher values detect only
                extreme outliers. Recommended range: 2.0-4.0.

        Returns:
            dict[str, Any]: Anomaly detection results containing:
                - metric_name (str): Analyzed metric name
                - anomaly_count (int): Number of anomalies detected
                - total_points (int): Total data points analyzed
                - anomaly_rate (float): Percentage of points that are anomalies
                - threshold (float): Z-score threshold used
                - anomalies (list[dict]): Up to 10 anomalies, each with:
                    - timestamp (str): ISO timestamp
                    - value (float): Anomalous value
                    - system_id (str): Source system
                    - z_score (float): Z-score (deviation in std)
                    - deviation (float): Absolute deviation from mean
                    - metadata (dict): Additional point metadata

            Or if insufficient data:
                - metric_name (str): Requested metric name
                - error (str): "Insufficient data for anomaly detection"
                - system_id (str | None): System filter used

        Raises:
            ValueError: If parameters are invalid.
            PermissionError: If authentication fails.

        Example:
            >>> result = await akosha_detect_anomalies(
            ...     metric_name="error_rate",
            ...     threshold_std=3.0
            ... )
            >>> result["anomaly_count"]
            2
            >>> result["anomalies"][0]["z_score"]
            4.2
        """
        # Implements: REQ-MCPTD-006
        # Validate input
        params = validate_request(
            DetectAnomaliesRequest,
            metric_name=metric_name,
            system_id=system_id,
            time_window_days=time_window_days,
            threshold_std=threshold_std,
        )
        metric_name = params.metric_name
        system_id = params.system_id
        time_window_days = params.time_window_days
        threshold_std = params.threshold_std

        logger.info(f"Detecting anomalies: metric={metric_name}, threshold={threshold_std} std")

        anomalies = await analytics_service.detect_anomalies(
            metric_name=metric_name,
            system_id=system_id,
            time_window=timedelta(days=time_window_days),
            threshold_std=threshold_std,
        )

        if anomalies is None:
            return {
                "metric_name": metric_name,
                "error": "Insufficient data for anomaly detection",
                "system_id": system_id,
            }

        return {
            "metric_name": anomalies.metric_name,
            "anomaly_count": anomalies.anomaly_count,
            "total_points": anomalies.total_points,
            "anomaly_rate": anomalies.anomaly_rate,
            "threshold": anomalies.threshold,
            "anomalies": anomalies.anomalies[:10],  # Limit to first 10
        }

    @registry.register(
        ToolMetadata(
            name="akosha_correlate_systems",
            description="Analyze correlations between systems for a metric",
            category=ToolCategory.ANALYTICS,
            examples=[
                {
                    "metric_name": "quality_score",
                    "time_window_days": 7,
                    "description": "Find systems with similar quality patterns",
                }
            ],
        )
    )
    @require_auth
    async def akosha_correlate_systems(
        metric_name: str,
        time_window_days: int = 7,
    ) -> dict[str, Any]:
        """Analyze cross-system correlations.

        Computes Pearson correlation coefficients between systems for a given
        metric to identify systems with similar patterns. Useful for finding
        systems that behave similarly or are affected by common factors.

        Args:
            metric_name: Name of the metric to correlate. Must be tracked by
                at least 2 systems with sufficient data.
            time_window_days: Time window for analysis in days. Default is 7.
                Longer windows provide more stable correlation estimates.

        Returns:
            dict[str, Any]: Correlation analysis results containing:
                - metric_name (str): Analyzed metric name
                - total_systems (int): Number of systems analyzed
                - significant_correlations (int): Number of strong correlations
                    (correlation coefficient > 0.5)
                - correlations (list[dict]): List of significant system pairs:
                    - system_1 (str): First system ID
                    - system_2 (str): Second system ID
                    - correlation (float): Pearson correlation (-1 to 1)
                    - strength (str): "strong" if |correlation| > 0.7,
                        "moderate" if > 0.5
                - systems (list[str]): List of all system IDs analyzed
                - time_range (tuple[str, str]): Start and end ISO timestamps

            Or if insufficient data:
                - metric_name (str): Requested metric name
                - error (str): "Insufficient data for correlation analysis"

        Raises:
            ValueError: If metric_name is invalid.
            PermissionError: If authentication fails.

        Example:
            >>> result = await akosha_correlate_systems(
            ...     metric_name="quality_score",
            ...     time_window_days=7
            ... )
            >>> result["significant_correlations"]
            3
            >>> result["correlations"][0]
            {'system_1': 'system-1', 'system_2': 'system-2',
             'correlation': 0.87, 'strength': 'strong'}
        """
        # Validate input
        params = validate_request(
            CorrelateSystemsRequest,
            metric_name=metric_name,
            time_window_days=time_window_days,
        )
        metric_name = params.metric_name
        time_window_days = params.time_window_days

        logger.info(f"Analyzing correlations: metric={metric_name}")

        correlation = await analytics_service.correlate_systems(
            metric_name=metric_name,
            time_window=timedelta(days=time_window_days),
        )

        if correlation is None:
            return {
                "metric_name": metric_name,
                "error": "Insufficient data for correlation analysis",
            }

        return {
            "metric_name": correlation.metric_name,
            "total_systems": len(correlation.systems),
            "significant_correlations": len(correlation.system_pairs),
            "correlations": correlation.system_pairs,
            "systems": correlation.systems,
            "time_range": (
                correlation.time_range[0].isoformat(),
                correlation.time_range[1].isoformat(),
            ),
        }

    @registry.register(
        ToolMetadata(
            name="akosha_add_eval_metric",
            description=(
                "Write a per-(adapter, fixture) eval pass rate to the analytics "
                "service. Eval metrics must match the suffixed convention "
                "'eval_pass_rate:<adapter>:<fixture>'. After posting, the "
                "metric is queryable via akosha_analyze_trends and "
                "akosha_get_system_metrics. Persistence is added in Phase 2 "
                "of the eval-metric-sink plan; until then metrics live in "
                "the in-memory cache for the Akosha process lifetime."
            ),
            category=ToolCategory.ANALYTICS,
            examples=[
                {
                    "metric_name": "eval_pass_rate:prefect:code_review_py_typo",
                    "value": 0.85,
                    "system_id": "mahavishnu-ci",
                    "description": "Record a Prefect eval fixture pass rate.",
                }
            ],
        )
    )
    @require_auth
    async def akosha_add_eval_metric(
        metric_name: str,
        value: float,
        system_id: str,
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Post a per-(adapter, fixture) eval pass rate to the analytics cache.

        Per REQ-MS-001 + REQ-MS-003 + REQ-MS-006: the write-side entry
        point for the Mahavishnu eval pipeline. The metric_name must
        match the suffixed eval convention; system-metric-shaped names
        (no `:` separator) are rejected at the MCP boundary so eval
        metrics cannot collide with system metrics in the suffixed-key
        cache.

        Args:
            metric_name: Form 'eval_pass_rate:<adapter>:<fixture>'.
            value: Pass rate as a fraction in [0.0, 1.0].
            system_id: Originating runner identifier (e.g. 'mahavishnu-ci').
            metadata: Optional metadata preserved through the round-trip.

        Returns:
            dict[str, Any]: ack with ``{"success": True, "metric_name": ...,
            "system_id": ...}``.

        Raises:
            ValidationError: If the metric_name fails the suffixed
                convention, or any other input fails the schema.
        """
        params = validate_request(
            AddEvalMetricRequest,
            metric_name=metric_name,
            value=value,
            system_id=system_id,
            metadata=metadata,
        )

        # Belt-and-braces: schema regex already enforces
        # ``^[a-zA-Z0-9_:-]+$``; the strict suffixed check below is
        # the REQ-MS-006 guard that prevents eval-metric-shaped names
        # from masquerading as system metrics.
        if not is_eval_metric_name(params.metric_name):
            from akosha.mcp.validation import ValidationError

            raise ValidationError(
                "metric_name must match 'eval_pass_rate:<adapter>:<fixture>'",
                {"metric_name": params.metric_name},
            )

        if not (0.0 <= params.value <= 1.0):
            from akosha.mcp.validation import ValidationError

            raise ValidationError(
                "value must be a fraction in [0.0, 1.0]",
                {"value": params.value},
            )

        await analytics_service.add_metric(
            metric_name=params.metric_name,
            value=params.value,
            system_id=params.system_id,
            metadata=params.metadata,
        )

        record_counter("akosha.eval_metrics.added", 1, {"metric_name": params.metric_name})

        return {
            "success": True,
            "metric_name": params.metric_name,
            "system_id": params.system_id,
        }

    # The historical ``analyze_changepoints`` tool (pytrendy-backed
    # changepoint detection over KV-backed time-series data) was removed in
    # 2026-09-26.


def register_graph_tools(
    registry: FastMCPToolRegistry,
    graph_builder: KnowledgeGraphBuilder | None,
) -> None:
    """Register knowledge graph tools.

    Registers tools for querying the cross-system knowledge graph to find
    entities, relationships, and connections between systems, users, projects,
    and concepts.

    Args:
        registry: FastMCP tool registry instance
        graph_builder: Knowledge graph builder service

    Tools registered:
        - akosha_query_knowledge_graph: Query entities and relationships
        - akosha_find_path: Find shortest path between entities
        - akosha_get_graph_statistics: Get graph metadata and statistics
    """
    logger = logging.getLogger(__name__)

    if graph_builder is None:
        logger.warning(
            "Skipping graph tool registration: graph_builder is None "
            "(likely lite mode). akosha_query_knowledge_graph, akosha_find_path, and "
            "akosha_get_graph_statistics will be unavailable."
        )
        return

    from akosha.mcp.tools.tool_registry import ToolCategory, ToolMetadata

    @registry.register(
        ToolMetadata(
            name="akosha_query_knowledge_graph",
            description="Query the cross-system knowledge graph",
            category=ToolCategory.GRAPH,
            examples=[
                {
                    "entity_id": "user:alice",
                    "description": "Find what Alice worked on",
                }
            ],
        )
    )
    @require_auth
    async def akosha_query_knowledge_graph(
        entity_id: str,
        edge_type: str | None = None,
        limit: int = 50,
    ) -> dict[str, Any]:
        """Query knowledge graph.

        Retrieves neighbors of a given entity in the knowledge graph, showing
        related entities and the types of relationships. Useful for exploring
        connections between users, projects, systems, and concepts.

        Args:
            entity_id: Entity ID to query. Must be a fully qualified ID
                with type prefix, e.g., "user:alice", "project:myapp",
                "system:prod-1". The entity must exist in the graph.
            edge_type: Optional edge type filter to limit results to specific
                relationship types. Examples: "worked_on", "contains", "related_to".
                If None, returns all neighbor types.
            limit: Maximum number of neighbors to return. Default is 50.
                Higher values may impact performance for highly connected entities.

        Returns:
            dict[str, Any]: Query results containing:
                - entity_id (str): Queried entity ID
                - total_neighbors (int): Number of neighbors found
                - neighbors (list[dict]): List of neighboring entities:
                    - entity_id (str): Neighbor entity ID
                    - entity_type (str): Type of entity (user, project, system, etc.)
                    - edge_type (str): Relationship type
                    - weight (float): Relationship strength (0-1)
                    - properties (dict): Additional entity properties

        Raises:
            ValueError: If entity_id is empty or invalid.
            PermissionError: If authentication fails.

        Example:
            >>> result = await akosha_query_knowledge_graph(
            ...     entity_id="user:alice",
            ...     edge_type="worked_on",
            ...     limit=10
            ... )
            >>> result["total_neighbors"]
            5
            >>> result["neighbors"][0]
            {'entity_id': 'project:myapp', 'entity_type': 'project',
             'edge_type': 'worked_on', 'weight': 1.0}
        """
        # Validate input
        params = validate_request(
            QueryKnowledgeGraphRequest,
            entity_id=entity_id,
            edge_type=edge_type,
            limit=limit,
        )
        entity_id = params.entity_id
        edge_type = params.edge_type
        limit = params.limit

        logger.info(f"Querying knowledge graph: entity={entity_id}")

        neighbors = graph_builder.get_neighbors(
            entity_id=entity_id,
            edge_type=edge_type,
            limit=limit,
        )

        return {
            "entity_id": entity_id,
            "total_neighbors": len(neighbors),
            "neighbors": neighbors,
        }

    @registry.register(
        ToolMetadata(
            name="akosha_find_path",
            description="Find shortest path between entities in knowledge graph",
            category=ToolCategory.GRAPH,
        )
    )
    @require_auth
    async def akosha_find_path(
        source_id: str,
        target_id: str,
        max_hops: int = 3,
    ) -> dict[str, Any]:
        """Find shortest path between entities.

        Uses bidirectional BFS to efficiently find the shortest path between
        two entities in the knowledge graph. Useful for discovering indirect
        relationships and connections.

        Args:
            source_id: Source entity ID to start from. Must exist in graph.
                Format: "type:id" (e.g., "user:alice").
            target_id: Target entity ID to find path to. Must exist in graph.
                Format: "type:id" (e.g., "project:myapp").
            max_hops: Maximum path length to search. Default is 3.
                Shorter values are faster but may miss longer connections.
                Recommended range: 2-5 for most use cases.

        Returns:
            dict[str, Any]: Path information containing:
                - source_id (str): Source entity ID
                - target_id (str): Target entity ID
                - path_found (bool): True if path was found
                - path (list[str] | None): List of entity IDs forming the path
                    from source to target (inclusive). Only present if path_found.
                - hops (int | None): Number of hops (edges) in path.
                    Only present if path_found.

        Raises:
            ValueError: If entity IDs are invalid or max_hops is too small.
            PermissionError: If authentication fails.

        Example:
            >>> result = await akosha_find_path(
            ...     source_id="user:alice",
            ...     target_id="project:myapp",
            ...     max_hops=3
            ... )
            >>> result["path_found"]
            True
            >>> result["path"]
            ['user:alice', 'project:myapp']
            >>> result["hops"]
            1
        """
        # Implements: REQ-MCPTD-006
        # Validate input
        params = validate_request(
            FindPathRequest,
            source_id=source_id,
            target_id=target_id,
            max_hops=max_hops,
        )
        source_id = params.source_id
        target_id = params.target_id
        max_hops = params.max_hops

        logger.info(f"Finding path: {source_id} -> {target_id}")

        path = graph_builder.find_shortest_path(
            source_id=source_id,
            target_id=target_id,
            max_hops=max_hops,
        )

        if path is None:
            return {
                "source_id": source_id,
                "target_id": target_id,
                "path_found": False,
            }

        return {
            "source_id": source_id,
            "target_id": target_id,
            "path_found": True,
            "path": path,
            "hops": len(path) - 1,
        }

    @registry.register(
        ToolMetadata(
            name="akosha_get_graph_statistics",
            description="Get knowledge graph statistics",
            category=ToolCategory.GRAPH,
        )
    )
    @require_auth
    async def akosha_get_graph_statistics() -> dict[str, Any]:
        """Get graph statistics.

        Returns metadata about the knowledge graph including entity counts,
        edge counts, and type distributions. Useful for monitoring graph
        growth and composition.

        Returns:
            dict[str, Any]: Graph statistics containing:
                - total_entities (int): Total number of unique entities
                - total_edges (int): Total number of relationships
                - entity_types (dict[str, int]): Count of entities by type
                    (e.g., {"user": 10, "project": 5, "system": 3})
                - edge_types (dict[str, int]): Count of edges by type
                    (e.g., {"worked_on": 15, "contains": 8})

        Raises:
            PermissionError: If authentication fails.

        Example:
            >>> stats = await akosha_get_graph_statistics()
            >>> stats["total_entities"]
            42
            >>> stats["entity_types"]
            {'user': 15, 'project': 12, 'system': 10, 'concept': 5}
        """
        logger.info("Getting graph statistics")

        return graph_builder.get_statistics()


def register_code_graph_tools(
    registry: FastMCPToolRegistry,
    hot_store: Any,
) -> None:
    """Register code graph analysis tools.

    Registers tools for analyzing indexed code graphs across repositories,
    including finding similar implementations and cross-repo function usage.

    Args:
        registry: FastMCP tool registry instance
        hot_store: HotStore instance for data access

    Tools registered:
        - list_ingested_code_graphs: List all ingested code graphs
        - get_code_graph_details: Get full code graph data
        - find_similar_repositories: Find structurally similar repos
        - get_cross_repo_function_usage: Find function usage across repos
    """
    from .code_graph_tools import register_code_graph_analysis_tools

    tool_logger = logging.getLogger(__name__)
    register_code_graph_analysis_tools(registry, hot_store)
    tool_logger.info("Registered code graph analysis tools")
