# GitHub Resource Graph

[![Live Demo](https://img.shields.io/badge/demo-live-2ea44f)](https://news.daobazhang.org/graph-github)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
[![CI](https://github.com/daobaozhang/github-resource-graph/actions/workflows/ci.yml/badge.svg)](https://github.com/daobaozhang/github-resource-graph/actions/workflows/ci.yml)
[![Contributing](https://img.shields.io/badge/contributing-guide-2ea44f)](CONTRIBUTING.md)

> **聚合 · 分类 · 可视化 GitHub 开源项目的知识图谱平台**
>
> 通过 GitHub Search API 按多组功能关键词自动采集热门 / 新晋开源项目，做主功能分类（13 类）与功能关键词标注，提供**相似项目**、**同类对比**、**知识图谱可视化**与 **MCP 只读查询接口**。面向「发现高质量开源项目」场景。

---

## 🎯 项目定位

**为什么做这个？** GitHub 上的开源项目海量且分散，靠关键词搜索难以系统性地发现「某个功能领域有哪些值得关注的项目、它们之间是什么关系」。

本项目把开源项目**聚合成一张知识图谱**：

- 按**主功能大类**浏览（如 AI Agent、开发工具与 DevOps、漏洞扫描与渗透测试、威胁情报与监控、数据分析与可视化…）
- 按**功能关键词**筛选（`osint`、`mcp`、`rag`、`agent`、`crawler`…）
- 点开项目看**相似同类**与**核心功能对比**
- 在**知识图谱**上查看项目间相似关联
- 通过 **MCP 接口**让其他 agent / 客户端程序化查询图谱数据

## ✨ 功能特性

- **多关键词聚合采集**：基于 GitHub Search API，按 30+ 组功能关键词 + 近 30 天新窗口（`@new30d`）+ 活跃窗口（`@active7d`）自动采集入库。
- **主功能分类**：自动把项目归入 13 个主功能大类。
- **功能关键词标注**：按 topics / 简介 / 摘要打标，支持跨类关联。
- **README 中文摘要**（可选，需 LLM）：自动抓取 README 生成一句话中文概要与细标签。
- **相似项目 + 同类对比**：细标签重合 + 文本相似度 Top-K；按**核心功能 / 适用场景**对比。
- **知识图谱可视化**：项目为节点、相似关联为边，交互式图谱（cytoscape）。
- **MCP 只读接口**：6 个工具，供其他 agent / 客户端查询。

## 🖥 在线演示

👉 **https://news.daobazhang.org/graph-github**

- 左侧主功能类目 + 项目列表；点项目弹出**详情**与**同类对比**；右侧知识图谱展示相似关联。
- 支持按项目名 / 仓库名 / 功能关键词模糊搜索。

## 🧰 技术栈

| 层 | 技术 |
|----|------|
| 后端 | Python · FastAPI |
| 数据 | SQLite / PostgreSQL（psycopg2 兼容层） |
| 采集 | GitHub Search API（可选 token 提额） |
| 前端 | 原生 JS + cytoscape.js 知识图谱 |
| 接口 | REST + **MCP**（Streamable HTTP） |
| 分类 | 关键词规则 + 可选 LLM 增强 |

## 🗂 主功能分类（13 类）

AI Agent 与自动化工作流 · 开发工具与 DevOps · 数据分析与可视化 · 漏洞扫描与渗透测试 · 威胁情报与监控 · 爬虫与数据采集 · 社媒与舆情采集 · 网络资产测绘 · 开源情报与身份溯源 · Web 应用与前端 · 新闻与资讯聚合 · 综合/其他

## 🔌 MCP 接口

| 工具 | 说明 |
|------|------|
| `github_search(query, limit)` | 按名称 / 仓库名 / 功能关键词模糊搜索 |
| `github_get(full_name)` | 取单项目详情（主功能归类、细标签、一句话说明、README 摘要） |
| `github_similar(full_name, topk)` | 取某项目的主功能类同类 |
| `github_compare(full_name, limit)` | 取同类对比（选中 + 同类，相似度优先） |
| `github_by_category(category, limit)` | 按主功能类取项目（star 降序） |
| `github_categories()` | 返回各主功能类项目计数 |

## 🚀 安装部署教程

### 1. 环境要求

- Python **3.10+**（开发/验证环境为 3.11）
- 网络可访问 GitHub API（`api.github.com`）
- 可选：Docker + docker-compose（容器部署）

### 2. 安装依赖

```bash
cd github-resource-graph
pip install -r requirements.txt
# 开发/测试额外依赖（pytest）：
pip install -r requirements-dev.txt
```

依赖清单：`fastapi`（Web/REST）、`uvicorn`（ASGI 服务器）、`pydantic`（配置模型）、`requests`（GitHub API 抓取）、`pyyaml`（配置加载）、`mcp`（MCP 端点）、`psycopg2-binary`（可选，PostgreSQL 后端）。开发依赖 `requirements-dev.txt` 额外含 `pytest`。

### 3. 配置说明

| 文件 | 用途 |
|------|------|
| `config/config.yaml` | 平台配置：监听地址/端口、鉴权开关、调度 tick、MCP 响应上限与配额 |
| `config/sources.yaml` | 数据源配置：采集关键词池、每页条数、页数、最低 star、schedule（默认一天两次 `0 */12 * * *`） |
| `config/llm.yaml` | 可选 LLM 增强（默认 `endpoint: ""` 关闭；启用后 README 走中文摘要） |

**GitHub Token（可选，强烈建议）**：GitHub Search API 未认证限额 10 次/分钟、认证 30 次/分钟。设置环境变量即可（凭据**只读环境变量名**，代码不存明文）：

```bash
# Windows (PowerShell)
$env:GITHUB_TOKEN="ghp_xxxxxxxx"
# Linux / macOS
export GITHUB_TOKEN="ghp_xxxxxxxx"
```

> 代码只读 `GITHUB_TOKEN` 环境变量，不会写入配置文件或仓库。

### 4. 启动服务

```bash
python run.py
# 默认 http://127.0.0.1:8080
# 前端图谱：http://127.0.0.1:8080/graph-github
# MCP 端点：http://127.0.0.1:8080/mcp
```

首次启动会自动建表（SQLite `data/github_graph.db`）并从 `config/sources.yaml` seed 数据源。

### 5. 手动触发采集 / 归类

```bash
python run.py --collect     # 触发一次采集后退出（按 sources.yaml 关键词池抓取）
python run.py --classify    # 触发一次增量归类后退出（按关键词规则给未分类项目归类）
```

也可不启动服务、直接命令行触发（`--collect` / `--classify` 会执行完退出，适合 cron 定时）。

### 6. Docker 部署

```bash
docker compose up -d --build
# 浏览器打开 http://localhost:8080/graph-github
```

- `Dockerfile`：python:3.11-slim，安装依赖后启动 `python run.py`。
- `docker-compose.yml`：暴露 8080，挂载 `./data` 持久化，`GITHUB_TOKEN` / `OSINT_LLM_*` 从环境注入。
- 采集仍按 `config/sources.yaml` 的 `schedule` 自动运行（默认一天两次）。

### 7. 切换 PostgreSQL

默认 SQLite（开箱即用，零配置）。切到 PostgreSQL 需设置两个环境变量：

```bash
export OSINT_DB_BACKEND=pg
export OSINT_PG_DSN="postgresql://user:password@host:5432/github_graph"
```

- `OSINT_DB_BACKEND=pg`：启用 psycopg2 兼容层。
- `OSINT_PG_DSN`：PostgreSQL 连接串（库需预先创建，schema 自动建）。
- SQLite 与 PostgreSQL 二选一；PG 适合多副本/大数据量场景。

### 8. MCP 客户端配置示例

```json
{
  "mcpServers": {
    "github-resource-graph": {
      "url": "http://127.0.0.1:8080/mcp",
      "type": "streamable_http"
    }
  }
}
```

默认免 token（自用场景）；如需开启鉴权，把 `config.yaml` 的 `platform.mcp.auth_enabled` 设为 `true`，调用时携带 `Authorization: Bearer <OSINT_PLATFORM_TOKEN>`。

### 9. 验证部署

```bash
# 健康检查
curl http://127.0.0.1:8080/api/health
# 项目分类计数
curl http://127.0.0.1:8080/api/github/categories
# 数据收录新鲜度
curl "http://127.0.0.1:8080/api/freshness/github?hours=24"
```

- 首次部署建议先 `python run.py --collect` 拉取第一批数据，再启动服务。
- 无需 LLM 也能运行（归类走关键词规则兜底；配置 LLM 后启用 README 中文摘要增强）。

## 🗄 数据模型

| 表 | 说明 |
|----|------|
| `normalized_item`（source_id='github'） | 项目主数据（名称、描述、stars、topics、fork/archived、pushed_at 等） |
| `repo_classification` | 主功能分类 + 细标签 + 一句话说明 |
| `repo_readme` | README 抓取与摘要缓存 |

## 📄 许可协议

MIT License。详见 [LICENSE](LICENSE)。

## 🤝 参与贡献

欢迎提交 Pull Request 或 Issue！请先阅读 [CONTRIBUTING.md](CONTRIBUTING.md)（环境搭建、代码规范、提交格式与 PR 流程）。

## 🙌 致谢

数据来源：[GitHub Search API](https://docs.github.com/rest/search)。图谱可视化基于 [cytoscape.js](https://js.cytoscape.org/)。
