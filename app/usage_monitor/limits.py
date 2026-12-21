"""Limits for this monitor, separate from Codex client diagnostics."""
from dataclasses import dataclass


@dataclass(frozen=True)
class ResourceLimits:
    query_batch_rows: int = 256
    query_sqlite_cache_kib: int = 2048
    aggregate_groups_in_memory: int = 64
    concurrent_statistics_queries: int = 2
    concurrent_window_queries: int = 2
    http_connections: int = 32
    live_threads: int = 32
    auto_capture_recent_seconds: int = 86400
    subscribers_per_thread: int = 8
    tracked_items_per_thread: int = 128
    speed_sample_points: int = 1024
    recent_measurements: int = 128
    recent_measurement_ttl_seconds: int = 1800
    ipc_frame_bytes: int = 64 * 1024 * 1024
    memory_history_samples: int = 240
    memory_sample_interval_seconds: int = 15


class ResourceLimitError(RuntimeError):
    pass
