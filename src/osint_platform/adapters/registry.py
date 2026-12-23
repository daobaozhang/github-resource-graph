"""适配器注册表（GitHub 图谱独立版：仅内置 GitHubAdapter）。"""
from __future__ import annotations

from .base import SourceAdapter
from .github import GitHubAdapter

_BUILTIN = [GitHubAdapter]


class AdapterRegistry:
    def __init__(self) -> None:
        self._types: dict[str, type[SourceAdapter]] = {}
        for cls in _BUILTIN:
            self.register(cls)

    def register(self, cls: type[SourceAdapter]) -> None:
        if getattr(cls, "source_type", ""):
            self._types[cls.source_type] = cls

    def get(self, source_type: str) -> type[SourceAdapter]:
        if source_type not in self._types:
            raise KeyError(f"未知适配器类型: {source_type}（可用: {self.types()}）")
        return self._types[source_type]

    def has(self, source_type: str) -> bool:
        return source_type in self._types

    def types(self) -> list[str]:
        return sorted(self._types.keys())
