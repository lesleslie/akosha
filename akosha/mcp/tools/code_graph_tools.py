"""Code graph analysis tools for Akosha.

from __future__ import annotations
This module provides MCP tools for analyzing indexed code graphs
across repositories to detect patterns, similarities, and dependencies.
"""

import logging
import operator
from typing import Any, cast

logger = logging.getLogger(__name__)


def register_code_graph_analysis_tools(
    registry: Any,
    hot_store: Any,
) -> None:
    """Register code graph analysis tools with MCP server.

    Args:
        registry: FastMCP tool registry
        hot_store: HotStore instance for data access
    """
    from akosha.mcp.tools.tool_registry import FastMCPToolRegistry

    if not isinstance(registry, FastMCPToolRegistry):
        logger.warning("Invalid registry type for code graph tools")
        return

    # FastMCPToolRegistry has an 'app' attribute
    mcp = registry.app

    @mcp.tool(name="list_ingested_code_graphs")
    async def list_ingested_code_graphs(
        repo_path: str | None = None,
        limit: int = 100,
    ) -> dict[str, Any]:
        """List all code graphs ingested from Session-Buddy."""
        try:
            graphs = await hot_store.list_code_graphs(repo_path=repo_path, limit=limit)

            return {
                "status": "success",
                "count": len(graphs),
                "code_graphs": graphs,
            }

        except Exception as e:  # noqa: BLE001, RUF100 - mcp_tool_handler: tool returns an error payload when listing code graphs fails
            logger.error(f"Failed to list code graphs: {e}")
            return {
                "status": "error",
                "message": f"Failed to list code graphs: {e}",
                "count": 0,
                "code_graphs": [],
            }

    @mcp.tool(name="get_code_graph_details")
    async def get_code_graph_details(
        repo_path: str,
        commit_hash: str,
    ) -> dict[str, Any]:
        """Get detailed code graph data including nodes and edges."""
        try:
            graph = await hot_store.get_code_graph(repo_path, commit_hash)

            if not graph:
                return {
                    "status": "not_found",
                    "message": f"Code graph not found for {repo_path} @ {commit_hash[:8]}",
                }

            return {
                "status": "success",
                **graph,
            }

        except Exception as e:  # noqa: BLE001, RUF100 - mcp_tool_handler: tool returns an error payload when reading a code graph fails
            logger.error(f"Failed to get code graph: {e}")
            return {
                "status": "error",
                "message": f"Failed to get code graph: {e}",
            }

    @mcp.tool(name="find_similar_repositories")
    async def find_similar_repositories(
        repo_path: str,
        min_similarity: float = 0.3,
        limit: int = 10,
    ) -> dict[str, Any]:
        """Find repositories with similar code structure."""
        try:
            # Get the reference graph
            graphs = await hot_store.list_code_graphs(limit=1000)

            # Find the reference graph
            reference_graph = None
            for graph in graphs:
                if graph["repo_path"] == repo_path:
                    full_graph = await hot_store.get_code_graph(
                        graph["repo_path"], graph["commit_hash"]
                    )
                    if full_graph:
                        reference_graph = full_graph
                        break

            if not reference_graph:
                return {
                    "status": "not_found",
                    "message": f"Reference graph not found for {repo_path}",
                    "repositories": [],
                }

            # Compare with other graphs
            import asyncio

            async def compare_graph(other_graph_summary: dict[str, Any]) -> dict[str, Any] | None:
                """Compare reference graph with another graph."""
                if other_graph_summary["repo_path"] == repo_path:
                    return None

                other_graph = await hot_store.get_code_graph(
                    other_graph_summary["repo_path"],
                    other_graph_summary["commit_hash"],
                )

                if not other_graph:
                    return None

                # Simple similarity based on node types and structure
                similarity = await _compute_graph_similarity(
                    reference_graph["graph_data"],
                    other_graph["graph_data"],
                )

                if similarity >= min_similarity:
                    return {
                        "repo_path": other_graph["repo_path"],
                        "commit_hash": other_graph["commit_hash"],
                        "nodes_count": other_graph["nodes_count"],
                        "similarity": similarity,
                    }

                return None

            # Compare concurrently
            tasks = [compare_graph(g) for g in graphs]
            results = await asyncio.gather(*tasks, return_exceptions=True)

            # Filter and sort results. ``gather(..., return_exceptions=True)``
            # is typed as ``T | BaseException``; after the ``isinstance`` check
            # we know ``r`` is ``T`` and cast through Any to drop the union
            # without sprinkling suppression markers on the append call.
            similar_repos: list[dict[str, Any]] = []
            for r in results:
                if isinstance(r, BaseException):
                    continue
                entry = cast("dict[str, Any]", r)
                if entry:
                    similar_repos.append(entry)

            similar_repos.sort(key=operator.itemgetter("similarity"), reverse=True)

            return {
                "status": "success",
                "reference_repo": repo_path,
                "reference_nodes": reference_graph["nodes_count"],
                "count": len(similar_repos[:limit]),
                "repositories": similar_repos[:limit],
            }

        except Exception as e:  # noqa: BLE001, RUF100 - mcp_tool_handler: tool returns an error payload when similarity search fails
            logger.error(f"Failed to find similar repositories: {e}")
            return {
                "status": "error",
                "message": f"Failed to find similar repositories: {e}",
                "repositories": [],
            }

    @mcp.tool(name="get_cross_repo_function_usage")
    async def get_cross_repo_function_usage(
        function_name: str,
        limit: int = 20,
    ) -> dict[str, Any]:
        """Find usage of a function across all indexed repositories."""
        try:
            graphs = await hot_store.list_code_graphs(limit=1000)

            import asyncio

            async def search_graph(graph_summary: dict[str, Any]) -> dict[str, Any] | None:
                """Search for function usage in a graph."""
                graph = await hot_store.get_code_graph(
                    graph_summary["repo_path"],
                    graph_summary["commit_hash"],
                )

                if not graph:
                    return None

                graph_data = graph["graph_data"]
                matching_files = []

                # Search in nodes for the function
                nodes_obj = graph_data.get("nodes")
                for node in (
                    nodes_obj.values() if isinstance(nodes_obj, dict) else (nodes_obj or [])
                ):
                    if isinstance(node, dict):
                        node_name = node.get("name", "")
                        if function_name.lower() in node_name.lower():
                            file_path = node.get("file_path", node.get("file", "unknown"))
                            if file_path != "unknown":
                                matching_files.append(
                                    {
                                        "file": file_path,
                                        "node_type": node.get("type", "unknown"),
                                        "line": node.get("start_line", 0),
                                    }
                                )

                if matching_files:
                    return {
                        "repo_path": graph_summary["repo_path"],
                        "commit_hash": graph_summary["commit_hash"],
                        "files": matching_files,
                    }

                return None

            # Search concurrently
            tasks = [search_graph(g) for g in graphs]
            results = await asyncio.gather(*tasks, return_exceptions=True)

            # Filter results. Same gather-BaseException-narrowing pattern as the
            # compare-concurrently branch above: cast through Any after the
            # ``isinstance(BaseException)`` check.
            repos_with_usage: list[dict[str, Any]] = []
            for r in results:
                if isinstance(r, BaseException):
                    continue
                entry = cast("dict[str, Any]", r)
                if not entry:
                    continue
                if entry.get("files"):
                    repos_with_usage.append(entry)

            return {
                "status": "success",
                "function_name": function_name,
                "count": len(repos_with_usage),
                "repositories": repos_with_usage[:limit],
            }

        except Exception as e:  # noqa: BLE001, RUF100 - mcp_tool_handler: tool returns an error payload when cross-repo usage lookup fails
            logger.error(f"Failed to get cross-repo function usage: {e}")
            return {
                "status": "error",
                "message": f"Failed to get cross-repo function usage: {e}",
                "repositories": [],
            }


async def _compute_graph_similarity(
    graph1: dict[str, Any],
    graph2: dict[str, Any],
) -> float:
    """Compute structural similarity between two code graphs.

    Empty graphs (no nodes) → ``0.0`` (legitimate "no overlap").
    Every other failure (``None`` graph, malformed input that the
    dict-protocol can't handle) **propagates** to the caller — audit
    H1 found that a bare ``except Exception: return 0.0`` was masking
    refactor-cluster signals as fake-zero similarity.

    Args:
        graph1: First code graph data
        graph2: Second code graph data

    Returns:
        Similarity score between 0 and 1.
    """
    # Extract node types. Use the shape-guard pattern from the other 6 fixed
    # sites: the session-buddy code-graph indexer may return ``nodes`` as a
    # dict, a list, or absent. Iterating ``(nodes or [])`` when not a dict
    # keeps the handler crash-free for every indexer shape.
    nodes1_obj = graph1.get("nodes", {})
    nodes2_obj = graph2.get("nodes", {})

    # Count node types
    types1: dict[str, int] = {}
    for node in nodes1_obj.values() if isinstance(nodes1_obj, dict) else (nodes1_obj or []):
        if isinstance(node, dict):
            node_type = node.get("type", "unknown")
            types1[node_type] = types1.get(node_type, 0) + 1

    types2: dict[str, int] = {}
    for node in nodes2_obj.values() if isinstance(nodes2_obj, dict) else (nodes2_obj or []):
        if isinstance(node, dict):
            node_type = node.get("type", "unknown")
            types2[node_type] = types2.get(node_type, 0) + 1

    if not types1 or not types2:
        return 0.0

    # Compute cosine similarity of type distributions
    all_types = set(types1.keys()) | set(types2.keys())

    dot_product = sum(types1.get(t, 0) * types2.get(t, 0) for t in all_types)
    norm1 = sum(v**2 for v in types1.values()) ** 0.5
    norm2 = sum(v**2 for v in types2.values()) ** 0.5

    if 0.0 in (norm1, norm2):
        return 0.0

    return float(dot_product / (norm1 * norm2))
