# PBI AI DevKit

> Power BI AI Development Toolkit for Claude Code -- read, search, and modify Power BI models with dual-mode local/remote connectivity.

---

## Overview

### The Power BI + AI Landscape

As of July 2026, there are three main paths for AI assistants to interact with Power BI:

| Solution | Type | Connection | Write Capability |
|----------|------|------------|:---:|
| **Official Power BI MCP (Preview)** | Microsoft | Local modeling / Cloud query | **Read + Write + Query** |
| **Community Power BI MCP** | Open-source | REST API / Local SSAS | Read-only |
| **This Project (PBI AI DevKit)** | Open-source | Local SSAS + Remote REST API | **Read + Write (local)** |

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
| Deployment | npx + config | Manual | **One prompt to Claude** |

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

### Offline BIM editing (separate MCP profile)

Add this entry under `mcpServers` in your local `.mcp.json`, using your installed paths. No SSAS port, running Power BI Desktop, or cloud credentials are required. This does not change the existing FENDI profiles.

```json
"pbi-bim-local": {
  "command": "C:\\path\\to\\python.exe",
  "args": ["-u", "C:\\path\\to\\PBI-AI-DevKit\\server.py", "--bim-local"]
}
```

1. `bim_read_model` takes an absolute `bim_path` for a model summary. Add `table_name` for columns, measures, and partitions; add `measure_name` or `partition_name` to read an expression. Use `expression_name` to read a shared M expression.
2. `bim_validate_structure` checks basic JSON structure, named objects, measure expression shape, and relationship column references. It is not Power BI engine validation.
3. `bim_edit_measure` takes the path, exact table and measure names, and a complete new DAX `expression`. It previews by default. After review, repeat the call with `apply: true` and the preview's `sha256` as `expected_sha256`. If the file has changed, preview again before saving.
4. `bim_edit_partition` edits an existing M or calculated-table DAX partition; incremental-refresh policy partitions are not supported. `bim_edit_expression` edits an existing shared M query/parameter expression.
5. `bim_create_table` previews or creates a basic table with explicit columns and one M or calculated DAX partition. Review column names, data types, and source-column mappings before applying. Offline checks cannot verify M output or DAX results against the declared columns.

All writes preview by default and require the preview's `sha256` to apply. Writes use an atomic replacement in the same directory and byte-for-byte backups that are never overwritten; changed files are rejected as stale. DAX checks cover basic structure, not functions, references, or runtime results. M expressions are not syntax-checked or executed. Without the Power BI engine, successful file edits do not prove a table or partition can process. Work on a copy, verify it in Tabular Editor, and do not save the same file concurrently from both tools.

### Edit Power Query in a local PBIX

Power Query edits target only the local model currently open in Power BI Desktop. Call `discover` and select the port for the intended PBIX, then use `read_power_query_partition` to read the complete M expression and exact partition name. `update_power_query` previews the full diff and returns a `sha256` by default. After reviewing it, apply the same table, partition, and M code with `apply: true` and that preview hash as `expected_sha256`.

The tool uses TOM to update only the selected M partition in Desktop's in-memory model. It does not directly edit the PBIX file, refresh data, or publish. Review the change in Power Query and save the PBIX in Desktop; use a copy for testing. M syntax and data sources are not executed or validated by the write operation. If the partition changes after preview, the apply is rejected. The older file-path-based behavior that replaced an entire `DataMashup` module is disabled because it could overwrite unrelated queries in that module.

### Manual Setup

1. `git clone` this repo
2. `python -m pip install -r requirements.txt`
3. Copy `.mcp.json.template` to `.mcp.json`, update paths
4. Restart Claude Code

---

## Dual-Mode Connection

The server uses a **local-first, remote-fallback** strategy:

| Mode | Trigger | Read | Write | Metadata |
|------|---------|:---:|:---:|----------|
| **Local** | PBIX open in Power BI Desktop (import model) | Full | Full | DMV (real-time) |
| **Live Connection** | PBIX open (live connection / thin report) | — | — | Auto-fallback to remote |
| **Remote (REST+BIM)** | No local PBIX + env var configured | DAX queries | N/A | BIM file |

### Remote Connection Strategy (v1.8.0)

Remote connections now **skip XMLA entirely** and go directly to **REST API + BIM Schema**:

- XMLA endpoint authentication is unreliable on China cloud (Power BI Premium/Fabric required)
- REST API (`executeQueries`) is universally available and works reliably
- BIM file provides schema metadata (tables, columns, measures, DAX expressions)
- **BIM auto-discovery**: set `PBI_target_PATH` or `PBI_BIM_PATH` env var; the server finds the latest matching BIM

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
    "PBI_XMLA_DATABASE": "My Semantic Model",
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

> "What tables and measures are in this model?"

### Find Hidden Dependencies

> "Which measures reference the 'Sales[Amount]' column?"

### Batch Modify Measures (local only)

> "Replace all 'OldColumn' with 'NewColumn' in every measure."

### Write Correct DAX

> "Create a MTD New Customers measure."
> -> Finds existing logic -> builds on it

### DAX Code Quality Review

> "Run a best practice analysis on all my DAX measures."
> -> 18 rules: performance, correctness, maintainability, naming

### Measure Impact Analysis

> "What will break if I change the 'Total Sales' measure?"
> -> Forward dependencies, backward impact, transitive effects

### Analyze Report Structure

> "Which measures are used on the 'Sales Overview' page?"
> -> Lists all visuals, fields, and measure bindings on that page

### Cross-Check Report vs Model

> "Are there any unused measures in this report?"
> -> BIM cross-check against report layout, identifies dead code

### Preview DAX Changes Safely

> "Preview what happens if I replace 'LY' with 'PY' in all measures."
> -> Detects comment-scope conflicts, bracket mismatches, before any write

### Query Remote Models

> "Show me this year's sales by product category."
> -> REST API query against the configured remote dataset

---

## 25 Tools

| Category | Tools |
|----------|-------|
| Discovery | `discover`, `get_model_info`, `get_model_graph` |
| Read | `get_tables`, `get_measures`, `get_columns`, `get_relationships`, `get_roles` |
| Search | `search_dax`, `audit_power_query` |
| Query | `run_dax`, `validate_dax` |
| Analysis | `bpa_analyze`, `dependency_analyze` |
| Report | `report_analyze` (structure/measures/field_usage modes) |
| Export | `export_model_snapshot`, `get_power_query` |
| Create | `create_measure`, `create_table`, `create_column`, `create_relationship` |
| Modify | `replace_in_measure`, `validate_dax_change` |
| Delete | `delete_measure` |
| Batch | `batch_operations` |

---

## FAQ

### Q: "No Power BI Desktop instances found"
**A:** Make sure Power BI Desktop is running with a PBIX file open. Or configure a remote connection.

### Q: Can I modify measures in remote mode?
**A:** No. Write operations require a local PBIX file.

### Q: Does this work on Mac?
**A:** Local mode requires Windows (SSAS engine). Remote mode works cross-platform.

### Q: "pythonnet not found"
**A:** Run `pip install pythonnet`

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
| Version | 1.8.4 |
| License | MIT |
| Python | 3.11+ |
| Dependencies | `requirements.txt` (pythonnet, msal, requests, urllib3) and Power BI Desktop |
| Security | Local: offline / Remote: MSAL encrypted auth |

---

## File Structure

```
+-- server.py               MCP server (26 tools, dual-mode)
+-- ssas_client.py           Connection layer (local + remote + BIM)
+-- launch_fendi_mcp.py      Read-only FENDI PROD/DEV profile launcher
+-- bpa.py                   DAX Best Practice Analyzer (18 rules)
+-- dependency_tracker.py    Measure dependency tracker
+-- bim_reader.py            BIM file reader/writer
+-- power_query.py           Power Query extraction
+-- power_query_ssas.py      Power Query SSAS reader
+-- report_parser.py         PBIX report layout parser
+-- dax_safe_modify.py       DAX modification safety utility
+-- pbix_safe.py             PBIX safe modification (anti-corruption)
+-- setup.bat                One-click deployment
+-- deploy.ps1               Auto-deployment script
+-- requirements.txt
+-- .mcp.json.template       Configuration template
+-- LICENSE
+-- docs/
|   +-- technical-whitepaper.md
|   +-- why-we-built-our-own-mcp.md
+-- tests/
    +-- test_mcp_transport.py
```