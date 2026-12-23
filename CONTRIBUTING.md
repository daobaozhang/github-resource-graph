# 贡献指南（CONTRIBUTING.md）

感谢你愿意参与 **GitHub Resource Graph** 的开发！本指南说明如何搭建开发环境、编写代码、运行测试与提交贡献。

## 1. 环境搭建

```bash
# 1. 克隆仓库
git clone https://github.com/daobaozhang/github-resource-graph.git
cd github-resource-graph

# 2. 创建虚拟环境（可选但推荐）
python -m venv .venv
# Windows: .venv\Scripts\activate
# Linux/macOS: source .venv/bin/activate

# 3. 安装依赖
pip install -r requirements-dev.txt   # 含 pytest（开发/测试）
```

- 需要 Python **3.10+**。
- 采集需要网络访问 GitHub API；可设置 `GITHUB_TOKEN` 环境变量提额（可选）。

## 2. 代码结构

```
src/osint_platform/
  storage/      # DB 层（SQLite/PostgreSQL 兼容）+ schema
  services/     # 业务逻辑：github_graph（图谱）/classify/add/readme、采集、调度、配置、鉴权、MCP 工具
  adapters/     # 数据源适配器（GitHub Search API）
  api/          # FastAPI 应用 + MCP 端点
  tools/        # 命令行工具（增量归类）
web/            # cytoscape 知识图谱前端 + freshness 时间线
config/         # config.yaml / sources.yaml / llm.yaml
tests/          # pytest 测试
```

## 3. 代码规范

- **Python 3.10+**，类型注解（`from __future__ import annotations` + `typing`）。
- 遵循 PEP 8 风格；优先使用**标准库**与已声明的依赖，不引入新依赖需在 PR 中说明理由。
- 函数尽量**小而聚焦**，每个公共函数写 docstring。
- **不提交任何凭据**：Token 一律通过环境变量读取（配置只存环境变量名，如 `GITHUB_TOKEN`），严禁硬编码明文 token、口令、密钥。
- 提交前先跑测试与语法检查。

## 4. 运行测试

```bash
python -m pytest tests/ -v
```

测试使用**临时 SQLite 数据库**（`tmp_path` fixture），**不访问网络**，可离线运行。CI 在 push / PR 时自动执行。

新增功能时请同步补充对应测试（`tests/` 下按模块拆分）。

## 5. 本地验证

```bash
python run.py --collect     # 触发一次采集
python run.py --classify    # 触发一次增量归类
python run.py               # 启动服务（http://127.0.0.1:8080）
```

健康检查：

```bash
curl http://127.0.0.1:8080/api/health
```

## 6. 提交信息格式

遵循 [Conventional Commits](https://www.conventionalcommits.org/)：

```
<type>(<scope>): <描述>

# type: feat | fix | docs | style | refactor | test | chore
# scope: 可选，如 storage / services / api / web / config
```

示例：

```
feat(storage): 支持 PostgreSQL 连接池
fix(services): 修复 classify 多主题权重
docs: 补充部署教程
test(api): 增加 github 路由测试
```

## 7. 提交 Pull Request

1. 从 `main` 拉新分支：`git checkout -b feat/my-change`。
2. 提交改动（遵循上面的提交格式）。
3. 推送分支并**打开 Pull Request** 到 `main`。
4. CI 会自动跑测试；**测试全绿**才会合并。
5. 描述中说明改动目的、影响范围与验证方式。

## 8. 报告问题

- 用 **GitHub Issues** 报告 bug 或功能请求。
- Bug 报告请包含：复现步骤、预期行为、实际行为、环境（OS / Python 版本 / 数据库后端）。
- **不要**在 Issue 中粘贴任何 token、口令或密钥。

## 9. 许可

通过提交 Pull Request 即表示你同意你的贡献在项目 [MIT License](LICENSE) 下发布。
