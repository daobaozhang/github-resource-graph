"""GitHub 主功能归类：固定 13 类目 + LLM 单选 + 一句说明（结构化输出，可缓存）。

- 类目固定（Controlled Taxonomy），LLM 只能从枚举里选 1 个主类，杜绝长尾造词；
- 输入：仓库名 + 英文 description + 已有中文 summary + topics（不额外抓 README，省 GitHub 配额）；
- 输出严格 JSON：primary_category / sub_tags(≤4) / one_line_summary；
- 缓存：repo_classification 表，只对未归类项调用（增量）。
"""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Optional

import requests

from ..storage import DB
from . import llm_client

MODEL_VERSION = "gh-cls-v3"

# 12 类（顺序即展示顺序）：name / 边界说明 / 反例
CATEGORIES: list[dict[str, str]] = [
    {"name": "威胁情报与监控", "desc": "威胁情报(CTI)、IOC、威胁告警与持续监控", "anti": "单纯漏洞扫描/渗透利用→归漏洞扫描与渗透测试"},
    {"name": "漏洞扫描与渗透测试", "desc": "漏洞扫描、CVE、exploit、渗透测试", "anti": "资产/子域名发现→归网络资产测绘"},
    {"name": "网络资产测绘", "desc": "子域名/DNS/IP/端口/攻击面测绘与资产发现", "anti": "个人身份检索→归开源情报与身份溯源"},
    {"name": "开源情报与身份溯源", "desc": "针对人/账号/邮箱/用户名/手机号 的关联检索与身份溯源", "anti": "以持续舆情/内容监控为主→归社媒与舆情采集"},
    {"name": "社媒与舆情采集", "desc": "采集微博/推特/Reddit/Telegram 等社媒内容与舆情监控", "anti": "以个体身份溯源为主→归开源情报与身份溯源"},
    {"name": "新闻与资讯聚合", "desc": "聚合/检索多源资讯或社媒内容做汇总、分析或研究（如 GDELT、social search、RSS 聚合、简报）", "anti": "通用采集框架/单站抓取脚本→归爬虫与数据采集"},
    {"name": "爬虫与数据采集", "desc": "通用爬虫/采集框架/浏览器自动化/单站抓取", "anti": "多源资讯聚合→归新闻与资讯聚合"},
    {"name": "AI Agent 与自动化工作流", "desc": "多步自主规划、工具调用、自动执行、工作流编排", "anti": "仅用 LLM 做搜索/聚合/摘要而无自主多步执行→按内容本质归新闻聚合或爬虫；纯推理/聊天→综合/其他"},
    {"name": "数据分析与可视化", "desc": "数据分析、看板、图表、可视化", "anti": "以采集为主→归爬虫与数据采集"},
    {"name": "开发工具与 DevOps", "desc": "CLI 工具、容器、部署、构建、运维工具链", "anti": "Web 前端应用→归 Web 应用与前端"},
    {"name": "Web 应用与前端", "desc": "网站、前端、UI、管理面板", "anti": "CLI/运维工具→归开发工具与 DevOps"},
    {"name": "综合/其他", "desc": "无法归入以上任一类，或跨多类难以区分", "anti": ""},
]
NAMES = [c["name"] for c in CATEGORIES]


def _cat_table_text() -> str:
    return "\n".join(
        "%d) %s —— %s（反例：%s）" % (i + 1, c["name"], c["desc"], c["anti"])
        for i, c in enumerate(CATEGORIES)
    )


def build_prompt(name: str, desc: str, summary: str, topics: list) -> str:
    return (
        "你是开源项目归类助手。请把下面这个 GitHub 项目归入且仅归入以下 12 个主功能类目中的一个。"
        "必须严格使用类目名称原词，不得自造新类。\n\n类目表：\n" + _cat_table_text() +
        "\n\n判断要点：优先看“核心用途”。若项目兼具相邻两类特征，按核心用途单选主类，另一侧写进 sub_tags。"
        "「AI Agent 与自动化工作流」仅当核心为“多步自主规划与自动执行”；若只是借助大模型做内容搜索/聚合/摘要（即便自称 agent/skill），"
        "按内容本质归新闻聚合或爬虫，不算 Agent。"
        "\n输出严格 JSON（不要任何多余文字）：\n"
        '{"primary_category":"<必须是上面12个名称之一>","sub_tags":["<≤4个细粒度功能标签>"],'
        '"one_line_summary":"<一句中文说明这个项目是干什么的，≤40字>"}\n\n'
        "项目名：" + (name or "") + "\n"
        "描述：" + (desc or "")[:600] + "\n"
        "中文摘要：" + (summary or "")[:300] + "\n"
        "topics：" + ", ".join(str(t) for t in (topics or []))[:400]
    )


def _normalize_cat(cat: str) -> Optional[str]:
    cat = (cat or "").strip()
    if cat in NAMES:
        return cat
    for n in NAMES:
        if n and (n in cat or cat in n):
            return n
    low = cat.lower()
    kmap = [("威胁", "威胁情报与监控"), ("漏洞", "漏洞扫描与渗透测试"), ("资产", "网络资产测绘"),
            ("溯源", "开源情报与身份溯源"), ("身份", "开源情报与身份溯源"),
            ("社媒", "社媒与舆情采集"), ("舆情", "社媒与舆情采集"),
            ("新闻", "新闻与资讯聚合"), ("资讯", "新闻与资讯聚合"),
            ("爬虫", "爬虫与数据采集"), ("采集", "爬虫与数据采集"), ("scrap", "爬虫与数据采集"),
            ("agent", "AI Agent 与自动化工作流"), ("智能体", "AI Agent 与自动化工作流"),
            ("大模型", "综合/其他"), ("llm", "综合/其他"), ("模型", "综合/其他"),
            ("可视化", "数据分析与可视化"), ("看板", "数据分析与可视化"), ("数据", "数据分析与可视化"),
            ("devops", "开发工具与 DevOps"), ("部署", "开发工具与 DevOps"), ("cli", "开发工具与 DevOps"),
            ("前端", "Web 应用与前端"), ("web", "Web 应用与前端"), ("界面", "Web 应用与前端")]
    for k, n in kmap:
        if k in low:
            return n
    return None


_SKILL_TAG = "Skill"


def _normalize_tags(tags: list[str]) -> list[str]:
    """归一碎片化的 skill 细标签（技能库/Agent技能/Claude Skills/技能包…）到统一标签，去重保序。"""
    out: list[str] = []
    seen: set[str] = set()
    for t in tags:
        item = str(t).strip()
        if not item:
            continue
        if "skill" in item.lower() or "技能" in item:
            item = _SKILL_TAG
        key = item.lower()
        if key in seen:
            continue
        seen.add(key)
        out.append(item)
    return out

def classify_one(name: str, desc: str, summary: str, topics: list, config_dir) -> Optional[dict]:
    """单条归类；LLM 不可用/失败返回 None。"""
    cfg = llm_client._llm_cfg(Path(config_dir))
    endpoint = cfg.get("endpoint")
    if not endpoint:
        return None
    api_key = cfg.get("api_key") or os.environ.get("OSINT_LLM_KEY", "")
    model = cfg.get("model", "gpt-4o-mini")
    timeout = float(cfg.get("timeout", 40))
    try:
        resp = requests.post(
            endpoint.rstrip("/") + "/chat/completions",
            headers={"Authorization": f"Bearer {api_key}"} if api_key else {},
            json={"model": model,
                  "messages": [{"role": "user", "content": build_prompt(name, desc, summary, topics)}],
                  "temperature": 0.0, "response_format": {"type": "json_object"}},
            timeout=timeout)
        resp.raise_for_status()
        data = json.loads(resp.json()["choices"][0]["message"]["content"])
        cat = _normalize_cat(data.get("primary_category", ""))
        if not cat:
            return None
        _raw_tags = [str(t)[:24] for t in (data.get("sub_tags") or []) if str(t).strip()]
        tags = _normalize_tags(_raw_tags)[:4]
        one = (data.get("one_line_summary") or "").strip()[:80]
        return {"primary_category": cat, "sub_tags": tags,
                "one_line_summary": one, "model_version": MODEL_VERSION}
    except Exception:  # noqa: BLE001 — 归类失败返回 None，不缓存
        return None


def get_or_build(db: DB, full_name: str, name: str, desc: str, summary: str,
                 topics: list, config_dir) -> Optional[dict]:
    """缓存优先；未命中则调用 LLM 归类并写缓存。"""
    hit = db.get_repo_classification(full_name)
    if hit and hit.get("primary_category") and hit.get("model_version") == MODEL_VERSION:
        return hit
    res = classify_one(name, desc, summary, topics, config_dir)
    if not res:
        return None
    db.set_repo_classification(full_name, res["primary_category"], res["sub_tags"],
                               res["one_line_summary"], res["model_version"])
    return {"full_name": full_name, **res}
