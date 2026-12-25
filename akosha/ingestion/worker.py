"""Ingestion worker: Pull system memories from cloud storage."""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
import os
from typing import TYPE_CHECKING, Any

from akosha.models import SystemMemoryUpload
from akosha.models.schemas import (
    SystemMemoryUploadManifest,
    validate_storage_prefix,
    validate_system_id,
    validate_upload_id,
)
from akosha.processing.embedding_dim import resolve_embedding_dim

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

    from oneiric.adapters.storage.s3 import S3StorageAdapter

    from akosha.storage.hot_store import HotStore

logger = logging.getLogger(__name__)


class IngestionWorker:
    """Pull-based ingestion worker for system memories.

    Polls cloud storage (Cloudflare R2/S3) for new Session-Buddy uploads
    and ingests them into Akosha's storage tiers.
    """

    # Maximum limits to prevent memory exhaustion
    MAX_SYSTEM_PREFIXES = 10_000
    MAX_UPLOAD_PREFIXES = 100_000
    MAX_CONCURRENT_SCANS = 1_000

    def __init__(
        self,
        storage_adapter: S3StorageAdapter,
        hot_store: HotStore,
        poll_interval_seconds: int = 30,
        max_concurrent_ingests: int = 100,
    ) -> None:
        """Initialize worker.

        Args:
            storage_adapter: Oneiric S3/R2 storage adapter
            hot_store: Hot store for data insertion
            poll_interval_seconds: Polling interval
            max_concurrent_ingests: Maximum concurrent ingestion tasks
        """
        self.storage = storage_adapter
        self.hot_store = hot_store
        self.poll_interval_seconds = poll_interval_seconds
        self.max_concurrent_ingests = max_concurrent_ingests
        self._running = False

    def _embedding_width(self) -> int:
        """Resolve the embedding width expected by the hot store schema.

        Prefer the width baked into the hot store itself so a fallback
        vector matches the table it is inserted into; fall back to the
        fleet embedding-dim contract when the store does not expose one
        (for example a mocked or uninitialized store).
        """
        for attr in ("_embedding_dim", "embedding_dimension", "embedding_dim"):
            value = getattr(self.hot_store, attr, None)
            if isinstance(value, int) and not isinstance(value, bool) and value > 0:
                return value
        return resolve_embedding_dim()

    async def run(self, uploads: list[SystemMemoryUpload] | None = None) -> list[Any] | None:
        """Main worker loop with concurrent processing.

        If uploads are provided, process that batch once and return the
        per-upload results. Otherwise, run the long-lived polling loop
        and return None when stopped.
        """
        if uploads is not None:
            semaphore = asyncio.Semaphore(self.max_concurrent_ingests)

            async def process_with_semaphore(upload: SystemMemoryUpload) -> Any:
                async with semaphore:
                    return await self._process_upload(upload)

            tasks = [process_with_semaphore(upload) for upload in uploads]
            results = await asyncio.gather(*tasks, return_exceptions=True)
            # Filter out exceptions, keep successful results
            return [r for r in results if not isinstance(r, Exception)]

        self._running = True
        logger.info("Ingestion worker started")

        # Semaphore for concurrency control
        semaphore = asyncio.Semaphore(self.max_concurrent_ingests)

        while self._running:
            try:
                # 1. Discover new uploads
                uploads = await self._discover_uploads()

                if uploads:
                    logger.info(f"Discovered {len(uploads)} new uploads")

                    # 2. Process uploads concurrently with semaphore protection
                    async def process_in_loop(upload: SystemMemoryUpload) -> None:
                        """Process upload with semaphore limiting."""
                        async with semaphore:
                            await self._process_upload(upload)

                    # Create all tasks
                    tasks = [process_in_loop(upload) for upload in uploads]

                    # Execute concurrently and capture results
                    results = await asyncio.gather(*tasks, return_exceptions=True)

                    # Log any errors
                    for i, result in enumerate(results):
                        if isinstance(result, Exception):
                            upload = uploads[i]
                            logger.error(
                                f"Upload processing failed for {upload.system_id}/{upload.upload_id}: {result}",
                                exc_info=result if logger.isEnabledFor(logging.DEBUG) else None,
                            )

                # 3. Wait before next poll
                await asyncio.sleep(self.poll_interval_seconds)

            except Exception as e:
                logger.error(f"Ingestion worker error: {e}", exc_info=True)
                await asyncio.sleep(60)  # Backoff on error
        return None

    async def _discover_uploads(self) -> list[SystemMemoryUpload]:
        """Discover new uploads from cloud storage using concurrent processing.

        Performance optimizations:
        - Concurrent system scanning with asyncio.gather()
        - Concurrent manifest downloads
        - Semaphore protection for rate limiting

        Returns:
            List of discovered uploads with system_id, upload_id, and manifest data
        """
        uploads: list[SystemMemoryUpload] = []

        try:
            # List all system prefixes (pattern: systems/<system-id>/)
            logger.debug("Discovering uploads from cloud storage")

            # Feature flag for concurrent discovery (default: true)
            use_concurrent_discovery = (
                os.getenv("USE_CONCURRENT_DISCOVERY", "true").lower() == "true"
            )

            if use_concurrent_discovery:
                # Concurrent discovery: 20-30x faster
                return await self._discover_uploads_concurrent()
            else:
                # Sequential discovery (legacy)
                return await self._discover_uploads_sequential()

        except Exception as e:
            logger.error(f"Upload discovery failed: {e}", exc_info=True)
            return uploads

    async def _discover_uploads_concurrent(self) -> list[SystemMemoryUpload]:
        """Concurrent upload discovery with parallel processing.

        Returns:
            List of discovered uploads
        """
        try:
            logger.debug("Scanning systems concurrently")

            # Step 1: Collect all system prefixes with limit protection
            system_prefixes = await self._collect_system_prefixes()

            # Step 2: Scan all systems concurrently
            logger.debug(f"Scanning {len(system_prefixes)} systems in parallel")
            system_results = await self._scan_systems_concurrent(system_prefixes)

            # Step 3: Flatten results and filter errors
            uploads = self._flatten_scan_results(system_results)

            logger.info(f"Concurrent discovery complete: found {len(uploads)} uploads")
            return uploads

        except Exception as e:
            logger.error(f"Concurrent upload discovery failed: {e}", exc_info=True)
            return []

    async def _scan_system(self, system_id: str, _system_prefix: str) -> list[SystemMemoryUpload]:
        """Scan a single system for uploads.

        Args:
            system_id: System identifier
            _system_prefix: Storage prefix for this system (currently unused, reserved for future)

        Returns:
            List of uploads from this system
        """
        try:
            logger.debug(f"Scanning system: {system_id}")
            upload_prefix = f"systems/{system_id}/"
            obj_prefixes = await self._collect_upload_prefixes(upload_prefix, system_id)
            return await self._process_upload_prefixes(system_id, obj_prefixes)

        except Exception as e:  # noqa: BLE001, RUF100 - background_task: per-system upload scan failure logs and returns empty list
            logger.error(f"Failed to scan system {system_id}: {e}")
            return []

    async def _discover_uploads_sequential(self) -> list[SystemMemoryUpload]:
        """Sequential upload discovery (legacy implementation).

        Returns:
            List of discovered uploads
        """
        uploads: list[SystemMemoryUpload] = []

        try:
            logger.debug("Discovering uploads from cloud storage (sequential)")

            # Collect system prefixes from cloud storage using the same
            # storage adapter contract as ``_discover_uploads_concurrent``:
            # ``storage.list(prefix)`` yields prefix strings (sync or async).
            system_prefixes: list[str] = []
            async for prefix in self._iterate_storage_list("systems/"):
                system_prefixes.append(prefix)
                if len(system_prefixes) >= self.MAX_SYSTEM_PREFIXES:
                    logger.warning(
                        f"System prefix limit reached ({self.MAX_SYSTEM_PREFIXES}), "
                        "stopping discovery to prevent memory exhaustion"
                    )
                    break

            # Process each system sequentially
            for system_prefix in system_prefixes:
                system_id = self._extract_system_id(system_prefix)
                if not system_id:
                    continue

                system_uploads = await self._scan_system(system_id, system_prefix)
                uploads.extend(system_uploads)

            logger.info(f"Sequential discovery complete: found {len(uploads)} uploads")
            return uploads

        except Exception as e:
            logger.error(f"Sequential upload discovery failed: {e}", exc_info=True)
            return []

    async def _process_upload(self, upload: SystemMemoryUpload) -> Any:
        """Process a single upload.

        Downloads the memory database, extracts conversations with embeddings,
        deduplicates against hot store, and inserts new records.

        Args:
            upload: SystemMemoryUpload object with metadata
        """
        system_id = upload.system_id
        upload_id = upload.upload_id
        storage_prefix = self._get_upload_storage_prefix(upload)

        logger.info(f"Processing upload: {system_id}/{upload_id}")

        try:
            # 1. Download memory database from storage_prefix
            db_key = f"{storage_prefix}/memories.json"
            logger.debug(f"Downloading: {db_key}")

            db_content = await self._storage_get(db_key)
            if not isinstance(db_content, (str, bytes, bytearray)):
                logger.warning(f"No database found at {db_key}")
                return await self._process_conversations(system_id, upload_id, [])

            # Parse the JSON database
            try:
                if isinstance(db_content, (bytes, bytearray)):
                    db_content = db_content.decode()
                db_data = json.loads(db_content)
            except json.JSONDecodeError as e:
                logger.error(f"Failed to parse database JSON: {e}")
                return await self._process_conversations(system_id, upload_id, [])

            # 2. Extract conversations and embeddings
            conversations = db_data.get("conversations", [])
            if not conversations:
                logger.debug(f"No conversations found in upload {upload_id}")
                return await self._process_conversations(system_id, upload_id, [])

            logger.info(f"Extracted {len(conversations)} conversations from {upload_id}")
            return await self._process_conversations(system_id, upload_id, conversations)

        except Exception as e:
            logger.error(f"Failed to process upload {upload_id}: {e}", exc_info=True)
            raise

    def stop(self) -> None:
        """Stop the worker."""
        self._running = False
        logger.info("Ingestion worker stopped")

    # Helper methods for reducing complexity

    async def _collect_system_prefixes(self) -> list[str]:
        """Collect system prefixes from storage with limit protection.

        Returns:
            List of system prefixes (max MAX_SYSTEM_PREFIXES)
        """
        system_prefixes: list[str] = []
        async for prefix in self._iterate_storage_list("systems/"):
            system_prefixes.append(prefix)
            if len(system_prefixes) >= self.MAX_SYSTEM_PREFIXES:
                logger.warning(
                    f"System prefix limit reached ({self.MAX_SYSTEM_PREFIXES}), "
                    "stopping discovery to prevent memory exhaustion"
                )
                break
        return system_prefixes

    async def _scan_systems_concurrent(
        self, system_prefixes: list[str]
    ) -> list[list[SystemMemoryUpload] | Exception]:
        """Scan multiple systems concurrently.

        Args:
            system_prefixes: List of system prefixes to scan

        Returns:
            List of scan results (each is a list of uploads or an exception)
        """
        scan_tasks = []
        for system_prefix in system_prefixes[: self.MAX_CONCURRENT_SCANS]:
            system_id = self._extract_system_id(system_prefix)
            if system_id:
                scan_tasks.append(self._scan_system(system_id, system_prefix))

        if not scan_tasks:
            return []

        # asyncio.gather returns tuple[T1, T2, ...] but we need list
        # Each task returns list[SystemMemoryUpload], and we catch exceptions
        results = await asyncio.gather(*scan_tasks, return_exceptions=True)

        # Convert tuple to list and handle BaseException -> Exception narrowing.
        # ``asyncio.gather(..., return_exceptions=True)`` is typed as
        # ``BaseException`` for safety, but in practice raises ``Exception``.
        # Split the branches so ty sees the narrow types in each case.
        output: list[list[SystemMemoryUpload] | Exception] = []
        for r in results:
            if isinstance(r, Exception):
                output.append(r)
            elif isinstance(r, BaseException):
                # Truly fatal — skip rather than store alongside upload results.
                logger.error("gather() returned non-Exception BaseException: %r", r)
                continue
            else:
                # r is the original T (list[SystemMemoryUpload]) — fits our union.
                output.append(r)
        return output

    def _flatten_scan_results(
        self, system_results: list[list[SystemMemoryUpload] | Exception]
    ) -> list[SystemMemoryUpload]:
        """Flatten scan results and filter errors.

        Args:
            system_results: List of scan results from concurrent execution

        Returns:
            Flattened list of uploads without errors
        """
        uploads: list[SystemMemoryUpload] = []
        for result in system_results:
            if isinstance(result, Exception):
                logger.error(f"System scan failed: {result}")
            else:
                uploads.extend(result)
        return uploads

    def _extract_system_id(self, system_prefix: str) -> str | None:
        """Extract system ID from storage prefix.

        Args:
            system_prefix: Storage prefix like "systems/<system-id>/"

        Returns:
            System ID or None if invalid
        """
        if system_prefix.count("/") < 1:
            return None
        system_id = system_prefix.strip("/").split("/")[-1]
        return system_id or None

    async def _collect_upload_prefixes(self, upload_prefix: str, system_id: str) -> list[str]:
        """Collect upload prefixes for a system with limit protection.

        Args:
            upload_prefix: Prefix to list (e.g., "systems/<system-id>/")
            system_id: System ID for logging

        Returns:
            List of upload prefixes
        """
        obj_prefixes: list[str] = []
        async for obj in self._iterate_storage_list(upload_prefix):
            obj_prefixes.append(obj)
            if len(obj_prefixes) >= self.MAX_UPLOAD_PREFIXES:
                logger.warning(
                    f"Upload prefix limit reached ({self.MAX_UPLOAD_PREFIXES}) "
                    f"for system {system_id}, stopping scan"
                )
                break
        return obj_prefixes

    async def _process_upload_prefixes(
        self, system_id: str, obj_prefixes: list[str]
    ) -> list[SystemMemoryUpload]:
        """Process upload prefixes and extract manifests.

        Args:
            system_id: System identifier
            obj_prefixes: List of upload prefixes to process

        Returns:
            List of discovered uploads
        """
        uploads: list[SystemMemoryUpload] = []

        for obj in obj_prefixes:
            if not obj.endswith("/"):
                continue

            upload_id = obj.strip("/").split("/")[-1]
            if not upload_id:
                continue

            upload = await self._try_create_upload(system_id, upload_id, obj)
            if upload:
                uploads.append(upload)

        return uploads

    async def _try_create_upload(
        self, system_id: str, upload_id: str, obj: str
    ) -> SystemMemoryUpload | None:
        """Try to create a SystemMemoryUpload from manifest.

        Args:
            system_id: System identifier
            upload_id: Upload identifier
            obj: Storage object prefix

        Returns:
            SystemMemoryUpload or None if validation fails
        """
        manifest_path = f"{obj}manifest.json"

        try:
            # ``S3StorageAdapter`` does not expose an ``exists`` method; instead,
            # ``download`` returns ``None`` when the object is absent. So we let
            # ``download`` do the existence check.
            manifest_data_bytes = await self.storage.download(manifest_path)
            if manifest_data_bytes is None:
                logger.debug(f"No manifest found at {manifest_path}")
                return None

            manifest_dict = json.loads(manifest_data_bytes)
            manifest = SystemMemoryUploadManifest(**manifest_dict)

            validated_system_id = validate_system_id(system_id)
            validated_upload_id = validate_upload_id(upload_id)
            validated_storage_prefix = validate_storage_prefix(obj)

            upload = SystemMemoryUpload(
                system_id=validated_system_id,
                upload_id=validated_upload_id,
                manifest=manifest.model_dump(),
                storage_prefix=validated_storage_prefix,
                uploaded_at=manifest.uploaded_at,
            )

            logger.debug(
                f"Discovered upload: {validated_system_id}/{validated_upload_id} "
                f"({manifest.conversation_count} conversations)"
            )
            return upload

        except (json.JSONDecodeError, KeyError, ValueError) as e:
            logger.warning(f"Failed to parse manifest for {manifest_path}: {e}")
            return None

    def _get_upload_storage_prefix(self, upload: SystemMemoryUpload) -> str:
        """Resolve the storage prefix for an upload across model variants."""
        storage_prefix = getattr(upload, "storage_prefix", None)
        if storage_prefix:
            return storage_prefix

        manifest_path = getattr(upload, "manifest_path", None)
        if manifest_path:
            return manifest_path.rsplit("/", 1)[0]

        raise AttributeError("Upload object does not expose a storage prefix")

    async def _storage_get(self, key: str) -> str | bytes | None:
        """Read a storage object while tolerating async and sync adapters."""
        getter = getattr(self.storage, "get", None)
        if getter is None:
            return None

        value = getter(key)
        if inspect.isawaitable(value):
            return await value
        return value

    async def _iterate_storage_list(self, prefix: str) -> AsyncGenerator[str]:
        """Iterate over storage listings from async generators or plain iterables."""
        listing = self.storage.list(prefix)
        if inspect.isawaitable(listing):
            listing = await listing

        if hasattr(listing, "__aiter__"):
            async for item in listing:
                yield item
            return

        for item in listing:
            yield item

    async def _process_conversations(
        self,
        system_id: str,
        upload_id: str,
        conversations: list[dict[str, Any]],
    ) -> Any:
        """Process conversations extracted from an upload.

        Returns:
            Count of conversations inserted, or None for compatibility callers.
        """
        from datetime import UTC, datetime

        from akosha.models import HotRecord

        new_count = 0
        duplicate_count = 0
        error_count = 0

        for conv in conversations:
            try:
                content = conv.get("content", "")
                if not content:
                    continue

                embedding = conv.get("embedding")
                if not embedding:
                    width = self._embedding_width()
                    embedding = [0.0] * width
                    logger.debug(
                        "Conversation %s has no embedding; using %d-wide zero vector",
                        conv.get("id", "<unknown>"),
                        width,
                    )

                content_hash = self.hot_store._compute_content_hash(content)
                existing = await self.hot_store.search_similar(
                    query_embedding=embedding,
                    limit=1,
                    threshold=0.99,
                )

                if existing and existing[0].get("content_hash") == content_hash:
                    duplicate_count += 1
                    continue

                record = HotRecord(
                    system_id=system_id,
                    conversation_id=conv.get("id", f"{upload_id}_{new_count}"),
                    content=content,
                    embedding=embedding,
                    timestamp=datetime.fromisoformat(
                        conv.get("timestamp", datetime.now(UTC).isoformat())
                    ),
                    metadata={
                        "upload_id": upload_id,
                        "source": conv.get("source", "session-buddy"),
                        "content_hash": content_hash,
                        **conv.get("metadata", {}),
                    },
                )

                await self.hot_store.insert(record)
                new_count += 1

            except Exception as e:  # noqa: BLE001, RUF100 - background_task: per-conversation processing failure increments the error count
                logger.error(f"Failed to process conversation: {e}")
                error_count += 1

        logger.info(
            f"Upload {upload_id} processed: {new_count} new, "
            f"{duplicate_count} duplicates, {error_count} errors"
        )

        return None
