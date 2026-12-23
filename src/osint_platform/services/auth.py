"""鉴权（GitHub 图谱独立版）：

- 只读 REST（/api/github/*、/api/freshness/github、/api/health）公开，不要求认证；
- admin：口令登录 + 会话 cookie（HttpOnly / SameSite=Strict）+ CSRF；口令哈希存储、首启强制修改；
- MCP：免 token（自用场景），见 api/mcp_server.py BearerASGIMiddleware。
"""
from __future__ import annotations

import hashlib
import json
import uuid
import os
import secrets
import time
from pathlib import Path
from typing import Any, Optional
from urllib.parse import urlsplit


def _auth_cfg(config: dict) -> dict:
    return config.get("platform", {}).get("auth", {}) or {}


def auth_enabled(config: dict) -> bool:
    return bool(_auth_cfg(config).get("enabled", True))


# ---------- agent token（MCP 免 token 场景仅保留解析，供可选开启） ----------
def resolve_token(config: dict, data_dir: str) -> str:
    """返回 agent token：env → config → 生成并落盘 data/.token。"""
    auth = _auth_cfg(config)
    env_name = auth.get("token_env", "OSINT_PLATFORM_TOKEN")
    tok = os.environ.get(env_name) or auth.get("token") or ""
    if tok:
        return tok
    token_file = Path(data_dir) / ".token"
    if token_file.exists():
        t = token_file.read_text(encoding="utf-8").strip()
        if t:
            return t
    tok = secrets.token_urlsafe(24)
    token_file.parent.mkdir(parents=True, exist_ok=True)
    token_file.write_text(tok, encoding="utf-8")
    return tok


def check(token: Optional[str], expected: str) -> bool:
    if not expected:
        return True
    if not token:
        return False
    return secrets.compare_digest(token, expected)


# ---------- 口令哈希 ----------
def hash_password(password: str, salt: Optional[bytes] = None) -> str:
    salt = salt or secrets.token_bytes(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, 200_000)
    return f"pbkdf2_sha256$200000${salt.hex()}${dk.hex()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        algo, iters, salt_hex, dk_hex = stored.split("$")
        if algo != "pbkdf2_sha256":
            return False
        dk = hashlib.pbkdf2_hmac(
            "sha256", password.encode("utf-8"), bytes.fromhex(salt_hex), int(iters)
        )
        return secrets.compare_digest(dk.hex(), dk_hex)
    except (ValueError, AttributeError):
        return False


class AdminAuth:
    """管理员口令状态：哈希存储，首启生成初始口令并强制修改。"""

    def __init__(self, config: dict, data_dir: str) -> None:
        self.state_path = Path(data_dir) / ".admin.json"
        self.initial_path = Path(data_dir) / ".admin_initial_password"
        env_pw = os.environ.get("OSINT_ADMIN_PASSWORD")
        if env_pw:
            self._state = {"password_hash": hash_password(env_pw), "changed": True}
            self._persist()
        elif self.state_path.exists():
            self._state = json.loads(self.state_path.read_text(encoding="utf-8"))
        else:
            initial = secrets.token_urlsafe(12)
            self._state = {"password_hash": hash_password(initial), "changed": False}
            self.initial_path.parent.mkdir(parents=True, exist_ok=True)
            self.initial_path.write_text(initial, encoding="utf-8")
            self._persist()

    def _persist(self) -> None:
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        self.state_path.write_text(json.dumps(self._state, ensure_ascii=False), encoding="utf-8")

    def verify(self, password: str) -> bool:
        return verify_password(password, self._state.get("password_hash", ""))

    def changed(self) -> bool:
        return bool(self._state.get("changed", False))

    def change(self, new_password: str) -> None:
        self._state = {"password_hash": hash_password(new_password), "changed": True}
        self._persist()
        if self.initial_path.exists():
            self.initial_path.unlink(missing_ok=True)

    def initial_password(self) -> Optional[str]:
        if self.initial_path.exists():
            return self.initial_path.read_text(encoding="utf-8").strip()
        return None


# ---------- 会话 + CSRF ----------
class SessionStore:
    def __init__(self, ttl_seconds: int = 12 * 3600) -> None:
        self._sessions: dict[str, dict[str, Any]] = {}
        self.ttl = ttl_seconds

    def create(self) -> tuple[str, str]:
        sid = secrets.token_urlsafe(24)
        csrf = secrets.token_urlsafe(24)
        self._sessions[sid] = {"csrf": csrf, "created": time.time()}
        return sid, csrf

    def get(self, sid: Optional[str]) -> Optional[dict[str, Any]]:
        if not sid:
            return None
        sess = self._sessions.get(sid)
        if not sess:
            return None
        if time.time() - sess["created"] > self.ttl:
            self._sessions.pop(sid, None)
            return None
        return sess

    def delete(self, sid: Optional[str]) -> None:
        if sid:
            self._sessions.pop(sid, None)


class LoginThrottle:
    """登录失败退避：同一来源连续失败 N 次后指数延迟，抑制口令爆破。"""

    def __init__(self, soft_limit: int = 5, max_delay: float = 8.0) -> None:
        self._fails: dict[str, int] = {}
        self._lock = __import__("threading").Lock()
        self.soft_limit = soft_limit
        self.max_delay = max_delay

    def delay_for(self, key: str) -> float:
        with self._lock:
            n = self._fails.get(key, 0)
        if n < self.soft_limit:
            return 0.0
        return min(self.max_delay, 0.5 * (2 ** (n - self.soft_limit)))

    def record_failure(self, key: str) -> None:
        with self._lock:
            self._fails[key] = self._fails.get(key, 0) + 1
            if len(self._fails) > 1000:
                for k in list(self._fails)[:500]:
                    self._fails.pop(k, None)

    def reset(self, key: str) -> None:
        with self._lock:
            self._fails.pop(key, None)


_login_throttle = LoginThrottle()


def check_csrf(request, session: Optional[dict], config: dict) -> bool:
    """写操作 CSRF 校验：X-CSRF-Token 匹配，或 Origin 属于允许来源。"""
    if not session:
        return False
    token = request.headers.get("x-csrf-token")
    if token and secrets.compare_digest(token, session.get("csrf", "")):
        return True
    origin = request.headers.get("origin")
    if origin:
        allowed = _auth_cfg(config).get("allowed_origins", []) or []
        if origin in allowed:
            return True
        try:
            o = urlsplit(origin)
            if o.scheme not in ("http", "https") or not o.netloc:
                return False
            host_hdr = request.headers.get("host", "")
            known = _auth_cfg(config).get("public_hosts", []) or []
            candidates = {host_hdr.lower()} | {h.lower() for h in known}
            candidates.discard("")
            return o.netloc.lower() in candidates
        except ValueError:
            return False
    return False
