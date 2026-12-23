"""内置适配器导出（GitHub 图谱独立版，仅 github）。"""
from .base import (
    FetchQuery,
    RawItem,
    SourceAdapter,
    SourceConfig,
    SourceHealth,
    _jsonable,
    to_iso,
)
from .github import GitHubAdapter
from .registry import AdapterRegistry

__all__ = [
    "FetchQuery",
    "RawItem",
    "SourceAdapter",
    "SourceConfig",
    "SourceHealth",
    "GitHubAdapter",
    "AdapterRegistry",
    "_jsonable",
    "to_iso",
]
