# PBI AI DevKit

> Power BI AI Development Toolkit for Claude Code — read, search, and modify Power BI models with dual-mode local/remote connectivity.

---

## Overview

### The Power BI + AI Landscape

As of July 2026, there are three main paths for AI assistants to interact with Power BI:

| Solution | Type | Connection | Write Capability |
|----------|------|------------|:---:|
| **Official Power BI MCP (Preview)** | Microsoft | Local modeling / Cloud query | **Read + Write + Query** |
| **Community Power BI MCP** | Open-source | REST API / Local SSAS | Read-only |
| **This Project (PBI AI DevKit)** | Open-source | Local SSAS + Remote REST API | **Read + Write (local)** |

### Key Findings

1. **Official MCP exists** -- with local (modeling) and remote (query) servers, authentication varies by target
2. **Community solutions are read-only** -- can read metadata, but none support Measure modification
3. **ChatGPT/Copilot integration** -- tied to their respective ecosystems, cannot fully meet our actual business scenario needs

### Feature Comparison

| Capability | Official MCP | Community | This MCP |
|------------|:---:|:---:|:---:|
| Read model metadata | Yes | Yes | Yes |
| Modify Measures | Yes (TMDL) | No | **Yes (TOM)** |
| Create/Delete Measures | Yes | No | **Yes** |
| Create tables/columns | Yes | No | **Yes** |
| Execute DAX queries | Yes | Yes | Yes |
| Full-text DAX search | Not mentioned | Partial | **Full-text** |
| Power Query audit | Not mentioned | No | **Yes** |
| Relationship management | Yes | No | **Yes** |
| Security roles | Yes | No | **Yes** |
| Transactional batch | Yes | No | **Yes** |
| Model topology graph | Yes | No | **Yes** |
| DAX best practice analysis | Not mentioned | No | **Yes (18 rules)** |
| Measure dependency tracking | Not mentioned | No | **Yes (fwd/rev/cycles)** |
| Report layout parsing | No | No | **Yes (pages/visuals/fields)** |
| Report measure usage audit | No | No | **Yes (+ BIM cross-check)** |
| DAX change safety preview | Not mentioned | No | **Yes** |
| PBIX safe modification | Not mentioned | No | **Yes (anti-corruption)** |
| Remote DAX queries | Yes | No | **Yes (REST API)** |
| BIM-driven remote queries | Not mentioned | No | **Yes** |
| Local/remote dual-mode | Yes | No | **Yes (local-first)** |
| Live connection auto-fallback | Not mentioned | No | **Yes (auto-detect)** |
| Auto-discovery | Yes | Manual | **Zero-config** |
| Authentication | Varies | Azure AD | **Local: none / Remote: MSAL** |
| Runtime | Node.js 20+ | Python | Python |
| Deployment | npx + config | Manual | **One prompt to Claude** |
| Offline | Varies | Mixed | **Local: yes / Remote: no** |

### Why Use This?

- **Unified toolchain** -- stay in Claude Code, no need to switch to other AI tools
- **One-prompt deployment** -- non-technical teammates can deploy by sending a GitHub link to Claude
- **Time efficient** -- tool-based access is orders of magnitude faster than manually unzipping PBIX files
- **Reusable** -- works with any Power BI Desktop project

---

## Deployment

### Automatic (Recommended)

Send the following to Claude Code:

> Please download and deploy PBI AI DevKit from GitHub:
> https://github.com/WenfengGu/PBI-AI-DevKit
>
> 1. Download and extract to `%USERPROFILE%\PBI-AI-DevKit`
> 2. From the installed DevKit directory, run `python -m pip install -r requirements.txt`
> 3. Auto-detect Power BI Desktop installation path
> 4. Generate `.mcp.json` configuration
> 5. Install Power BI Skill to `~/.claude/skills/`
> 6. Run `test_connection.py` to verify

Open a PBIX file in Power BI Desktop and you're ready to go.

### Updating an existing device

1. Download the ZIP for the intended version from [GitHub Releases](https://github.com/WenfengGu/PBI-AI-DevKit/releases) and extract it to a new folder. Keep your old installation and MCP configuration as a backup.
2. In the new folder, install dependencies with `python -m pip install -r requirements.txt`, using the same Python executable configured for MCP.
3. Update only the `server.py` path in the active MCP configuration and keep its existing `env` settings. Restart Claude Code and confirm the expected version in the MCP startup log.

Do not run `deploy.ps1` over an existing installation: it replaces the install directory.

### FENDI PROD and DEV profiles

The optional `launch_fendi_mcp.py` starts a dedicated read-only profile. Configure both profiles in your local MCP config and pass that config path and profile name to the launcher. Use `fendi-prod` with its fixed semantic model; `fendi-dev` needs only the DEV workspace URL. In DEV, call `discover` first, then pass the exact model name or ID as `model` to `run_dax` or `get_model_info`. DEV has no default model.

Example launcher arguments (replace paths and connection values locally; do not commit credentials or workspace details):

```json
{
  "command": "C:\\path\\to\\python.exe",
  "args": [
    "-u",
    "C:\\path\\to\\PBI-AI-DevKit\\launch_fendi_mcp.py",
    "C:\\path\\to\\your-mcp-config.json",
    "fendi-dev"
  ]
}
```

In the local config, define `fendi-prod` with `PBI_XMLA_SERVER` and its fixed `PBI_XMLA_DATABASE`; define `fendi-dev` with only `PBI_XMLA_SERVER` pointing at the intended workspace. The launcher can reuse PROD authentication settings when needed, but DEV never inherits PROD's model selection. These profiles are read-only and do not fall back to local Power BI Desktop or each other.

### 本地 BIM 编辑（独立 MCP）

将以下条目加入本机 `.mcp.json` 的 `mcpServers`，并将路径替换为实际安装路径。不需要 SSAS 端口、打开 Power BI Desktop 或配置云端凭据，也不会改变已有的 FENDI 配置。

```json
"pbi-bim-local": {
  "command": "C:\\path\\to\\python.exe",
  "args": ["-u", "C:\\path\\to\\PBI-AI-DevKit\\server.py", "--bim-local"]
}
```

1. `bim_read_model`：传入 `.bim` 文件的绝对路径 `bim_path`，查看模型摘要。加上 `table_name` 可查看列、度量名称和分区；再加 `measure_name` 或 `partition_name` 读取对应表达式。`expression_name` 用于读取共享 M 表达式。
2. `bim_validate_structure`：检查 JSON、表内重名、度量表达式格式和关系引用等基本结构。不是 Power BI 引擎校验。
3. `bim_edit_measure`：传入文件路径、精确表名、精确度量名和完整的新 `expression`。默认只预览。确认后用同样参数加 `apply: true` 和预览返回的 `sha256`（作为 `expected_sha256`）提交。文件已变化则拒绝保存。
4. `bim_edit_partition`：编辑现有 M 或计算表 DAX 分区；不支持增量刷新策略分区。`bim_edit_expression` 可编辑已有的共享 M 查询／参数表达式。
5. `bim_create_table`：预览或创建带显式列定义和单个 M／计算 DAX 分区的基础表。提交前须检查 `columns` 的列名、数据类型和源列映射。M 查询输出、DAX 计算结果与列定义之间的对应关系无法离线验证。

所有写入默认只预览；用户审核后用预览返回的 `sha256` 提交。写入使用同目录临时文件原子替换，备份原始字节且不会覆盖已有备份；文件从预览后发生变化则拒绝写入。DAX 检查仅涵盖基本结构，不验证函数、引用或运行结果；M 不做语法或数据源验证。无法连接 Power BI 引擎的工具不能保证新表／分区能处理成功。请先复制 BIM，在 Tabular Editor 验证；避免同时由 MCP 和 Tabular Editor 保存同一文件。

### 本地 Power Query 修改

Power Query 修改仅适用于 Power BI Desktop 中当前打开的本地模型。先调用 `discover` 并确认目标 PBIX 的端口；用 `read_power_query_partition` 读取指定表的完整 M 分区和分区名。调用 `update_power_query` 默认只返回完整差异和预览 `sha256`；审核无误后，再以相同的表、分区和 M 代码传入 `apply: true` 及该 `expected_sha256`。

此操作通过 TOM 更新 Desktop 内存中的指定 M 分区，不直接编辑 PBIX 文件、不刷新数据、不发布。成功后仍须在 Power BI Desktop 中检查 Power Query 并保存 PBIX；建议只对副本操作。M 语法和数据源不会在写入时执行验证。如果预览后分区内容有变化，应用会被拒绝。旧版按文件路径重写整个 `DataMashup` 模块的行为已停用，避免意外覆盖同一模块中的其他查询。

### Troubleshooting Claude Code MCP hangs

- Check the `command` and `args` in the active `.mcp.json`. A workspace copy and the installed copy under `%USERPROFILE%\PBI-AI-DevKit` may differ; patch the copy actually launched.
- After updating the installed server, reconnect both DevKit MCP entries or reload the VS Code window. Existing Python processes retain the previous code.
- This server implements the `2024-11-05` initialize handshake. An unsupported `server/discover` probe returns `-32601` so newer clients can fall back; it must not return an initialize result as discovery success.
- All stdout is reserved for newline-delimited JSON. Tool start/finish messages and authentication diagnostics go to stderr. A start message without a finish message identifies an in-progress tool rather than an initialization failure.
- MCP calls cannot wait for interactive device-code login. If credentials fail or the cached token expires, the tool returns an authentication error. To refresh it, open an interactive terminal in the installed DevKit directory and run:

  ```powershell
  python -c "from ssas_client import acquire_token; acquire_token('powerbi://api.powerbi.cn/', force_refresh=True)"
  ```

  Use the server URL configured for your cloud (global Power BI uses `powerbi://api.powerbi.com/`). Complete the displayed login and retry the tool. The command does not print the token.
- Run offline regressions with `python -m unittest discover -s tests -p test_mcp_transport.py -v`. These tests require the normal DevKit dependencies and Power BI Desktop assemblies, but do not query or modify a model.
- In the maintainer checkout, `python build_release.py` runs the pre-release checks and MCP regressions before packaging, then reruns them against `release/`. Any failure stops the build.

### Architecture

```
Skill Layer (Auto-triggered)
  Trigger words -> Power BI tools
  -------------------------------------------
MCP Server (26 tools)
  discover, get_measures, search_dax
  replace_in_measure, run_dax, create_measure
  get_power_query, audit_power_query
  bpa_analyze, dependency_analyze
  batch_operations, get_model_graph
  report_analyze, validate_dax_change
  -------------------------------------------
Connection Layer (Local-first, Remote-fallback)
  Local:  ADOMD.NET + TOM -> msmdsrv.exe
  Remote: BIM Schema + REST API -> Power BI Cloud (no XMLA)
```

---

## Dual-Mode Connection

The server uses a **local-first, remote-fallback** strategy:

| Mode | Trigger | Read | Write | Metadata |
|------|---------|:---:|:---:|----------|
| **Local** | PBIX open in Power BI Desktop (import model) | Full | Full | DMV (real-time) |
| **Live Connection** | PBIX open (live connection / thin report) | — | — | Auto-fallback to remote |
| **Remote (REST+BIM)** | No local PBIX + `PBI_XMLA_SERVER` configured | DAX queries | N/A | BIM file |

### Remote Connection Strategy (v1.8.0)

Remote connections now **skip XMLA entirely** and go directly to **REST API + BIM Schema**:

- XMLA endpoint authentication is unreliable on China cloud (Power BI Premium/Fabric required)
- REST API (`executeQueries`) is universally available and works reliably
- BIM file provides schema metadata (tables, columns, measures, DAX expressions)
- **BIM auto-discovery**: set `PBI_target_PATH` or `PBI_BIM_PATH` env var; the server finds the latest matching BIM
- **Token + ID caching**: workspace/dataset IDs cached alongside token → warm cache connections ~0.05s, only 1 API call per query

### Live Connection Auto-Fallback

Introduced in v1.7.0; the behavior below describes v1.8.4.

In `auto` mode, when a thin-report PBIX has no local model database:

1. The server uses the remote server URL and database name discovered from the PBIX's `Connections` file, when available.
2. If the remote endpoint cannot be detected, it falls back to the configured `PBI_XMLA_SERVER` and `PBI_XMLA_DATABASE`.
3. If neither is available, it returns an explicit error asking you to configure the remote connection.

**Requirements and limitations:**

- Automatic endpoint detection removes the need to configure the endpoint manually, not the need for authentication or dataset permissions.
- Remote queries use REST API; schema tools additionally require a matching BIM file, supplied through `PBI_BIM_PATH` or found by BIM auto-discovery.
- If authentication requires interactive login, an MCP call returns an authentication error rather than waiting for device-code input. Complete login in an interactive terminal and retry.
- Local-only and write operations do not fall back to remote mode. Model writes require a local import-model PBIX, not a thin report.

### Remote Connection Configuration

Add to your `.mcp.json`:

```json
{
  "env": {
    "PBI_XMLA_SERVER": "powerbi://api.powerbi.cn/v1.0/myorg/MyWorkspace",
    "PBI_XMLA_DATABASE": "My Semantic Model Name",
    "PBI_USERNAME": "your.email@company.com",
    "PBI_PASSWORD": "your-password",
    "PBI_BIM_PATH": "path/to/model.bim",
    "PBI_target_PATH": "path/to/project/root"
  }
}
```

- `PBI_BIM_PATH`: exact BIM file path (highest priority)
- `PBI_target_PATH`: project root for BIM auto-discovery; searches PROD > DEV folders

---

## What Can It Do?

### Explore Your Model

Ask Claude to understand the model structure instantly:

> "What tables and measures are in this model?"

### Find Hidden Dependencies

Search across all DAX expressions:

> "Which measures reference the 'Sales[Amount]' column?"

### Batch Modify Measures

Rename columns across dozens of measures at once (local mode only):

> "Replace all references to 'OldColumn' with 'NewColumn' in every measure."

### Write Correct DAX

Claude understands existing business logic before creating new measures:

> "Create a MTD New Customers measure."
> -> Finds existing `[NEW CLIENTS]` logic -> builds on it

### Audit Power Query

Get optimization suggestions for your M code:

> "Audit my Power Query for query folding issues."

### DAX Code Quality Review

18 rules covering performance, correctness, maintainability, and naming:

> "Run a best practice analysis on all my DAX measures."

### Measure Impact Analysis

Understand ripple effects before making changes:

> "What will break if I change the 'Total Sales' measure?"
> -> Shows forward dependencies, backward impact, and transitive effects

### Analyze Report Structure

Understand which measures and fields are used on each report page:

> "Which measures are used on the 'Sales Overview' page?"
> -> Lists all visuals, fields, and measure bindings on that page

### Cross-Check Report vs Model

Find measures that exist in the model but are never used in any report:

> "Are there any unused measures in this report?"
> -> BIM cross-check against report layout, identifies dead code

### Preview DAX Changes Safely

Verify modifications before applying them:

> "Preview what happens if I replace 'LY' with 'PY' in all measures."
> -> Detects comment-scope conflicts, bracket mismatches, before any write

### Query Remote Models

When no local PBIX is open, automatically query cloud datasets:

> "Show me this year's sales by product category."
> -> REST API query against the configured remote dataset

### BIM-Driven Remote Exploration

Combine BIM schema knowledge with live data:

> "What columns does the Customer table have? What are the distinct regions?"
> -> BIM provides schema (column names), REST API provides data (values)

---

## FAQ

### Q: "No Power BI Desktop instances found"
**A:** Make sure Power BI Desktop is running with a PBIX file open. Or configure a remote connection.

### Q: Can I use both local and remote simultaneously?
**A:** Local takes priority. Open a PBIX -> local mode. Close PBIX -> remote fallback.

### Q: Can I modify measures in remote mode?
**A:** No. Write operations require a local PBIX file. The server will tell you.

### Q: Does this work on Mac?
**A:** Local mode requires Windows (SSAS engine). Remote mode works cross-platform via REST API.

### Q: "pythonnet not found"
**A:** Re-run `setup.bat` or manually: `pip install pythonnet`

---

## Recent Updates

See [CHANGELOG.md](CHANGELOG.md) for full history.

| Version | Date | Highlights |
|---------|------|------------|
| **1.8.4** | 2026-12-13 | Standalone offline BIM MCP: read and validate BIM, preview-safe measure/M/DAX partition edits, shared M expressions, and basic table creation |
| **1.8.3** | 2026-12-13 | Separate FENDI profiles; DEV workspace model discovery with required exact per-call selection |
| **1.8.2** | 2026-12-12 | Remote REST+BIM validation, relationship metadata, model graph, snapshot, DAX search and BPA fixes |
| **1.8.1** | 2026-12-12 | MCP reliability, DMV column metadata compatibility, accurate tool errors and complete runtime dependencies |
| **1.8.0** | 2026-07-26 | Remote strategy optimized: skip XMLA, REST+BIM direct, BIM auto-discovery, SSL fix |
| **1.7.0** | 2026-07-23 | Live connection auto-detection & fallback, discover PBIX path, cloud detection, DAX error parsing |
| **1.4.3** | 2026-07-14 | PBIX safe modification (`pbix_safe.py`), anti-corruption |
| **1.4.2** | 2026-07-13 | DAX change safety preview (`validate_dax_change`) |
| **1.4.0** | 2026-07-13 | Report layout parsing — unified `report_analyze` tool (structure/measures/field_usage modes) |
| **1.2.0** | 2026-07-13 | Remote REST API, BIM-driven queries, dual-mode connection |

---

## Technical Info

| Item | Detail |
|------|--------|
| Version | 1.8.4 (2026-12-13) |
| License | MIT |
| Python | 3.11+ |
| Dependencies | `requirements.txt` (pythonnet, msal, requests, urllib3) and Power BI Desktop |
| Security | Local: fully offline / Remote: MSAL encrypted auth |
| Test Suites | 42 |

---

## File Structure

```
PBI-AI-DevKit/
+-- server.py               MCP server (26 tools, dual-mode)
+-- ssas_client.py           Connection layer (local + remote + BIM)
+-- launch_fendi_mcp.py      Read-only FENDI PROD/DEV profile launcher
+-- bpa.py                   DAX Best Practice Analyzer (18 rules)
+-- dependency_tracker.py    Measure dependency tracker
+-- bim_reader.py            BIM file reader/writer
+-- power_query.py           Power Query extraction module
+-- power_query_ssas.py      Power Query SSAS reader
+-- report_parser.py         PBIX report layout parser
+-- dax_safe_modify.py       DAX modification safety utility
+-- pbix_safe.py             PBIX safe modification (anti-corruption)
+-- setup.bat                One-click deployment
+-- test_connection.py       Connection test
+-- deploy.ps1               Auto-deployment script
+-- requirements.txt         Python dependencies
+-- .mcp.json.template       Configuration template (incl. remote)
+-- CHANGELOG.md              Version history
+-- LICENSE
+-- .claude/
|   +-- skills/
|       +-- powerbi-model.md Skill file (dual-mode triggers)
+-- docs/
|   +-- technical-whitepaper.md
|   +-- ...
+-- tests/                   31 test suites
+-- README.md
```