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
| Power Query modify | Not mentioned | No | **Yes (v1.7.3)** |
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
> 2. Run `pip install pythonnet msal`
> 3. Auto-detect Power BI Desktop installation path
> 4. Generate `.mcp.json` configuration
> 5. Install Power BI Skill to `~/.claude/skills/`
> 6. Run `test_connection.py` to verify

Open a PBIX file in Power BI Desktop and you're ready to go.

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
  Remote: BIM Schema + REST API -> Power BI Cloud
```

---

## Dual-Mode Connection

The server uses a **local-first, remote-fallback** strategy:

| Mode | Trigger | Read | Write | Metadata |
|------|---------|:---:|:---:|----------|
| **Local** | PBIX open in Power BI Desktop (import model) | Full | Full | DMV (real-time) |
| **Live Connection** | PBIX open (live connection / thin report) | — | — | Auto-fallback to remote |
| **Remote** | No local PBIX + `PBI_XMLA_SERVER` configured | DAX queries | N/A | BIM auto-discovered |
| **Remote+BIM** | Remote + BIM file found (auto or manual) | DAX queries | N/A | BIM file (auto-discovered) |

### BIM Auto-Discovery (v1.7.1)

When operating in remote mode, the server automatically searches for a matching `.bim` file by extracting keywords from the database name (e.g. `"SalesAndCrm - target_China_FG"` → `salesandcrm`, `fendi`, `china`, `fg`). It scans `D:\LVMH_Max\` recursively, scores each `.bim` file by keyword match count, and picks the latest match. This means you no longer need to set `PBI_BIM_PATH` manually — place the BIM file anywhere in the project directory structure and it will be found.

To customize the search path, set `PBI_BIM_SEARCH_PATH` (e.g. `D:\MyBIMFiles`).

### Live Connection Auto-Fallback (v1.7.0)

When you open a PBIX that is a live connection (thin report) to a published dataset, the MCP server automatically:

1. Detects the live connection by checking the PBIX's `Connections` file
2. Extracts the remote server URL and database name
3. Falls back to remote mode transparently — no manual configuration needed

This means you can query live connection reports without setting `PBI_XMLA_SERVER` and `PBI_XMLA_DATABASE` env vars.

### Remote Connection Configuration

Add to your `.mcp.json`:

```json
{
  "env": {
    "PBI_XMLA_SERVER": "powerbi://api.powerbi.cn/v1.0/myorg/MyWorkspace",
    "PBI_XMLA_DATABASE": "My Semantic Model Name",
    "PBI_USERNAME": "your.email@company.com",
    "PBI_PASSWORD": "your-password",
    "PBI_BIM_PATH": "path/to/model.bim"
  }
}
```

> **Note:** `PBI_BIM_PATH` is optional — BIM files are auto-discovered from the project directory. Only set it if you want to override the auto-detected path. To customize the search directory, use `PBI_BIM_SEARCH_PATH`.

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

### Q: "MCP server unavailable" / Unable to connect
**A:** This was a known bug fixed in v1.7.2 and further hardened in v1.7.3. The server previously exited on any parse error (framing mismatch, BOM, pipe timing). If you still encounter this:
1. Verify `mcp` and `fastmcp` are installed: `pip install mcp fastmcp`
2. Run the verification script: `python .claude/mcp_verify_fix.py`
3. Check `.claude/mcp.json` for correct server configuration

---

## Recent Updates

See [CHANGELOG.md](CHANGELOG.md) for full history.

| Version | Date | Highlights |
|---------|------|------------|
| **1.7.4** | 2026-10-13 | Fixed local mode `execute_dax` column name bracket bug (`[Col]`→`Col`) |
| **1.7.3** | 2026-10-13 | New `update_power_query` tool: modify M code directly in PBIX DataMashup (26 tools) |
| **1.7.2** | 2026-09-16 | MCP crash-on-error fix, UTF-8 BOM handling, error recovery, mcp/fastmcp SDK installed |
| **1.7.1** | 2026-08-11 | BIM auto-discovery, remote mode crash fix (7 tools), graceful error handling |
| **1.7.0** | 2026-07-23 | Live connection auto-detection & fallback, discover PBIX path, cloud detection, DAX error parsing |
| **1.4.3** | 2026-07-14 | PBIX safe modification (`pbix_safe.py`), anti-corruption |
| **1.4.2** | 2026-07-13 | DAX change safety preview (`validate_dax_change`) |
| **1.4.0** | 2026-07-13 | Report layout parsing — unified `report_analyze` tool (structure/measures/field_usage modes) |
| **1.2.0** | 2026-07-13 | Remote REST API, BIM-driven queries, dual-mode connection |

---

## Technical Info

| Item | Detail |
|------|--------|
| Version | 1.7.4 (2026-10) |
| License | MIT |
| Python | 3.11+ |
| Dependencies | pythonnet, msal, Power BI Desktop |
| Security | Local: fully offline / Remote: MSAL encrypted auth |
| Test Suites | 65 |

---

## File Structure

```
PBI-AI-DevKit/
+-- server.py               MCP server (26 tools, dual-mode)
+-- ssas_client.py           Connection layer (local + remote + BIM)
+-- bpa.py                   DAX Best Practice Analyzer (18 rules)
+-- dependency_tracker.py    Measure dependency tracker
+-- bim_reader.py            BIM file reader/writer
+-- power_query.py           Power Query M code reader/writer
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
+-- tests/                   Phase 1-14 (65 test suites)
+-- README.md
```