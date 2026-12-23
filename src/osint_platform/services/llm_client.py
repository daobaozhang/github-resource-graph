"""LLM 可选增强（GitHub 图谱独立版）。

- 只在配置了 endpoint（config/llm.yaml 或环境变量）且可调用时启用；
- 未配置/不可用 → summarize 返回 None（调用方回退规则/提取式，不阻塞）；
- 去掉热点平台的实体抽取（llm_enhance）与概要预算。
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Optional

import yaml


def _llm_cfg(config_dir: Path) -> dict:
    """读取 llm.yaml；环境变量 OSINT_LLM_ENDPOINT/MODEL/KEY 优先（密钥不落盘）。"""
    p = Path(config_dir) / "llm.yaml"
    cfg = {}
    if p.exists():
        cfg = (yaml.safe_load(p.read_text(encoding="utf-8")) or {}).get("llm") or {}
    llm = dict(cfg)
    if os.environ.get("OSINT_LLM_ENDPOINT"):
        llm["endpoint"] = os.environ["OSINT_LLM_ENDPOINT"]
    if os.environ.get("OSINT_LLM_MODEL"):
        llm["model"] = os.environ["OSINT_LLM_MODEL"]
    if os.environ.get("OSINT_LLM_KEY"):
        llm["api_key"] = os.environ["OSINT_LLM_KEY"]
    if os.environ.get("OSINT_LLM_PROVIDER"):
        llm["provider"] = os.environ["OSINT_LLM_PROVIDER"]
    llm.setdefault("provider", "openai-compatible-gateway")
    return llm


def llm_meta(config_dir: Path) -> dict:
    """返回当前 LLM provider/model。"""
    cfg = _llm_cfg(config_dir)
    return {"provider": cfg.get("provider") or "openai-compatible-gateway",
            "model": cfg.get("model") or ""}


def llm_available(config_dir: Path) -> bool:
    return bool(_llm_cfg(config_dir).get("endpoint"))


def summarize(config_dir: Path, title: str, body: str) -> Optional[str]:
    """用 LLM 生成一两句中文概要；未配置/不可用/出错返回 None（调用方回退提取式）。"""
    cfg = _llm_cfg(config_dir)
    endpoint = cfg.get("endpoint")
    if not endpoint:
        return None
    api_key = cfg.get("api_key") or os.environ.get("OSINT_LLM_KEY", "")
    model = cfg.get("model", "gpt-4o-mini")
    timeout = float(cfg.get("timeout", 30))
    prompt = ("用一到两句话（中文，不超过80字）概括这条内容要点，只输出概要本身，不要任何前缀或引号。\n"
              f"标题：{(title or '')[:200]}\n正文：{(body or '')[:2000]}")
    try:
        import requests
        resp = requests.post(
            endpoint.rstrip("/") + "/chat/completions",
            headers={"Authorization": f"Bearer {api_key}"} if api_key else {},
            json={"model": model,
                  "messages": [{"role": "user", "content": prompt}],
                  "temperature": 0.2},
            timeout=timeout,
        )
        resp.raise_for_status()
        txt = (resp.json()["choices"][0]["message"]["content"] or "").strip()
        return txt[:300] or None
    except Exception:  # noqa: BLE001 — 任何失败都回退提取式
        return None
