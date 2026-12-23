"""数据源适配器：抽象基类与数据模型（对齐技术方案 §3.1 / §5.3 / B2 / C4）。"""
from __future__ import annotations

import datetime
import hashlib
import re
from abc import ABC, abstractmethod
from typing import Any, Optional
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from pydantic import BaseModel


class SourceConfig(BaseModel):
    """数据源配置（来自 sources.yaml 或 Web 新增）。"""

    id: str
    name: str
    type: str
    params: dict[str, Any] = {}
    credentials: dict[str, str] = {}
    enabled: bool = True

    def credential(self, name: str) -> Optional[str]:
        """从环境变量读取凭据（配置只存环境变量名，不存明文凭据）。"""
        import os

        env_name = self.credentials.get(name)
        if not env_name:
            return None
        return os.environ.get(env_name) or None


class FetchQuery(BaseModel):
    query: Optional[str] = None
    since: Optional[str] = None
    limit: int = 50


class RawItem(BaseModel):
    """源内唯一键 + 原始返回内容 + 规范化字段。

    engagement 为 JSON 对象（B2）：``{"score":..,"comments":..,"views":..,"raw":..}``，
    不再用单个整数，以便容纳多维指标。
    """

    item_key: str
    raw_payload: dict
    title: Optional[str] = None
    body: Optional[str] = None
    url: Optional[str] = None
    author: Optional[str] = None
    published_at: Optional[str] = None
    engagement: Optional[dict[str, Any]] = None
    metadata: dict = {}

    @property
    def canonical_url(self) -> Optional[str]:
        """跨来源去重用的规范化 URL（去 tracking 参数 / fragment）。"""
        return canonicalize_url(self.url)

    @property
    def content_hash(self) -> str:
        """内容指纹：规范化后的 title + body（C4）。"""
        return compute_content_hash(self.title, self.body)


class SourceHealth(BaseModel):
    state: str = "ok"          # ok | no-results | unreachable | error
    items_returned: int = 0
    detail: Optional[str] = None


class SourceAdapter(ABC):
    source_type: str = ""

    @abstractmethod
    def fetch(self, config: SourceConfig, query: FetchQuery) -> list[RawItem]:
        """抓取原始条目，返回原始返回内容 + 规范化字段。"""

    def validate(self, config: SourceConfig) -> None:
        """校验配置；失败抛 ValueError。"""

    def health(self, config: SourceConfig) -> SourceHealth:
        try:
            items = self.fetch(config, FetchQuery(limit=1))
            state = "ok" if items else "no-results"
            return SourceHealth(state=state, items_returned=len(items))
        except Exception as exc:  # noqa: BLE001
            return SourceHealth(state="error", detail=str(exc)[:300])


def _jsonable(value: Any) -> Any:
    """把不可 JSON 序列化的值（日期 / 对象等）转成可存储形式。"""
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, (list, tuple)):
        return [_jsonable(v) for v in value]
    if isinstance(value, dict):
        return {str(k): _jsonable(v) for k, v in value.items()}
    if isinstance(value, (datetime.datetime, datetime.date)):
        return value.isoformat()
    if isinstance(value, bytes):
        return value.decode("utf-8", "replace")
    return str(value)


def to_iso(epoch_seconds: Any) -> Optional[str]:
    """epoch 秒 → ISO 8601 UTC 字符串。"""
    if epoch_seconds is None:
        return None
    try:
        return datetime.datetime.fromtimestamp(
            float(epoch_seconds), tz=datetime.timezone.utc
        ).isoformat()
    except (TypeError, ValueError, OSError):
        return str(epoch_seconds)


_TRACKING_PARAMS = {
    "utm_source", "utm_medium", "utm_campaign", "utm_term", "utm_content",
    "ref", "ref_src", "source", "fbclid", "gclid", "igshid", "spm",
}


def canonicalize_url(url: Optional[str]) -> Optional[str]:
    """规范化 URL：小写 scheme/host、去 fragment、去 tracking 查询参数。"""
    if not url:
        return None
    raw = url.strip()
    try:
        s = urlsplit(raw)
        if not s.scheme or not s.netloc:
            return raw
        query = [
            (k, v)
            for k, v in parse_qsl(s.query, keep_blank_values=True)
            if k.lower() not in _TRACKING_PARAMS
        ]
        return urlunsplit((s.scheme.lower(), s.netloc.lower(), s.path, urlencode(query), ""))
    except ValueError:
        return raw


def _normalize_text(value: Optional[str]) -> str:
    if not value:
        return ""
    text = re.sub(r"<[^>]+>", " ", value)
    text = re.sub(r"\s+", " ", text).strip()
    return text


def compute_content_hash(title: Optional[str], body: Optional[str]) -> str:
    """规范化后的 title + body 取 sha256（C4 口径）。"""
    material = _normalize_text(title) + "\n" + _normalize_text(body)
    return hashlib.sha256(material.encode("utf-8")).hexdigest()


def compute_body_hash(body: Optional[str]) -> str:
    """仅正文的 sha256（去重第二层：标题有微小差异、正文相同也能判重）。"""
    return hashlib.sha256(_normalize_text(body).encode("utf-8")).hexdigest()
