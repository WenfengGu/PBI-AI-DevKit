#!/usr/bin/env python
"""
Power BI Model MCP Server (Self-Contained)
===========================================
Reads and modifies Power BI Desktop dataset models via local SSAS instance.
Implements MCP JSON-RPC 2.0 protocol over stdio.

Requirements:
  - Runtime dependencies (python -m pip install -r requirements.txt)
  - Power BI Desktop running with a PBIX file open
"""

import argparse
import os
import sys
import json
import json as _json
import traceback
import logging
import time
import uuid
from difflib import unified_diff
from contextlib import redirect_stdout
from dataclasses import dataclass
from pathlib import Path

# Log to stderr to keep stdout clean for MCP protocol
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    stream=sys.stderr,
)
log = logging.getLogger("pbi-mcp")

sys.path.insert(0, str(Path(__file__).parent))

from ssas_client import (
    discover_pbi_instances,
    connect_to_instance,
    connect_to_remote,
    RemotePowerBI,
    RemotePowerBIWithSchema,
    get_database_name,
    list_databases,
    get_all_tables,
    get_all_measures,
    get_all_columns,
    execute_dmv,
    execute_dax,
    replace_in_measure,
    _find_bim_file,
)
from power_query_ssas import (
    get_power_query_m_code,
    analyze_power_query as analyze_m_code,
)
import power_query_tom
from bpa import DaxAnalyzer, analyze_measures
from dependency_tracker import DependencyTracker, build_and_analyze
from report_parser import ReportParser, VISUAL_LABELS, SKIP_TYPES
from dax_safe_modify import DaxModifier
from bim_reader import BimModel, expression_text

SERVER_NAME = "powerbi-model"
SERVER_VERSION = "1.8.4"

# ──────────────────────────────────────────────────────────────
#  MCP Protocol
# ──────────────────────────────────────────────────────────────

class EofSignal:
    """Sentinel to distinguish true EOF from parse errors."""
    pass

EOF = EofSignal()

def read_message() -> dict | EofSignal | None:
    """Read a JSON-RPC message from stdin. Supports both:
    - Content-Length framed (MCP classic): Content-Length: N\r\n\r\n{body}
    - Newline-delimited JSON (MCP streamable): {body}\n

    Returns:
        dict: Successfully parsed message
        EOF: True EOF (stdin closed)
        None: Parse error (caller should retry)
    """
    try:
        # Read first line to determine framing
        first_line = sys.stdin.buffer.readline()
        if not first_line:
            return EOF  # True EOF — stdin closed

        first_line = first_line.strip()

        # Strip UTF-8 BOM if present (some clients write BOM before Content-Length)
        if first_line.startswith(b"\xef\xbb\xbf"):
            first_line = first_line[3:].lstrip()

        # Skip empty lines (robustness: handle leading whitespace)
        if not first_line:
            return None

        # Newline-delimited JSON: first line is the JSON body
        if first_line.startswith(b"{"):
            return json.loads(first_line.decode("utf-8"))

        # A malformed JSON line is not a header block: do not wait for
        # a blank line and accidentally consume the next MCP request.
        if not first_line.lower().startswith((b"content-length:", b"content-type:")):
            log.warning("Expected a JSON object or Content-Length header")
            return None

        # Content-Length framing: parse headers
        content_length = None
        line = first_line
        while line:
            if line.lower().startswith(b"content-length:"):
                try:
                    content_length = int(line.split(b":", 1)[1].strip())
                except (ValueError, IndexError):
                    log.warning(f"Invalid Content-Length value: {line}")
                    return None
            line = sys.stdin.buffer.readline().rstrip(b"\r\n")

        if content_length is None:
            log.warning("No Content-Length header found in: %s", first_line[:80])
            return None

        if content_length < 0 or content_length > 100 * 1024 * 1024:  # max 100MB
            log.warning(f"Content-Length out of range: {content_length}")
            return None

        # Read body bytes
        body_bytes = sys.stdin.buffer.read(content_length)
        if len(body_bytes) != content_length:
            log.warning(f"Short read: expected {content_length} bytes, got {len(body_bytes)}")
            return None

        return json.loads(body_bytes.decode("utf-8"))
    except json.JSONDecodeError as e:
        log.error(f"JSON parse error: {e}")
        return None
    except Exception as e:
        log.error(f"Read error: {e}")
        traceback.print_exc(file=sys.stderr)
        return None

def send_message(msg: dict):
    """Send newline-delimited JSON on the MCP stdio transport."""
    body = json.dumps(msg, ensure_ascii=False)
    body_bytes = body.encode("utf-8")
    # Use newline-delimited JSON (matching Claude Code's request format)
    # for better Windows pipe compatibility
    sys.stdout.buffer.write(body_bytes + b"\n")
    sys.stdout.buffer.flush()

def send_response(req_id, result):
    send_message({"jsonrpc": "2.0", "id": req_id, "result": result})

def send_error(req_id, code, message, data=None):
    err = {"code": code, "message": message}
    if data is not None:
        err["data"] = data
    send_message({"jsonrpc": "2.0", "id": req_id, "error": err})

# ──────────────────────────────────────────────────────────────
#  Tool Definitions
# ──────────────────────────────────────────────────────────────

TOOLS = [
    {
        "name": "discover",
        "description": "Discover running PBI Desktop instances with SSAS ports.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "get_model_info",
        "description": "Get model summary: database name, table/measure/column counts.",
        "inputSchema": {
            "type": "object",
            "properties": {
            },
        },
    },
    {
        "name": "get_tables",
        "description": "Get all tables in the Power BI model.",
        "inputSchema": {
            "type": "object",
            "properties": {
            },
        },
    },
    {
        "name": "get_measures",
        "description": "Get all measures with name, table, DAX expression, display folder.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "table_filter": {"type": "string", "description": "Filter by table name"},
                "name_filter": {"type": "string", "description": "Filter by measure name"},
            },
        },
    },
    {
        "name": "get_columns",
        "description": "Get all columns for a specific table.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "table": {"type": "string", "description": "Table name (exact match)"},
            },
            "required": ["table"],
        },
    },
    {
        "name": "search_dax",
        "description": "Search all measure DAX expressions for a pattern.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "pattern": {"type": "string", "description": "Search pattern in DAX"},
                "case_sensitive": {"type": "boolean", "description": "Case sensitive (default: false)"},
            },
            "required": ["pattern"],
        },
    },
    {
        "name": "run_dax",
        "description": "Run a DAX query against the model. Use EVALUATE syntax.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "DAX query (EVALUATE ...)"},
            },
            "required": ["query"],
        },
    },
    {
        "name": "replace_in_measure",
        "description": "Replace text in a measure's DAX expression.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "table_name": {"type": "string", "description": "Table name"},
                "measure_name": {"type": "string", "description": "Measure name"},
                "old_text": {"type": "string", "description": "Text to replace"},
                "new_text": {"type": "string", "description": "Replacement text"},
            },
            "required": ["table_name", "measure_name", "old_text", "new_text"],
        },
    },
    {
        "name": "get_power_query",
        "description": "Read Power Query M code for a table. Returns code, step count, complexity score.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "table": {"type": "string", "description": "Table name (exact match)"},
            },
        },
    },
    {
        "name": "read_power_query_partition",
        "description": "Read complete M expressions and exact partition names for one table in a running local Power BI Desktop model.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "table_name": {"type": "string", "description": "Exact table name in the local model."},
                "partition_name": {"type": "string", "description": "Optional exact M partition name; omit to read all M partitions in the table."},
                "port": {"type": "integer", "description": "Optional local Power BI Desktop SSAS port from discover."},
            },
            "required": ["table_name"],
        },
    },
    {
        "name": "audit_power_query",
        "description": "Audit Power Query M code for optimization: query folding, duplicates, complexity.",
        "inputSchema": {
            "type": "object",
            "properties": {
            },
        },
    },
    {
        "name": "update_power_query",
        "description": "Two-phase edit of one M partition in the currently open local Power BI Desktop model. First call previews the complete change; apply only after user approval by passing the preview sha256. This edits the in-memory Desktop model, does not directly rewrite the PBIX file, save the report, or refresh data.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "table_name": {"type": "string", "description": "Exact table name in the local model."},
                "partition_name": {"type": "string", "description": "Exact M partition name returned by read_power_query_partition."},
                "new_code": {"type": "string", "description": "Complete replacement M expression for this partition."},
                "apply": {"type": "boolean", "default": False, "description": "False previews only; true applies the reviewed change to the running Desktop model."},
                "expected_sha256": {"type": "string", "description": "The sha256 returned by the matching preview; required when apply is true."},
                "port": {"type": "integer", "description": "Optional local Power BI Desktop SSAS port from discover."},
            },
            "required": ["table_name", "partition_name", "new_code"],
        },
    },
    {
        "name": "get_relationships",
        "description": "Get all table relationships with columns, active status, cross-filter direction.",
        "inputSchema": {
            "type": "object",
            "properties": {
            },
        },
    },
    {
        "name": "validate_dax",
        "description": "Validate a DAX expression without creating a measure.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "expression": {"type": "string", "description": "DAX expression"},
            },
            "required": ["expression"],
        },
    },
    {
        "name": "export_model_snapshot",
        "description": "Export model JSON snapshot: tables, measures with DAX, relationships, summary.",
        "inputSchema": {
            "type": "object",
            "properties": {
            },
        },
    },
    {
        "name": "create_measure",
        "description": "Create a new measure with table, name, DAX expression, optional display folder and format.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "table_name": {"type": "string", "description": "Table name"},
                "measure_name": {"type": "string", "description": "Measure name"},
                "expression": {"type": "string", "description": "DAX expression"},
                "display_folder": {"type": "string", "description": "Display folder"},
                "format_string": {"type": "string", "description": "Format string (e.g. '#,0')"},
                "description": {"type": "string", "description": "Description"},
            },
            "required": ["table_name", "measure_name", "expression"],
        },
    },
    {
        "name": "delete_measure",
        "description": "Delete a measure by table and name.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "table_name": {"type": "string", "description": "Table containing the measure"},
                "measure_name": {"type": "string", "description": "Measure name"},
            },
            "required": ["table_name", "measure_name"],
        },
    },
    {
        "name": "get_roles",
        "description": "Get security roles with members and table filter permissions.",
        "inputSchema": {
            "type": "object",
            "properties": {
            },
        },
    },
    {
        "name": "create_relationship",
        "description": "Create a relationship between two columns in different tables.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "from_table": {"type": "string", "description": "Source table"},
                "from_column": {"type": "string", "description": "Source column"},
                "to_table": {"type": "string", "description": "Target table"},
                "to_column": {"type": "string", "description": "Target column"},
            },
            "required": ["from_table", "from_column", "to_table", "to_column"],
        },
    },
    {
        "name": "create_table",
        "description": "Create a calculated table with ROW expression.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "table_name": {"type": "string", "description": "Table name"},
                "expression": {"type": "string", "description": "M expression for the table partition (e.g. ROW(\"Col1\", \"Value\"))"},
                "description": {"type": "string", "description": "Description"},
            },
            "required": ["table_name", "expression"],
        },
    },
    {
        "name": "create_column",
        "description": "Add a column to an existing table.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "table_name": {"type": "string", "description": "Table name"},
                "column_name": {"type": "string", "description": "Column name"},
                "data_type": {"type": "string", "description": "Data type: String/Int64/Double/Boolean/DateTime/Decimal"},
                "source_column": {"type": "string", "description": "Source column (defaults to column_name)"},
            },
            "required": ["table_name", "column_name", "data_type"],
        },
    },
    {
        "name": "batch_operations",
        "description": "Execute multiple operations in a single transaction with rollback.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "operations": {
                    "type": "array",
                    "description": "List of operations with action, table_name, measure_name, and params",
                    "items": {"type": "object"}
                },
            },
            "required": ["operations"],
        },
    },
    {
        "name": "get_model_graph",
        "description": "Get model topology: all tables with columns, relationships with cross-filter directions.",
        "inputSchema": {
            "type": "object",
            "properties": {
            },
        },
    },
    {
        "name": "bpa_analyze",
        "description": "Run DAX Best Practice Analyzer: DIVIDE, SWITCH, redundant CALCULATE, hardcoded values, and more. Returns errors/warnings/suggestions.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "table_filter": {"type": "string", "description": "Filter by table name"},
            },
        },
    },
    {
        "name": "dependency_analyze",
        "description": "Analyze measure dependencies: forward, backward, circular, orphans, most-used. Use before modifying any measure.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "measure_name": {"type": "string", "description": "Measure name (optional)"},
                "table": {"type": "string", "description": "Table name (optional)"},
            },
        },
    },
    {
        "name": "report_analyze",
        "description": "Analyze PBIX report: structure, measures, or field usage.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "mode": {"type": "string", "description": "structure | measures | field_usage"},
                "pbix_path": {"type": "string", "description": "Path to PBIX or Layout JSON (auto-discover)"},
                "page": {"type": "string", "description": "Filter by page (mode=structure)"},
                "cross_check": {"type": "boolean", "description": "Cross-check BIM for unused measures (mode=measures)"},
                "bim_path": {"type": "string", "description": "Path to BIM file (mode=measures)"},
                "field_name": {"type": "string", "description": "Measure/column name (mode=field_usage)"},
            },
            "required": ["mode"],
        },
    },
    {
        "name": "validate_dax_change",
        "description": "Preview DAX modification: detect comment scope, bracket mismatches. Use before any DAX change.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "expression": {"type": "string", "description": "Current DAX expression"},
                "old_text": {"type": "string", "description": "Text to replace"},
                "new_text": {"type": "string", "description": "Replacement text"},
            },
            "required": ["expression", "old_text", "new_text"],
        },
    },
]

_REMOTE_TOOLS = {"discover", "get_model_info", "run_dax", "validate_dax_change"}
_REMOTE_BIM_TOOLS = {
    "get_tables", "get_measures", "get_columns", "search_dax", "get_relationships",
    "validate_dax", "export_model_snapshot", "get_model_graph", "bpa_analyze",
    "dependency_analyze",
}

_BIM_PATH = {"type": "string", "description": "Absolute path to a local .bim file."}
_BIM_TABLE = {"type": "string", "description": "Exact BIM table name."}
_BIM_MEASURE = {"type": "string", "description": "Exact name of an existing measure in that table."}
_BIM_PARTITION = {"type": "string", "description": "Exact partition name in the selected table."}
_BIM_EXPRESSION = {"type": "string", "description": "Complete replacement M or DAX expression."}
_BIM_WRITE_FIELDS = {
    "apply": {"type": "boolean", "default": False, "description": "Write only after preview and user approval."},
    "expected_sha256": {"type": "string", "description": "Preview's sha256, required when apply is true."},
}
BIM_TOOLS = [
    {
        "name": "bim_read_model",
        "description": "Read a local BIM summary, table columns and measure names, or a single measure's DAX.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "bim_path": _BIM_PATH, "table_name": _BIM_TABLE, "measure_name": _BIM_MEASURE,
                "partition_name": _BIM_PARTITION, "expression_name": {"type": "string", "description": "Exact shared M expression name."},
            },
            "required": ["bim_path"],
            "additionalProperties": False,
        },
    },
    {
        "name": "bim_validate_structure",
        "description": "Check local BIM JSON structure, named objects, and relationship column references; not engine validation.",
        "inputSchema": {
            "type": "object",
            "properties": {"bim_path": _BIM_PATH},
            "required": ["bim_path"],
            "additionalProperties": False,
        },
    },
    {
        "name": "bim_edit_measure",
        "description": "Preview replacing a local BIM measure's entire DAX expression. After user approval, apply with the preview's SHA-256.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "bim_path": _BIM_PATH, "table_name": _BIM_TABLE, "measure_name": _BIM_MEASURE,
                "expression": {"type": "string", "description": "Complete proposed DAX expression."},
                **_BIM_WRITE_FIELDS,
            },
            "required": ["bim_path", "table_name", "measure_name", "expression"],
            "additionalProperties": False,
        },
    },
    {
        "name": "bim_edit_partition",
        "description": "Preview or apply an existing M or calculated DAX partition expression. M changes are not syntax or engine validated.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "bim_path": _BIM_PATH, "table_name": _BIM_TABLE, "partition_name": _BIM_PARTITION,
                "expression": _BIM_EXPRESSION, **_BIM_WRITE_FIELDS,
            },
            "required": ["bim_path", "table_name", "partition_name", "expression"],
            "additionalProperties": False,
        },
    },
    {
        "name": "bim_edit_expression",
        "description": "Preview or apply an existing shared M expression in model.expressions. Does not parse or execute M.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "bim_path": _BIM_PATH, "expression_name": {"type": "string", "description": "Exact shared M expression name."},
                "expression": _BIM_EXPRESSION, **_BIM_WRITE_FIELDS,
            },
            "required": ["bim_path", "expression_name", "expression"],
            "additionalProperties": False,
        },
    },
    {
        "name": "bim_create_table",
        "description": "Preview or create a basic BIM table with explicit columns and one M or calculated DAX partition. The engine is not available for validation.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "bim_path": _BIM_PATH, "table_name": _BIM_TABLE, "partition_name": _BIM_PARTITION,
                "partition_type": {"type": "string", "enum": ["m", "calculated"]},
                "columns": {
                    "type": "array",
                    "items": {"type": "object", "properties": {
                        "name": {"type": "string"}, "data_type": {"type": "string"},
                        "source_column": {"type": "string"},
                    }, "required": ["name", "data_type"], "additionalProperties": False},
                },
                "expression": _BIM_EXPRESSION, **_BIM_WRITE_FIELDS,
            },
            "required": ["bim_path", "table_name", "partition_name", "partition_type", "columns", "expression"],
            "additionalProperties": False,
        },
    },
]


def _remote_only() -> bool:
    return os.environ.get("PBI_REMOTE_ONLY") == "1"


def _select_model() -> bool:
    return _remote_only() and os.environ.get("PBI_SELECT_MODEL") == "1"


def _available_tools() -> list[dict]:
    if not _remote_only():
        return TOOLS
    if _select_model():
        tools = []
        for tool in TOOLS:
            name = tool["name"]
            if name not in _REMOTE_TOOLS:
                continue
            if name == "discover":
                tool = {**tool, "description": "Verify the configured DEV workspace and list its visible semantic models."}
            elif name in ("run_dax", "get_model_info"):
                schema = tool["inputSchema"]
                properties = {key: value for key, value in schema["properties"].items() if key != "port"}
                properties["model"] = {
                    "type": "string",
                    "description": "Exact semantic model name or ID from discover in this workspace.",
                }
                tool = {**tool, "inputSchema": {
                    **schema, "properties": properties, "required": [*schema.get("required", []), "model"],
                }}
            tools.append(tool)
        return tools
    names = _REMOTE_TOOLS | _REMOTE_BIM_TOOLS if os.environ.get("PBI_BIM_PATH") else _REMOTE_TOOLS
    return [tool for tool in TOOLS if tool["name"] in names]

# ──────────────────────────────────────────────────────────────
#  Helpers
# ──────────────────────────────────────────────────────────────

def _get_connection(port: int = None, mode: str = "auto", *, model: str | None = None):
    """Get connection with local-first, remote-fallback strategy.

    Returns (conn, port, db, title, is_remote).

    Modes:
      - "auto": local first, remote fallback if local unavailable.
                 Also auto-detects live connection PBIX files and falls back
                 to remote using the connection info from the PBIX.
      - "local": force local (fail if no PBIX open)
      - "remote": force remote (fail if no remote config)
      - "write": local only, fail if remote (for write operations)
    """
    remote_server = os.environ.get("PBI_XMLA_SERVER", "")
    remote_db = os.environ.get("PBI_XMLA_DATABASE", "")
    bim_path = os.environ.get("PBI_BIM_PATH", "")

    if _remote_only():
        if mode not in ("auto", "remote") or port is not None:
            raise RuntimeError("This MCP profile only supports its configured remote model; local ports are disabled.")
        if _select_model():
            if not isinstance(model, str) or not model.strip():
                raise RuntimeError("Specify a semantic model from discover; this DEV profile has no default model.")
            remote_db, bim_path = model, ""
        elif model is not None:
            raise RuntimeError("This MCP profile is fixed to its configured model and cannot select another.")
        if not remote_server.strip() or not remote_db.strip():
            raise RuntimeError("Remote-only profiles require PBI_XMLA_SERVER and PBI_XMLA_DATABASE.")
        if bim_path:
            conn = RemotePowerBIWithSchema(remote_server, remote_db, bim_path, exact_target=True)
            conn.load_schema()
        else:
            conn = RemotePowerBI(remote_server, remote_db, exact_target=True)
        info = conn.get_info()
        return conn, None, info["database"], remote_server, True

    def _check_live_connection(conn, inst, close_conn=True):
        """Check if a local connection is actually a live connection.
        Returns (is_live, remote_server, remote_database).
        """
        db = get_database_name(conn)
        if db == "" and inst.get("remote_server", ""):
            if close_conn:
                try:
                    conn.Close()
                except Exception:
                    pass
            return True, inst["remote_server"], inst["remote_database"]
        return False, "", ""

    # ── Force remote ──
    if mode == "remote":
        if not remote_server:
            raise RuntimeError("No remote connection configured. Set PBI_XMLA_SERVER env var.")
        return _connect_remote(remote_server, remote_db, bim_path)

    # ── Force local ──
    if mode == "local" or mode == "write":
        if port:
            conn = connect_to_instance(port)
            db = get_database_name(conn)
            if db == "":
                try:
                    conn.Close()
                except Exception:
                    pass
                raise RuntimeError(
                    "This PBIX is a live connection (no local database). "
                    "Write operations are not supported for live connections. "
                    "Use auto mode or remote mode to query the remote dataset."
                )
            return conn, port, db, "", False
        instances = discover_pbi_instances()
        if not instances:
            if mode == "write":
                raise RuntimeError(
                    "Write operations require a local PBIX file. "
                    "Please open the PBIX in Power BI Desktop."
                )
            raise RuntimeError("No Power BI Desktop instances found. Open a PBIX file first.")
        for inst in instances:
            try:
                conn = connect_to_instance(inst["port"])
                db = get_database_name(conn)
                if db == "":
                    try:
                        conn.Close()
                    except Exception:
                        pass
                    raise RuntimeError(
                        f"This PBIX '{inst.get('title', '')}' is a live connection "
                        f"(no local database). Write operations are not supported for "
                        f"live connections. Use auto mode or remote mode to query "
                        f"the remote dataset."
                    )
                return conn, inst["port"], db, inst.get("title", ""), False
            except Exception as e:
                pass
        raise RuntimeError("Could not connect to any local Power BI instance.")

    # ── Auto: local first ──
    if port:
        try:
            conn = connect_to_instance(port)
            db = get_database_name(conn)
            if db == "":
                # Check if we can detect live connection info
                instances = discover_pbi_instances()
                for inst in instances:
                    if inst.get("port") == port and inst.get("remote_server", ""):
                        log.info(
                            f"Live connection detected at port {port} "
                            f"-> auto-fallback to remote: "
                            f"{inst['remote_server']}/{inst['remote_database']}"
                        )
                        try:
                            conn.Close()
                        except Exception:
                            pass
                        return _connect_remote(
                            inst["remote_server"],
                            inst["remote_database"],
                            bim_path,
                        )
                # No live connection info found in PBIX — fall back to configured remote
                if remote_server:
                    try:
                        conn.Close()
                    except Exception:
                        pass
                    log.info(
                        f"Live connection at port {port} — "
                        f"no auto-detected remote, falling back to configured: "
                        f"{remote_server}/{remote_db}"
                    )
                    return _connect_remote(remote_server, remote_db, bim_path)
                try:
                    conn.Close()
                except Exception:
                    pass
                raise RuntimeError(
                    "This PBIX is a live connection (no local database). "
                    "Could not auto-detect remote server. "
                    "Set PBI_XMLA_SERVER and PBI_XMLA_DATABASE env vars."
                )
            return conn, port, db, "", False
        except RuntimeError:
            raise
        except Exception:
            pass

    instances = discover_pbi_instances()
    if instances:
        errors = []
        for inst in instances:
            try:
                conn = connect_to_instance(inst["port"])
                db = get_database_name(conn)
                if db == "" and inst.get("remote_server", ""):
                    # Live connection detected — auto-fallback to remote
                    log.info(
                        f"Live connection detected: '{inst.get('title', '')}' "
                        f"-> auto-fallback to remote: "
                        f"{inst['remote_server']}/{inst['remote_database']}"
                    )
                    try:
                        conn.Close()
                    except Exception:
                        pass
                    return _connect_remote(
                        inst["remote_server"],
                        inst["remote_database"],
                        bim_path,
                    )
                if db == "":
                    errors.append(
                        f"Port {inst['port']}: "
                        f"Live connection (no local database). "
                        f"Could not auto-detect remote server."
                    )
                    try:
                        conn.Close()
                    except Exception:
                        pass
                    continue
                return conn, inst["port"], db, inst.get("title", ""), False
            except Exception as e:
                errors.append(f"Port {inst['port']}: {e}")

        # If all attempts failed, check if we have useful errors about live connections
        if errors:
            # Filter to live connection errors
            live_errors = [e for e in errors if "live connection" in e.lower() or "no local database" in e.lower()]
            if live_errors:
                # Fall back to configured remote server if available
                if remote_server:
                    log.info(
                        f"All local PBIX instances are live connections. "
                        f"Falling back to configured remote: {remote_server}/{remote_db}"
                    )
                    return _connect_remote(remote_server, remote_db, bim_path)
                raise RuntimeError(
                    "All local PBIX instances are live connections (no local database).\n"
                    + "\n".join(live_errors)
                    + "\n\nSet PBI_XMLA_SERVER and PBI_XMLA_DATABASE env vars "
                    "or use remote mode."
                )

    # ── Auto: remote fallback ──
    if remote_server:
        log.info(f"No local PBIX found, falling back to remote: {remote_server}")
        return _connect_remote(remote_server, remote_db, bim_path)

    # If we had live connection errors, surface them
    if instances and errors:
        raise RuntimeError(
            "Could not connect to any local Power BI instance.\n"
            + "\n".join(f"  {e}" for e in errors[:5])
        )

    raise RuntimeError(
        "No Power BI Desktop instances found and no remote connection configured.\n"
        "Open a PBIX file or set PBI_XMLA_SERVER env var."
    )

def _connect_remote(remote_server: str, remote_db: str, bim_path: str = ""):
    """Connect to remote Power BI, with BIM schema if available.

    Auto-discovers BIM file by matching database name keywords against
    .bim files in the search path. Falls back to plain RemotePowerBI
    (which supports run_dax but not metadata tools) if no BIM found.
    """
    # Try XMLA first, fall back to REST API + BIM
    try:
        log.info(f"Connecting to remote XMLA: {remote_server}, database: {remote_db}")
        conn = connect_to_remote(remote_server, remote_db)
        db = remote_db or get_database_name(conn)
        return conn, 0, db, f"Remote XMLA: {remote_server}", False
    except Exception as e:
        log.warning(f"XMLA failed: {e}, using REST API")

        # Auto-search BIM file if not provided
        if not bim_path:
            bim_path = os.environ.get("PBI_BIM_PATH", "")
        if not bim_path:
            discovered = _find_bim_file(remote_db)
            if discovered:
                log.info(f"Auto-discovered BIM: {discovered}")
                bim_path = discovered

        if bim_path and os.path.exists(bim_path):
            log.info(f"Using BIM schema: {bim_path}")
            conn = RemotePowerBIWithSchema(remote_server, remote_db, bim_path)
            conn.load_schema()
            return conn, 0, remote_db, f"Remote+BIM: {remote_server}", True

        log.warning(f"No BIM file found for '{remote_db}'. Metadata tools will be unavailable.")
        log.info(f"Connecting via REST API: {remote_server}")
        conn = RemotePowerBI(remote_server, remote_db)
        return conn, 0, remote_db, f"Remote (no BIM): {remote_server}", True

@dataclass(frozen=True)
class ToolFailure:
    text: str


def _handle_bim_tool(tool_name: str, arguments: dict) -> str | ToolFailure:
    try:
        schema = next(tool["inputSchema"] for tool in BIM_TOOLS if tool["name"] == tool_name)
        unexpected = arguments.keys() - schema["properties"].keys()
        if unexpected:
            raise ValueError(f"Unexpected arguments: {', '.join(sorted(unexpected))}.")
        for key, value in arguments.items():
            if key not in schema["properties"]:
                raise ValueError(f"Unexpected argument: {key}.")
            expected = schema["properties"][key]["type"]
            if expected == "boolean" and not isinstance(value, bool):
                raise ValueError(f"{key} must be a boolean.")
            if expected == "string" and (not isinstance(value, str) or not value.strip()):
                raise ValueError(f"{key} must be a non-empty string.")
            if expected == "array" and not isinstance(value, list):
                raise ValueError(f"{key} must be an array.")
        for key in schema["required"]:
            if key not in arguments:
                raise ValueError(f"{key} is required.")

        path = Path(arguments["bim_path"])
        if not path.is_absolute() or path.suffix.lower() != ".bim":
            raise ValueError("Provide an absolute path to a .bim file.")
        path = path.resolve(strict=True)
        if path.suffix.lower() != ".bim" or not path.is_file():
            raise ValueError("The resolved path must be a .bim file.")

        bim = BimModel(str(path))
        bim.validate_structure()
        result: dict[str, object] = {"bim_path": str(path), "sha256": bim.sha256}
        if tool_name == "bim_validate_structure":
            return json.dumps({**result, "valid": True}, ensure_ascii=False)

        table_name = arguments.get("table_name")
        measure_name = arguments.get("measure_name")
        partition_name = arguments.get("partition_name")
        expression_name = arguments.get("expression_name")
        if tool_name == "bim_read_model" and expression_name is not None:
            if table_name is not None or measure_name is not None or partition_name is not None:
                raise ValueError("expression_name cannot be combined with table, measure, or partition selection.")
            shared = next((item for item in bim.get_expressions() if item.get("name") == expression_name), None)
            if shared is None:
                raise ValueError(f"Shared expression not found: {expression_name!r}.")
            return json.dumps({**result, "expression": shared}, ensure_ascii=False)
        if tool_name in ("bim_edit_partition", "bim_edit_expression", "bim_create_table"):
            proposed = arguments.get("expression")
            if not isinstance(proposed, str) or not proposed.strip():
                raise ValueError("expression must be a non-empty string.")
            proposed = proposed.replace("\r\n", "\n").replace("\r", "\n")
            partition_type = arguments.get("partition_type")
            if tool_name == "bim_edit_partition":
                partition = bim.get_partition(table_name, partition_name)
                if partition is None:
                    raise ValueError(f"Partition not found: {partition_name!r} in {table_name!r}.")
                source = partition.get("source", {})
                partition_type = source.get("type") if isinstance(source, dict) else None
                if partition_type not in ("m", "calculated"):
                    raise ValueError("Only M and calculated DAX partitions can be edited; other partition types are unsupported.")
                original = source.get("expression")
                before = expression_text(original)
                if partition_type == "calculated":
                    valid, message = DaxModifier(proposed).check_structure()
                    if not valid:
                        raise ValueError(f"DAX structure check failed: {message}")
                target = {"table_name": table_name, "partition_name": partition_name, "type": partition_type}
            elif tool_name == "bim_edit_expression":
                shared = next((item for item in bim.get_expressions() if item.get("name") == expression_name), None)
                if shared is None:
                    raise ValueError(f"Shared expression not found: {expression_name!r}.")
                if shared.get("kind") != "m":
                    raise ValueError("Only shared M expressions can be edited.")
                original = shared.get("expression")
                before = expression_text(original)
                target = {"expression_name": expression_name, "kind": "m"}
            else:
                if partition_type not in ("m", "calculated"):
                    raise ValueError("New tables support only M or calculated DAX partitions.")
                if partition_type == "calculated":
                    valid, message = DaxModifier(proposed).check_structure()
                    if not valid:
                        raise ValueError(f"DAX structure check failed: {message}")
                candidate = bim.build_table(
                    table_name, arguments.get("columns"), partition_name, partition_type, proposed,
                )
                before = ""
                target = {"table_name": table_name, "partition_name": partition_name, "type": partition_type,
                          "columns": candidate["columns"]}

            if tool_name != "bim_create_table" and proposed == before:
                raise ValueError("The proposed expression is unchanged.")
            result.update({
                **target, "before": before, "after": proposed, "applied": False,
            })
            if arguments.get("apply", False):
                if arguments.get("expected_sha256") != bim.sha256:
                    raise ValueError("The preview SHA-256 is missing or stale. Preview the change again before applying.")
                if tool_name == "bim_edit_partition":
                    bim.set_partition_expression(table_name, partition_name, proposed)
                elif tool_name == "bim_edit_expression":
                    bim.set_shared_expression(expression_name, proposed)
                else:
                    bim.model["tables"].append(candidate)
                bim.validate_structure()
                backup_path = bim.save()
                result.update({"applied": True, "sha256": bim.sha256, "backup_path": str(backup_path)})
            return json.dumps(result, ensure_ascii=False)

        if table_name is None:
            if measure_name is not None or partition_name is not None:
                raise ValueError("table_name is required when selecting a measure or partition.")
            tables = bim.get_tables()
            return json.dumps({
                **result, "summary": {
                    **bim.get_summary(), "columns": sum(len(table.get("columns", [])) for table in tables),
                }, "tables": [table["name"] for table in tables],
            }, ensure_ascii=False)
        table = next((table for table in bim.get_tables() if table["name"] == table_name), None)
        if table is None:
            raise ValueError(f"Table not found: {table_name!r}. Use the exact name from bim_read_model.")
        if measure_name is not None and partition_name is not None:
            raise ValueError("Select either a measure or a partition, not both.")
        measures = table.get("measures", [])
        if measure_name is None:
            partitions = []
            for partition in table.get("partitions", []):
                source = partition.get("source", {})
                entry = {"name": partition["name"], "type": source.get("type")}
                if isinstance(source, dict) and "expression" in source:
                    entry["expression"] = expression_text(source["expression"])
                partitions.append(entry)
            if partition_name is not None:
                selected = next((part for part in partitions if part["name"] == partition_name), None)
                if selected is None:
                    raise ValueError(f"Partition not found: {partition_name!r} in {table_name!r}.")
                return json.dumps({**result, "table_name": table_name, "partition": selected}, ensure_ascii=False)
            return json.dumps({
                **result, "table_name": table_name, "columns": bim.get_columns(table_name),
                "measures": [measure["name"] for measure in measures], "partitions": partitions,
            }, ensure_ascii=False)
        measure = next((measure for measure in measures if measure["name"] == measure_name), None)
        if measure is None:
            raise ValueError(f"Measure not found: {measure_name!r} in {table_name!r}.")
        original = measure["expression"]
        before = expression_text(original)
        if tool_name == "bim_read_model":
            return json.dumps({
                **result, "table_name": table_name, "measure": {**measure, "expression": before},
            }, ensure_ascii=False)

        proposed = arguments["expression"].replace("\r\n", "\n").replace("\r", "\n")
        if proposed == before:
            raise ValueError("The proposed expression is unchanged.")
        valid, message = DaxModifier(proposed).check_structure()
        if not valid:
            raise ValueError(f"DAX structure check failed: {message}")
        result.update({
            "table_name": table_name, "measure_name": measure_name,
            "before": before, "after": proposed, "applied": False,
        })
        if arguments.get("apply", False):
            if arguments.get("expected_sha256") != bim.sha256:
                raise ValueError("The preview SHA-256 is missing or stale. Preview the change again before applying.")
            measure["expression"] = proposed.split("\n") if isinstance(original, list) else proposed
            backup_path = bim.save()
            result.update({"applied": True, "sha256": bim.sha256, "backup_path": str(backup_path)})
        return json.dumps(result, ensure_ascii=False)
    except (ValueError, OSError, RuntimeError) as error:
        return ToolFailure(str(error))


def _no_bim_error(tool_name: str, database: str) -> ToolFailure:
    """Return a friendly error when BIM schema is unavailable for a remote tool."""
    return ToolFailure(
        f"⚠️  BIM file not available\n\n"
        f"The '{tool_name}' tool requires schema metadata which is loaded from a BIM file.\n"
        f"Auto-search found no matching .bim file for database '{database}'.\n\n"
        f"To fix this:\n"
        f"  1. Export the BIM file from Power BI Desktop (Model view → File → Export → BIM)\n"
        f"  2. Place it in D:\\PBI-Models\\ or a brand subdirectory\n"
        f"  3. Or set PBI_BIM_PATH to the full path of the BIM file\n\n"
        f"Tools that DON'T require BIM: run_dax, discover\n"
        f"Use run_dax to execute DAX queries directly against the remote dataset."
    )

def _format_results(rows: list[dict], title: str, max_rows: int = 200) -> str:
    if not rows:
        return f"{title}\nNo results."
    lines = [title, f"Count: {len(rows)}", "=" * 60]
    for i, row in enumerate(rows):
        if i >= max_rows:
            lines.append(f"\n... ({len(rows) - max_rows} more rows)")
            break
        lines.append(f"\n--- [{i+1}] ---")
        for key, val in row.items():
            if val and len(str(val)) > 500:
                val = str(val)[:500] + "..."
            lines.append(f"  {key}: {val}")
    return "\n".join(lines)

def _clean_column_name(name: str) -> str:
    """Strip table prefix from column names like '[Table].[Column]' -> 'Column'."""
    if '].[' in name and name.endswith(']'):
        return name.split('].[', 1)[-1].rstrip(']')
    return name


def _remote_relationship_details(relationship: dict) -> tuple[str, str, str, str, bool, str]:
    """Normalize BIM relationship fields and apply Tabular defaults."""
    from_table = relationship.get("fromTable", relationship.get("FromTable", "?"))
    from_column = relationship.get("fromColumn", relationship.get("FromColumn", "?"))
    to_table = relationship.get("toTable", relationship.get("ToTable", "?"))
    to_column = relationship.get("toColumn", relationship.get("ToColumn", "?"))
    active = relationship.get("isActive", relationship.get("IsActive", True))
    is_active = str(active).lower() not in ("false", "0", "no")

    cross_filter = relationship.get(
        "crossFilteringBehavior",
        relationship.get("CrossFilteringBehavior"),
    )
    cross_filter = str(cross_filter or "").lower()
    if cross_filter in ("both", "bothdirections", "2"):
        cross_filter = "Both"
    elif cross_filter in ("single", "onedirection", "1", ""):
        cross_filter = "Single"
    else:
        cross_filter = str(relationship.get(
            "crossFilteringBehavior",
            relationship.get("CrossFilteringBehavior", "?"),
        ))

    return from_table, from_column, to_table, to_column, is_active, cross_filter


# ──────────────────────────────────────────────────────────────
#  Tool Handlers
# ──────────────────────────────────────────────────────────────

def handle_tool_call(tool_name: str, arguments: dict) -> str | ToolFailure:
    try:
        if _remote_only() and not any(tool["name"] == tool_name for tool in _available_tools()):
            return ToolFailure("Tool unavailable in this read-only remote profile; schema tools require an explicitly configured BIM.")
        if tool_name == "discover":
            lines = []
            remote_server = os.environ.get("PBI_XMLA_SERVER", "")
            remote_db = os.environ.get("PBI_XMLA_DATABASE", "")
            bim_path = os.environ.get("PBI_BIM_PATH", "")

            if _select_model():
                client = RemotePowerBI(remote_server, exact_target=True)
                workspace_id, models = client.list_models_in_exact_workspace()
                lines = [
                    "Mode: Remote only (read-only, model selected per call)",
                    f"Server: {remote_server}",
                    f"Workspace ID: {workspace_id}",
                    "Semantic models (no default):",
                ]
                lines.extend(f"  - {model['name']} (ID: {model['id']})" for model in models)
                if not models:
                    lines.append("  No visible semantic models.")
                return "\n".join(lines)

            if _remote_only():
                conn, _, _, _, _ = _get_connection(arguments.get("port"))
                info = conn.get_info()
                return (
                    "Mode: Remote only (read-only, exact target)\n"
                    f"Server: {info['server']}\nModel: {info['database']}\n"
                    f"Workspace ID: {info['workspace_id']}\nDataset ID: {info['dataset_id']}\n"
                    f"BIM: {bim_path or 'not configured'}"
                )

            # Local
            instances = discover_pbi_instances()
            if instances:
                lines.append(f"=== Local PBIX ({len(instances)} instance(s)) ===")
                for inst in instances:
                    title = inst.get("title", "Unknown")
                    pbix_path = inst.get("pbix_path", "")
                    inst_remote = inst.get("remote_server", "")
                    lines.append(f"  Port: {inst['port']}, Title: {title}, PID: {inst['pid']}")
                    if pbix_path:
                        lines.append(f"    PBIX: {pbix_path}")
                    if inst_remote:
                        lines.append(f"    Live Connection -> {inst.get('remote_database', '')} ({inst_remote})")
                for inst in instances:
                    try:
                        conn = connect_to_instance(inst["port"])
                        db = get_database_name(conn)
                        conn.Close()
                        if db:
                            lines.append(f"\n  Port {inst['port']} -> Database: {db}")
                        else:
                            lines.append(f"\n  Port {inst['port']} -> No local database (live connection)")
                    except Exception as e:
                        lines.append(f"\n  Port {inst['port']} -> Error: {e}")
            else:
                lines.append("=== Local PBIX ===\n  No Power BI Desktop instances found.")

            # Remote
            lines.append(f"\n=== Remote Connection ===")
            if remote_server:
                lines.append(f"  Server:   {remote_server}")
                lines.append(f"  Database: {remote_db}")
                lines.append(f"  BIM:      {bim_path if bim_path else 'not configured'}")
                lines.append(f"  Status:   Configured (auto-fallback)")
            else:
                lines.append(f"  Not configured. Set PBI_XMLA_SERVER to enable.")

            lines.append(f"\n=== Mode ===")
            lines.append(f"  Strategy: Local-first, remote-fallback")
            lines.append(f"  Active:   {'Local' if instances else 'Remote (auto)' if remote_server else 'None'}")

            return "\n".join(lines)

        elif tool_name == "get_model_info":
            conn, port, db, title, is_remote = _get_connection(arguments.get("port"), model=arguments.get("model"))
            if is_remote and hasattr(conn, 'get_model_info'):
                info = conn.get_model_info()
                return (
                    f"Model: {info['database']}\n"
                    f"Server: {info['server']}\n"
                    f"Mode: Remote REST API + BIM Schema\n"
                    f"BIM: {info['bim_path']}\n"
                    f"Tables: {info['visible_tables']} ({info['tables']} total)\n"
                    f"Measures: {info['measures']} | Columns: {info['columns']}\n"
                    f"Workspace ID: {info['workspace_id']}\n"
                    f"Dataset ID: {info['dataset_id']}"
                )
            if is_remote:
                info = conn.get_info()
                return (
                    f"Model: {db}\n"
                    f"Server: {info['server']}\n"
                    f"Mode: Remote REST API (no BIM)\n"
                    f"Workspace ID: {info['workspace_id']}\n"
                    f"Dataset ID: {info['dataset_id']}\n"
                    f"Note: Set PBI_BIM_PATH for full metadata"
                )
            try:
                tables = get_all_tables(conn)
                measures = get_all_measures(conn)
                columns = get_all_columns(conn)
            finally:
                conn.Close()

            visible_tables = [t for t in tables if t.get("IsHidden") != "True"]
            lines = [
                f"Model: {db}",
                f"Port: {port}",
                f"Tables: {len(visible_tables)} ({len(tables)} total) | Measures: {len(measures)} | Columns: {len(columns)}",
                "=" * 60,
                "Tables:",
            ]
            for t in tables:
                hidden = " [HIDDEN]" if t.get("IsHidden") == "True" else ""
                lines.append(f"  - {t['Name']}{hidden}")
            return "\n".join(lines)

        elif tool_name == "get_tables":
            conn, port, db, title, is_remote = _get_connection(arguments.get("port"))
            if is_remote and hasattr(conn, 'get_tables'):
                tables = conn.get_tables()
            elif is_remote:
                return _no_bim_error("get_tables", db)
            else:
                try:
                    tables = get_all_tables(conn)
                finally:
                    conn.Close()

            lines = [f"Model: {db}", f"Tables: {len(tables)}", "=" * 60]
            for t in tables:
                hidden = " [HIDDEN]" if t.get("IsHidden") == "True" else ""
                desc = f" — {t['Description']}" if t.get("Description") else ""
                lines.append(f"  - {t['Name']}{hidden}{desc}")
            return "\n".join(lines)

        elif tool_name == "get_measures":
            conn, port, db, title, is_remote = _get_connection(arguments.get("port"))
            table_filter = (arguments.get("table_filter") or "").lower()
            name_filter = (arguments.get("name_filter") or "").lower()

            if is_remote and hasattr(conn, 'get_measures'):
                all_measures = conn.get_measures(table_filter=table_filter or None, name_filter=name_filter or None)
            elif is_remote:
                return _no_bim_error("get_measures", db)
            else:
                try:
                    all_measures = get_all_measures(conn)
                    tables = get_all_tables(conn)
                    tid_to_name = {t["ID"]: t["Name"] for t in tables}
                finally:
                    conn.Close()

                filtered = []
                for m in all_measures:
                    table_name = tid_to_name.get(m.get("TableID"), "?")
                    if table_filter and table_filter not in table_name.lower():
                        continue
                    if name_filter and name_filter not in (m.get("Name", "") or "").lower():
                        continue
                    m["_TableName"] = table_name
                    filtered.append(m)
                all_measures = filtered

            if not all_measures:
                return f"No measures found (table_filter={table_filter}, name_filter={name_filter})."

            source = "BIM Schema" if (is_remote and hasattr(conn, 'get_measures')) else "Model"
            lines = [f"Model: {db} ({source})", f"Measures: {len(all_measures)}", "=" * 60]
            for m in all_measures:
                folder = f" [{m.get('DisplayFolder', '')}]" if m.get('DisplayFolder') else ""
                table = m.get('TableName') or m.get('_TableName', '?')
                lines.append(f"\n[{table}]{folder} {m['Name']}")
                if m.get('Expression'):
                    lines.append(f"  DAX: {m['Expression'].strip()[:500]}")
            return "\n".join(lines)

        elif tool_name == "get_columns":
            table = arguments.get("table", "")
            conn, port, db, title, is_remote = _get_connection(arguments.get("port"))

            if is_remote and hasattr(conn, 'get_columns'):
                cols = conn.get_columns(table)
                if not cols:
                    return ToolFailure(f"Table '{table}' not found in BIM schema.")
                lines = [f"Table: {table} (BIM Schema)", f"Columns: {len(cols)}", "=" * 60]
                for c in cols:
                    dtype = c.get("DataType", "?")
                    hidden = " [HIDDEN]" if c.get("IsHidden") == "True" else ""
                    lines.append(f"  - {c['Name']} ({dtype}){hidden}")
                return "\n".join(lines)

            if is_remote:
                return _no_bim_error("get_columns", db)

            try:
                all_cols = get_all_columns(conn)
                tables = get_all_tables(conn)
                tid_to_name = {t["ID"]: t["Name"] for t in tables}
            finally:
                conn.Close()

            # Find the table ID
            table_id = None
            for tid, tname in tid_to_name.items():
                if tname == table:
                    table_id = tid
                    break

            if table_id is None:
                return ToolFailure(f"Table '{table}' not found.")

            cols = [c for c in all_cols if c.get("TableID") == table_id]
            if not cols:
                return f"No columns found for '{table}'."

            lines = [f"Table: {table}", f"Columns: {len(cols)}", "=" * 60]
            for c in cols:
                dtype = c.get("DataType", "?")
                hidden = " [HIDDEN]" if c.get("IsHidden") == "True" else ""
                src = f" <- {c['SourceColumn']}" if c.get("SourceColumn") else ""
                lines.append(f"  - {c['Name']} ({dtype}){hidden}{src}")
            return "\n".join(lines)

        elif tool_name == "search_dax":
            pattern = arguments.get("pattern", "")
            case_sensitive = arguments.get("case_sensitive", False)

            conn, port, db, title, is_remote = _get_connection(arguments.get("port"))

            if is_remote and hasattr(conn, 'search_dax'):
                matches = conn.search_dax(pattern, case_sensitive)
            elif is_remote:
                return _no_bim_error("search_dax", db)
            else:
                try:
                    all_measures = get_all_measures(conn)
                    tables = get_all_tables(conn)
                    tid_to_name = {t["ID"]: t["Name"] for t in tables}
                finally:
                    conn.Close()

                matches = []
                for m in all_measures:
                    expr = m.get("Expression") or ""
                    if case_sensitive:
                        found = pattern in expr
                    else:
                        found = pattern.lower() in expr.lower()
                    if found:
                        m["_TableName"] = tid_to_name.get(m.get("TableID"), "?")
                        matches.append(m)

            if not matches:
                return f"No measures with DAX containing '{pattern}'."

            lines = [f"Model: {db}", f"Measures with '{pattern}': {len(matches)}", "=" * 60]
            for m in matches:
                table = m.get("TableName") or m.get("_TableName") or "?"
                name = m.get("Name", "?")
                expression = m.get("Expression") or ""
                lines.append(f"\n[{table}] {name}")
                for eline in expression.strip().split("\n"):
                    if pattern.lower() in eline.lower():
                        lines.append(f"  >>> {eline.strip()}")
                    else:
                        lines.append(f"      {eline.strip()}")
            return "\n".join(lines)

        elif tool_name == "run_dax":
            query = arguments.get("query", "")
            conn, port, db, title, is_remote = _get_connection(arguments.get("port"), model=arguments.get("model"))
            try:
                if is_remote:
                    rows = conn.execute_dax(query)
                else:
                    rows = execute_dax(conn, query)
            finally:
                if not is_remote:
                    conn.Close()
                else:
                    conn.close()

            if not rows:
                return "Query returned no results."

            lines = [f"Model: {db}", f"Rows: {len(rows)}", "=" * 60]
            headers = list(rows[0].keys())
            clean_headers = [_clean_column_name(h) for h in headers]
            lines.append("| " + " | ".join(clean_headers) + " |")
            lines.append("|" + "|".join("-" * (len(h) + 2) for h in clean_headers) + "|")
            for row in rows[:50]:
                vals = [str(row.get(h, "") or "") for h in headers]
                lines.append("| " + " | ".join(vals) + " |")
            if len(rows) > 50:
                lines.append(f"\n... ({len(rows) - 50} more rows)")
            return "\n".join(lines)

        elif tool_name == "replace_in_measure":
            table_name = arguments.get("table_name", "")
            measure_name = arguments.get("measure_name", "")
            old_text = arguments.get("old_text", "")
            new_text = arguments.get("new_text", "")

            conn, port, db, title, is_remote = _get_connection(arguments.get("port"), mode="write")
            conn.Close()  # Close ADOMD connection before TOM connection

            result = replace_in_measure(port, table_name, measure_name, old_text, new_text)
            if result:
                return (
                    f"**Success!** Replaced in [{table_name}] {measure_name}:\n"
                    f"  Old: {old_text}\n"
                    f"  New: {new_text}\n\n"
                    f"Remember to verify the change in Power BI Desktop."
                )
            else:
                return ToolFailure(f"**Failed** to replace in [{table_name}] {measure_name}. Measure not found or old_text not present in DAX.")

        elif tool_name == "get_power_query":
            table = arguments.get("table", "")
            conn, port, db, title, is_remote = _get_connection(arguments.get("port"))
            conn.Close()

            try:
                pq = get_power_query_m_code(port, table_name=table if table else None)
            except Exception as e:
                return ToolFailure(f"Error reading Power Query: {e}")

            if not pq:
                return f"No Power Query M code found" + (f" for table '{table}'" if table else "")

            lines = [f"Model: {db}", f"Tables with Power Query: {len(pq)}", "=" * 60]
            for tname, m_code in sorted(pq.items()):
                a = analyze_m_code(m_code)
                lines.append(f"\n[{tname}] ({a['char_count']} chars, {a['step_count']} steps, {a['source_type']})")
                lines.append(m_code[:800])
                if len(m_code) > 800:
                    lines.append(f"... ({len(m_code) - 800} more chars)")
            return "\n".join(lines)

        elif tool_name == "read_power_query_partition":
            table_name = arguments.get("table_name", "")
            partition_name = arguments.get("partition_name")
            if not table_name:
                return ToolFailure("Error: table_name is required")

            conn, port, db, _, is_remote = _get_connection(arguments.get("port"), mode="local")
            conn.Close()
            if is_remote:
                return ToolFailure("Power Query partition editing is available only for a local Power BI Desktop model.")
            try:
                partitions = power_query_tom.read_m_partitions(port, db, table_name)
            except Exception as e:
                return ToolFailure(f"Error reading local Power Query partitions: {e}")

            if partition_name:
                partitions = [p for p in partitions if p["partition_name"] == partition_name]
                if not partitions:
                    return ToolFailure(
                        f"M partition '{partition_name}' was not found in table '{table_name}'."
                    )

            return _json.dumps(
                {"table_name": table_name, "partitions": partitions},
                ensure_ascii=False,
            )

        elif tool_name == "audit_power_query":
            conn, port, db, title, is_remote = _get_connection(arguments.get("port"))
            conn.Close()

            try:
                pq = get_power_query_m_code(port)
            except Exception as e:
                return ToolFailure(f"Error reading Power Query: {e}")

            if not pq:
                return "No Power Query M code found in this model."

            # Analyze each table
            lines = [f"Model: {db}", f"Tables with Power Query: {len(pq)}", "=" * 60]

            # Source summary
            from collections import Counter
            sources = Counter()
            for m_code in pq.values():
                if "PostgreSQL.Database" in m_code: sources["PostgreSQL"] += 1
                elif "Sql.Database" in m_code: sources["SQL Server"] += 1
                elif "Excel.Workbook" in m_code: sources["Excel"] += 1
                elif "Web.Contents" in m_code: sources["Web"] += 1
            lines.append(f"\nData Sources: {dict(sources)}")

            # Optimization findings
            issues = []
            for tname, m_code in pq.items():
                a = analyze_m_code(m_code)
                if "PostgreSQL.Database" in m_code and "List.Max" in m_code and "Table.SelectRows" in m_code:
                    issues.append(f"  [{tname}] No query folding — filters on [ds] in Power Query instead of database")
                if a["step_count"] > 10:
                    issues.append(f"  [{tname}] High step count ({a['step_count']} steps) — consider simplifying")
                if a["complexity_score"] > 30:
                    issues.append(f"  [{tname}] High complexity ({a['complexity_score']}) — review for redundant steps")
                if m_code.count("Table.AddColumn") > 5:
                    issues.append(f"  [{tname}] {m_code.count('Table.AddColumn')}x AddColumn — consider moving to DAX calculated columns")

            if issues:
                lines.append(f"\nOptimization Opportunities ({len(issues)}):")
                lines.extend(issues)
            else:
                lines.append("\nNo optimization opportunities found.")

            # Table statistics
            lines.append(f"\nTable Statistics:")
            for tname, m_code in sorted(pq.items(), key=lambda x: -len(x[1])):
                a = analyze_m_code(m_code)
                lines.append(f"  {tname:30s} | {a['char_count']:5d} chars | {a['step_count']:2d} steps | {a['source_type']}")

            return "\n".join(lines)

        elif tool_name == "update_power_query":
            table_name = arguments.get("table_name", "")
            partition_name = arguments.get("partition_name", "")
            new_code = arguments.get("new_code", "")
            apply = arguments.get("apply", False)
            if not table_name or not partition_name:
                return ToolFailure("Error: table_name and partition_name are required")
            if not isinstance(new_code, str) or not new_code.strip():
                return ToolFailure("Error: new_code must be a complete, non-empty M expression")
            if not isinstance(apply, bool):
                return ToolFailure("Error: apply must be a boolean")

            try:
                conn, port, db, _, is_remote = _get_connection(
                    arguments.get("port"), mode="write"
                )
                conn.Close()
                if is_remote:
                    return ToolFailure("Power Query partition editing is available only for a local Power BI Desktop model.")

                partitions = power_query_tom.read_m_partitions(port, db, table_name)
                target = next(
                    (p for p in partitions if p["partition_name"] == partition_name),
                    None,
                )
                if target is None:
                    return ToolFailure(
                        f"M partition '{partition_name}' was not found in table '{table_name}'."
                    )
                current_code = target["expression"]
                if current_code == new_code:
                    return ToolFailure("The new M expression is identical to the current expression.")

                fingerprint = power_query_tom.edit_fingerprint(
                    table_name, partition_name, current_code, new_code
                )
                if not apply:
                    diff = "".join(unified_diff(
                        current_code.splitlines(keepends=True),
                        new_code.splitlines(keepends=True),
                        fromfile=f"{table_name}/{partition_name} (current)",
                        tofile=f"{table_name}/{partition_name} (proposed)",
                    ))
                    return _json.dumps({
                        "applied": False,
                        "table_name": table_name,
                        "partition_name": partition_name,
                        "before": current_code,
                        "after": new_code,
                        "diff": diff,
                        "sha256": fingerprint,
                        "message": "Preview only. Review the diff, then apply with this sha256. No refresh or PBIX disk save was performed.",
                    }, ensure_ascii=False)

                expected_sha256 = arguments.get("expected_sha256", "")
                if not expected_sha256:
                    return ToolFailure("Error: expected_sha256 from the preview is required when apply is true.")
                if expected_sha256 != fingerprint:
                    return ToolFailure("The preview is stale or does not match this M edit. Read and preview the current expression again.")

                saved_code = power_query_tom.update_m_partition(
                    port, db, table_name, partition_name, current_code, new_code
                )
                return _json.dumps({
                    "applied": True,
                    "verified": saved_code == new_code,
                    "table_name": table_name,
                    "partition_name": partition_name,
                    "sha256": fingerprint,
                    "message": "Updated the running Power BI Desktop model. Save the PBIX in Desktop to persist this change; no data refresh was performed.",
                }, ensure_ascii=False)
            except Exception as e:
                return ToolFailure(f"Error updating the local Power Query partition: {e}")

        elif tool_name == "get_relationships":
            conn, port, db, title, is_remote = _get_connection(arguments.get("port"))

            if is_remote and hasattr(conn, 'get_relationships'):
                rels = conn.get_relationships()
                lines = [f"Model: {db} (BIM Schema)", f"Relationships: {len(rels)}", "=" * 60]
                for r in rels:
                    from_table, from_column, to_table, to_column, is_active, cross = (
                        _remote_relationship_details(r)
                    )
                    active = "ACTIVE" if is_active else "INACTIVE"
                    lines.append(
                        f"  [{from_table}] {from_column} "
                        f"-> [{to_table}] {to_column} "
                        f" [{active}] [CrossFilter={cross}]"
                    )
                return "\n".join(lines)

            if is_remote:
                return _no_bim_error("get_relationships", db)

            try:
                rels = execute_dmv(conn, "SELECT * FROM $SYSTEM.TMSCHEMA_RELATIONSHIPS")
                tables = get_all_tables(conn)
                columns = execute_dmv(conn, "SELECT * FROM $SYSTEM.TMSCHEMA_COLUMNS")
            finally:
                conn.Close()

            tid_to_name = {t["ID"]: t["Name"] for t in tables}
            cid_to_name = {}
            for c in columns:
                cname = c.get("ExplicitName", "") or c.get("InferredName", "")
                cid_to_name[c["ID"]] = cname

            lines = [f"Model: {db}", f"Relationships: {len(rels)}", "=" * 60]
            for r in rels:
                from_tbl = tid_to_name.get(r["FromTableID"], "?")
                to_tbl = tid_to_name.get(r["ToTableID"], "?")
                from_col = cid_to_name.get(r["FromColumnID"], r["FromColumnID"])
                to_col = cid_to_name.get(r["ToColumnID"], r["ToColumnID"])
                active = "ACTIVE" if r.get("IsActive") == "True" else "INACTIVE"
                cross = {"1": "Single", "2": "Both"}.get(r.get("CrossFilteringBehavior", ""), r.get("CrossFilteringBehavior", ""))
                lines.append(f"  [{from_tbl}] {from_col} -> [{to_tbl}] {to_col}  [{active}] [{cross}]")
            return "\n".join(lines)

        elif tool_name == "validate_dax":
            expression = arguments.get("expression", "")
            conn, port, db, title, is_remote = _get_connection(arguments.get("port"))
            try:
                if is_remote:
                    tables = conn.get_tables()
                    if not tables:
                        return ToolFailure("Cannot validate DAX: the remote BIM schema contains no tables.")
                    table = tables[0]["Name"].replace("'", "''")
                    measure = f"_McpValidate_{uuid.uuid4().hex}"
                    query = (
                        f"DEFINE MEASURE '{table}'[{measure}] = {expression}\n"
                        f'EVALUATE ROW("x", [{measure}])'
                    )
                    conn.execute_dax(query)
                else:
                    cmd = conn.CreateCommand()
                    cmd.CommandText = f"DEFINE MEASURE 'KPI'[_ClaudeValidate] = {expression} EVALUATE ROW(\"x\", [_ClaudeValidate])"
                    reader = cmd.ExecuteReader()
                    reader.Close()
                return f"VALID: {expression}"
            except Exception as e:
                return ToolFailure(f"INVALID: {str(e)[:300]}")
            finally:
                conn.close() if is_remote else conn.Close()

        elif tool_name == "export_model_snapshot":
            import json, datetime
            conn, port, db, title, is_remote = _get_connection(arguments.get("port"))
            try:
                if is_remote and hasattr(conn, "get_tables"):
                    tables = conn.get_tables()
                    measures = conn.get_measures()
                    columns = [
                        (table["Name"], column)
                        for table in tables
                        for column in conn.get_columns(table["Name"])
                    ]
                    relationships = [
                        _remote_relationship_details(rel)
                        for rel in conn.get_relationships()
                    ]
                    snapshot = {
                        "exported_at": datetime.datetime.now().isoformat(),
                        "database": db,
                        "summary": {
                            "tables": len(tables),
                            "visible_tables": sum(
                                str(table.get("IsHidden", "")).lower() != "true"
                                for table in tables
                            ),
                            "measures": len(measures),
                            "columns": len(columns),
                            "relationships": len(relationships),
                        },
                        "tables": [
                            {
                                "name": table["Name"],
                                "hidden": str(table.get("IsHidden", "")).lower() == "true",
                            }
                            for table in tables
                        ],
                        "measures": [
                            {
                                "name": measure["Name"],
                                "table": measure.get("TableName", "?"),
                                "expression": measure.get("Expression", ""),
                                "errorMessage": measure.get("ErrorMessage", ""),
                            }
                            for measure in measures
                        ],
                        "relationships": [
                            {
                                "from": f"{from_table}[{from_column}]",
                                "to": f"{to_table}[{to_column}]",
                                "active": is_active,
                            }
                            for from_table, from_column, to_table, to_column,
                            is_active, _ in relationships
                        ],
                    }
                    return json.dumps(snapshot, indent=2, ensure_ascii=False)

                tables = get_all_tables(conn)
                measures = get_all_measures(conn)
                columns = execute_dmv(conn, "SELECT * FROM $SYSTEM.TMSCHEMA_COLUMNS")
                rels = execute_dmv(conn, "SELECT * FROM $SYSTEM.TMSCHEMA_RELATIONSHIPS")
            finally:
                conn.close() if is_remote else conn.Close()

            tid_to_name = {t["ID"]: t["Name"] for t in tables}
            cid_to_name = {}
            for c in columns:
                cname = c.get("ExplicitName", "") or c.get("InferredName", "")
                cid_to_name[c["ID"]] = cname

            snapshot = {
                "exported_at": datetime.datetime.now().isoformat(),
                "database": db,
                "summary": {
                    "tables": len(tables),
                    "visible_tables": len([t for t in tables if t.get("IsHidden") != "True"]),
                    "measures": len(measures),
                    "columns": len(columns),
                    "relationships": len(rels),
                },
                "tables": [{"name": t["Name"], "hidden": t.get("IsHidden") == "True"} for t in tables],
                "measures": [
                    {"name": m["Name"], "table": tid_to_name.get(m.get("TableID", ""), "?"),
                     "expression": m.get("Expression", ""), "errorMessage": m.get("ErrorMessage", "")}
                    for m in measures
                ],
                "relationships": [
                    {"from": f"{tid_to_name.get(r['FromTableID'], '?')}[{cid_to_name.get(r['FromColumnID'], '?')}]",
                     "to": f"{tid_to_name.get(r['ToTableID'], '?')}[{cid_to_name.get(r['ToColumnID'], '?')}]",
                     "active": r.get("IsActive") == "True"}
                    for r in rels
                ],
            }
            return json.dumps(snapshot, indent=2, ensure_ascii=False)

        elif tool_name == "create_measure":
            table_name = arguments.get("table_name", "")
            measure_name = arguments.get("measure_name", "")
            expression = arguments.get("expression", "")
            display_folder = arguments.get("display_folder", "ClaudeTest")
            format_string = arguments.get("format_string", "")
            description = arguments.get("description", "")

            conn, port, db, title, is_remote = _get_connection(arguments.get("port"), mode="write")
            conn.Close()

            import clr
            clr.AddReference(str(Path(r"C:\Program Files\Microsoft Power BI Desktop\bin\Microsoft.AnalysisServices.Server.Tabular.dll")))
            clr.AddReference(str(Path(r"C:\Program Files\Microsoft Power BI Desktop\bin\Microsoft.PowerBI.Tabular.dll")))
            from Microsoft.AnalysisServices.Tabular import Server, Measure

            server = Server()
            try:
                server.Connect(f"Data Source=localhost:{port};Catalog=")
                model = server.Databases[0].Model

                for t in model.Tables:
                    if t.Name == table_name:
                        existing = [m for m in t.Measures if m.Name == measure_name]
                        if existing:
                            return ToolFailure(f"Measure [{table_name}] {measure_name} already exists.")

                        m = Measure()
                        m.Name = measure_name
                        m.Expression = expression
                        m.DisplayFolder = display_folder
                        if format_string:
                            m.FormatString = format_string
                        if description:
                            m.Description = description
                        t.Measures.Add(m)
                        model.SaveChanges()
                        return f"Created: [{table_name}] {measure_name}\n  DAX: {expression}\n  Folder: {display_folder}"
                return ToolFailure(f"Table '{table_name}' not found.")
            finally:
                server.Disconnect()

        elif tool_name == "delete_measure":
            table_name = arguments.get("table_name", "")
            measure_name = arguments.get("measure_name", "")

            conn, port, db, title, is_remote = _get_connection(arguments.get("port"), mode="write")
            conn.Close()

            import clr
            clr.AddReference(str(Path(r"C:\Program Files\Microsoft Power BI Desktop\bin\Microsoft.AnalysisServices.Server.Tabular.dll")))
            clr.AddReference(str(Path(r"C:\Program Files\Microsoft Power BI Desktop\bin\Microsoft.PowerBI.Tabular.dll")))
            from Microsoft.AnalysisServices.Tabular import Server

            server = Server()
            try:
                server.Connect(f"Data Source=localhost:{port};Catalog=")
                model = server.Databases[0].Model

                for t in model.Tables:
                    if t.Name == table_name:
                        target = [m for m in t.Measures if m.Name == measure_name]
                        if not target:
                            return ToolFailure(f"Measure [{table_name}] {measure_name} not found.")
                        t.Measures.Remove(target[0])
                        model.SaveChanges()
                        return f"Deleted: [{table_name}] {measure_name}"
                return ToolFailure(f"Table '{table_name}' not found.")
            finally:
                server.Disconnect()

        elif tool_name == "get_roles":
            conn, port, db, title, is_remote = _get_connection(arguments.get("port"))
            conn.Close()

            import clr
            clr.AddReference(str(Path(r"C:\Program Files\Microsoft Power BI Desktop\bin\Microsoft.AnalysisServices.Server.Tabular.dll")))
            clr.AddReference(str(Path(r"C:\Program Files\Microsoft Power BI Desktop\bin\Microsoft.PowerBI.Tabular.dll")))
            from Microsoft.AnalysisServices.Tabular import Server

            server = Server()
            try:
                server.Connect(f"Data Source=localhost:{port};Catalog=")
                model = server.Databases[0].Model

                lines = [f"Model: {db}", f"Roles: {len(model.Roles)}", "=" * 60]
                for role in model.Roles:
                    members = [str(m.Name) for m in role.Members]
                    lines.append(f"\n[{role.Name}]")
                    if members:
                        lines.append(f"  Members: {', '.join(members)}")
                    for tp in role.TablePermissions:
                        filter_expr = ""
                        try:
                            filter_expr = tp.FilterExpression or ""
                        except:
                            pass
                        lines.append(f"  Table: {tp.Table.Name}" + (f" (Filter: {filter_expr})" if filter_expr else ""))
                return "\n".join(lines)
            finally:
                server.Disconnect()

        elif tool_name == "create_relationship":
            from_table = arguments.get("from_table", "")
            from_column = arguments.get("from_column", "")
            to_table = arguments.get("to_table", "")
            to_column = arguments.get("to_column", "")

            conn, port, db, title, is_remote = _get_connection(arguments.get("port"), mode="write")
            conn.Close()

            import clr
            clr.AddReference(str(Path(r"C:\Program Files\Microsoft Power BI Desktop\bin\Microsoft.AnalysisServices.Server.Tabular.dll")))
            clr.AddReference(str(Path(r"C:\Program Files\Microsoft Power BI Desktop\bin\Microsoft.PowerBI.Tabular.dll")))
            from Microsoft.AnalysisServices.Tabular import Server, SingleColumnRelationship

            server = Server()
            try:
                server.Connect(f"Data Source=localhost:{port};Catalog=")
                model = server.Databases[0].Model

                ft = next((t for t in model.Tables if t.Name == from_table), None)
                tt = next((t for t in model.Tables if t.Name == to_table), None)
                if not ft: return ToolFailure(f"Table '{from_table}' not found.")
                if not tt: return ToolFailure(f"Table '{to_table}' not found.")

                fc = next((c for c in ft.Columns if c.Name == from_column), None)
                tc = next((c for c in tt.Columns if c.Name == to_column), None)
                if not fc: return ToolFailure(f"Column '{from_column}' not found in '{from_table}'.")
                if not tc: return ToolFailure(f"Column '{to_column}' not found in '{to_table}'.")

                rel = SingleColumnRelationship()
                rel.Name = f"Rel_{from_table}_{from_column}_to_{to_table}_{to_column}"
                rel.FromColumn = fc
                rel.ToColumn = tc

                model.Relationships.Add(rel)
                model.SaveChanges()
                return f"Created relationship: [{from_table}] {from_column} -> [{to_table}] {to_column}"
            except Exception as e:
                return ToolFailure(f"Failed: {str(e)[:300]}")
            finally:
                server.Disconnect()

        elif tool_name == "create_table":
            table_name = arguments.get("table_name", "")
            expression = arguments.get("expression", "")
            description = arguments.get("description", "")

            conn, port, db, title, is_remote = _get_connection(arguments.get("port"), mode="write")
            conn.Close()

            import clr
            clr.AddReference(str(Path(r"C:\Program Files\Microsoft Power BI Desktop\bin\Microsoft.AnalysisServices.Server.Tabular.dll")))
            clr.AddReference(str(Path(r"C:\Program Files\Microsoft Power BI Desktop\bin\Microsoft.PowerBI.Tabular.dll")))
            from Microsoft.AnalysisServices.Tabular import Server, Table, Partition, MPartitionSource

            server = Server()
            try:
                server.Connect(f"Data Source=localhost:{port};Catalog=")
                model = server.Databases[0].Model

                existing = [t for t in model.Tables if t.Name == table_name]
                if existing:
                    return ToolFailure(f"Table '{table_name}' already exists.")

                tbl = Table()
                tbl.Name = table_name
                if description: tbl.Description = description
                model.Tables.Add(tbl)

                part = Partition()
                part.Name = f"{table_name}_Partition"
                src = MPartitionSource()
                src.Expression = expression
                part.Source = src
                tbl.Partitions.Add(part)

                model.SaveChanges()
                return f"Created table: {table_name} ({len(tbl.Columns)} columns)"
            except Exception as e:
                return ToolFailure(f"Failed: {str(e)[:300]}")
            finally:
                server.Disconnect()

        elif tool_name == "create_column":
            table_name = arguments.get("table_name", "")
            column_name = arguments.get("column_name", "")
            data_type_str = arguments.get("data_type", "String")
            source_column = arguments.get("source_column", column_name)

            conn, port, db, title, is_remote = _get_connection(arguments.get("port"), mode="write")
            conn.Close()

            import clr
            clr.AddReference(str(Path(r"C:\Program Files\Microsoft Power BI Desktop\bin\Microsoft.AnalysisServices.Server.Tabular.dll")))
            clr.AddReference(str(Path(r"C:\Program Files\Microsoft Power BI Desktop\bin\Microsoft.PowerBI.Tabular.dll")))
            from Microsoft.AnalysisServices.Tabular import Server, DataColumn, DataType

            type_map = {"String": DataType.String, "Int64": DataType.Int64,
                        "Double": DataType.Double, "Boolean": DataType.Boolean,
                        "DateTime": DataType.DateTime, "Decimal": DataType.Decimal}
            dt = type_map.get(data_type_str, DataType.String)

            server = Server()
            try:
                server.Connect(f"Data Source=localhost:{port};Catalog=")
                model = server.Databases[0].Model

                tbl = next((t for t in model.Tables if t.Name == table_name), None)
                if not tbl: return ToolFailure(f"Table '{table_name}' not found.")

                existing = [c for c in tbl.Columns if c.Name == column_name]
                if existing: return ToolFailure(f"Column '{column_name}' already exists in '{table_name}'.")

                col = DataColumn()
                col.Name = column_name
                col.DataType = dt
                col.SourceColumn = source_column
                tbl.Columns.Add(col)
                model.SaveChanges()
                return f"Created column: [{table_name}] {column_name} ({data_type_str})"
            except Exception as e:
                return ToolFailure(f"Failed: {str(e)[:300]}")
            finally:
                server.Disconnect()

        elif tool_name == "get_model_graph":
            conn, port, db, title, is_remote = _get_connection(arguments.get("port"))
            try:
                if is_remote and hasattr(conn, "get_tables"):
                    tables = conn.get_tables()
                    columns_by_table = {
                        table["Name"]: conn.get_columns(table["Name"])
                        for table in tables
                    }
                    rels = conn.get_relationships()
                    lines = [
                        f"Model: {db}",
                        f"Tables: {len(tables)} ({sum(str(t.get('IsHidden', '')).lower() != 'true' for t in tables)} visible)",
                        "=" * 60,
                        "\n-- TABLES --",
                    ]
                    for table in tables:
                        table_name = table["Name"]
                        hidden = " [HIDDEN]" if str(table.get("IsHidden", "")).lower() == "true" else ""
                        lines.append(f"\n[{table_name}]{hidden}")
                        columns = columns_by_table[table_name]
                        for column in columns[:5]:
                            source = f" <- {column['SourceColumn']}" if column.get("SourceColumn") else ""
                            lines.append(f"  - {column['Name']} ({column['DataType']}){source}")
                        if len(columns) > 5:
                            lines.append(f"  ... ({len(columns) - 5} more columns)")

                    lines.append(f"\n-- RELATIONSHIPS ({len(rels)}) --")
                    for relationship in rels:
                        from_table, from_column, to_table, to_column, is_active, cross = (
                            _remote_relationship_details(relationship)
                        )
                        active = "ACTIVE" if is_active else "INACTIVE"
                        lines.append(
                            f"  [{from_table}] {from_column} -> "
                            f"[{to_table}] {to_column} [{active}] [CrossFilter={cross}]"
                        )
                    return "\n".join(lines)

                tables = get_all_tables(conn)
                rels = execute_dmv(conn, "SELECT * FROM $SYSTEM.TMSCHEMA_RELATIONSHIPS")
                columns = execute_dmv(conn, "SELECT * FROM $SYSTEM.TMSCHEMA_COLUMNS")
            finally:
                conn.close() if is_remote else conn.Close()

            tid_to_name = {t["ID"]: t["Name"] for t in tables}
            cid_to_name = {}
            for c in columns:
                cname = c.get("ExplicitName", "") or c.get("InferredName", "")
                cid_to_name[c["ID"]] = cname

            lines = [f"Model: {db}", f"Tables: {len(tables)} ({len([t for t in tables if t.get('IsHidden')!='True'])} visible)", "=" * 60]

            lines.append("\n-- TABLES --")
            for t in tables:
                h = " [HIDDEN]" if t.get("IsHidden") == "True" else ""
                lines.append(f"\n[{t['Name']}]{h}")
                tbl_cols = [c for c in columns if c.get("TableID") == t["ID"]]
                for c in tbl_cols[:5]:
                    cname = c.get("ExplicitName", "") or c.get("InferredName", "")
                    dtype = c.get("ExplicitDataType", c.get("InferredDataType", "?"))
                    src = f" <- {c['SourceColumn']}" if c.get("SourceColumn") else ""
                    lines.append(f"  - {cname} ({dtype}){src}")
                if len(tbl_cols) > 5:
                    lines.append(f"  ... ({len(tbl_cols)-5} more columns)")

            lines.append(f"\n-- RELATIONSHIPS ({len(rels)}) --")
            for r in rels:
                from_tbl = tid_to_name.get(r["FromTableID"], "?")
                to_tbl = tid_to_name.get(r["ToTableID"], "?")
                from_col = cid_to_name.get(r["FromColumnID"], r["FromColumnID"])
                to_col = cid_to_name.get(r["ToColumnID"], r["ToColumnID"])
                active = "ACTIVE" if r.get("IsActive") == "True" else "INACTIVE"
                cross = {"1": "Single", "2": "Both"}.get(r.get("CrossFilteringBehavior", ""), "?")
                lines.append(f"  [{from_tbl}] {from_col} -> [{to_tbl}] {to_col} [{active}] [CrossFilter={cross}]")

            return "\n".join(lines)

        elif tool_name == "bpa_analyze":
            table_filter = (arguments.get("table_filter") or "").lower()
            conn, port, db, title, is_remote = _get_connection(arguments.get("port"))

            if is_remote and hasattr(conn, 'get_measures'):
                # Remote with BIM: use schema-based measures
                all_measures = conn.get_measures(table_filter=table_filter or None)
                if not all_measures:
                    return f"No measures found to analyze (table_filter={table_filter})."
                for measure in all_measures:
                    measure["_TableName"] = measure.get("TableName", "?")
                return analyze_measures(all_measures)

            if is_remote:
                return _no_bim_error("bpa_analyze", db)

            try:
                all_measures = get_all_measures(conn)
                tables = get_all_tables(conn)
                tid_to_name = {t["ID"]: t["Name"] for t in tables}
            finally:
                conn.Close()

            # Filter by table if requested
            measures = []
            for m in all_measures:
                m["_TableName"] = tid_to_name.get(m.get("TableID"), "?")
                if table_filter and table_filter not in m["_TableName"].lower():
                    continue
                measures.append(m)

            if not measures:
                return f"No measures found to analyze (table_filter={table_filter})."

            return analyze_measures(measures)

        elif tool_name == "dependency_analyze":
            measure_name = arguments.get("measure_name", "")
            table = arguments.get("table", "")
            conn, port, db, title, is_remote = _get_connection(arguments.get("port"))

            if is_remote and hasattr(conn, 'get_measures'):
                # Remote with BIM: use schema-based measures
                all_measures = conn.get_measures()
                tables = conn.get_tables()
                table_names = [t['Name'] for t in tables]
                for m in all_measures:
                    m['_TableName'] = m.get('TableName') or m.get('_TableName', '?')
                tracker = build_and_analyze(all_measures, table_names)
                if measure_name:
                    return tracker.format_dependencies(measure_name, table if table else None)
                else:
                    return tracker.format_summary()

            if is_remote:
                return _no_bim_error("dependency_analyze", db)

            try:
                all_measures = get_all_measures(conn)
                tables = get_all_tables(conn)
                tid_to_name = {t["ID"]: t["Name"] for t in tables}
            finally:
                conn.Close()

            # Prepare measures for the tracker
            measures = []
            table_names = []
            for m in all_measures:
                m["_TableName"] = tid_to_name.get(m.get("TableID"), "?")
                measures.append(m)
            for t in tables:
                table_names.append(t["Name"])

            tracker = build_and_analyze(measures, table_names)

            if measure_name:
                return tracker.format_dependencies(measure_name, table if table else None)
            else:
                return tracker.format_summary()

        elif tool_name == "batch_operations":
            ops = arguments.get("operations", [])
            conn, port, db, title, is_remote = _get_connection(arguments.get("port"), mode="write")
            conn.Close()

            import clr
            clr.AddReference(str(Path(r"C:\Program Files\Microsoft Power BI Desktop\bin\Microsoft.AnalysisServices.Server.Tabular.dll")))
            clr.AddReference(str(Path(r"C:\Program Files\Microsoft Power BI Desktop\bin\Microsoft.PowerBI.Tabular.dll")))
            from Microsoft.AnalysisServices.Tabular import Server, Measure

            server = Server()
            results = []
            try:
                server.Connect(f"Data Source=localhost:{port};Catalog=")
                model = server.Databases[0].Model

                for i, op in enumerate(ops):
                    action = op.get("action", "")
                    tname = op.get("table_name", "")
                    mname = op.get("measure_name", "")

                    try:
                        if action == "create_measure":
                            tbl = next((t for t in model.Tables if t.Name == tname), None)
                            if not tbl:
                                raise ValueError(f"Table '{tname}' not found")
                            if any(m.Name == mname for m in tbl.Measures):
                                raise ValueError(f"Measure '{mname}' already exists")
                            m = Measure()
                            m.Name = mname
                            m.Expression = op.get("expression", "")
                            m.DisplayFolder = op.get("display_folder", "ClaudeTest")
                            if op.get("format_string"): m.FormatString = op["format_string"]
                            tbl.Measures.Add(m)
                            results.append(f"OK [{i+1}] Created: [{tname}] {mname}")

                        elif action == "delete_measure":
                            tbl = next((t for t in model.Tables if t.Name == tname), None)
                            if not tbl:
                                raise ValueError(f"Table '{tname}' not found")
                            target = [m for m in tbl.Measures if m.Name == mname]
                            if not target:
                                raise ValueError(f"Measure '{mname}' not found")
                            tbl.Measures.Remove(target[0])
                            results.append(f"OK [{i+1}] Deleted: [{tname}] {mname}")

                        elif action == "replace_in_measure":
                            tbl = next((t for t in model.Tables if t.Name == tname), None)
                            if not tbl:
                                raise ValueError(f"Table '{tname}' not found")
                            target = [m for m in tbl.Measures if m.Name == mname]
                            if not target:
                                raise ValueError(f"Measure '{mname}' not found")
                            old_text = op.get("old_text", "")
                            new_text = op.get("new_text", "")
                            if old_text not in target[0].Expression:
                                raise ValueError(f"'{old_text}' not found in {mname}")
                            target[0].Expression = target[0].Expression.replace(old_text, new_text)
                            results.append(f"OK [{i+1}] Replaced in: [{tname}] {mname}")

                        elif action == "create_table":
                            from Microsoft.AnalysisServices.Tabular import Table, Partition, MPartitionSource, ModeType
                            existing = [t for t in model.Tables if t.Name == tname]
                            if existing:
                                raise ValueError(f"Table '{tname}' already exists")
                            tbl = Table()
                            tbl.Name = tname
                            if op.get("description"): tbl.Description = op["description"]
                            model.Tables.Add(tbl)
                            part = Partition()
                            part.Name = f"{tname}_Partition"
                            src = MPartitionSource()
                            src.Expression = op.get("expression", 'ROW("X", 1)')
                            part.Source = src
                            part.Mode = ModeType.Import
                            tbl.Partitions.Add(part)
                            results.append(f"OK [{i+1}] Created table: {tname}")

                        elif action == "create_column":
                            from Microsoft.AnalysisServices.Tabular import DataColumn, DataType
                            tbl = next((t for t in model.Tables if t.Name == tname), None)
                            if not tbl: raise ValueError(f"Table '{tname}' not found")
                            cname = op.get("column_name", "")
                            if any(c.Name == cname for c in tbl.Columns):
                                raise ValueError(f"Column '{cname}' already exists")
                            type_map = {"String": DataType.String, "Int64": DataType.Int64,
                                        "Double": DataType.Double, "Boolean": DataType.Boolean,
                                        "DateTime": DataType.DateTime, "Decimal": DataType.Decimal}
                            col = DataColumn()
                            col.Name = cname
                            col.DataType = type_map.get(op.get("data_type", "String"), DataType.String)
                            col.SourceColumn = op.get("source_column", cname)
                            tbl.Columns.Add(col)
                            results.append(f"OK [{i+1}] Created column: [{tname}] {cname}")

                        elif action == "delete_table":
                            existing = [t for t in model.Tables if t.Name == tname]
                            if not existing:
                                raise ValueError(f"Table '{tname}' not found")
                            model.Tables.Remove(existing[0])
                            results.append(f"OK [{i+1}] Deleted table: {tname}")

                        else:
                            raise ValueError(f"Unknown action: {action}")
                    except Exception as e:
                        results.append(f"FAIL [{i+1}] {action}: {e}")
                        raise  # Re-raise to trigger rollback

                model.SaveChanges()
                results.append(f"\nBatch committed: {len(ops)} operations")
                return "\n".join(results)

            except Exception as e:
                results.append(f"\nBatch ROLLED BACK: {str(e)[:200]}")
                return ToolFailure("\n".join(results))
            finally:
                server.Disconnect()

        elif tool_name == "report_analyze":
            mode = arguments.get("mode", "structure")
            pbix_path = arguments.get("pbix_path", "")

            if not pbix_path:
                instances = discover_pbi_instances()
                if instances:
                    pbix_path = instances[0].get("pbix_path", "")
                if not pbix_path:
                    return ToolFailure("No PBIX path provided and no local PBIX found.")

            if mode == "structure":
                page_filter = arguments.get("page", "")
                rp = ReportParser(pbix_path)
                if page_filter:
                    visuals = rp.get_visuals(page_filter)
                    lines = [f"# Page: {page_filter}", f"Visuals: {len(visuals)}", ""]
                    for v in visuals:
                        lines.append(f"## [{v['type']}]")
                        for role, qr in v["fields"]:
                            lines.append(f"- {role}: `{qr}`")
                        lines.append("")
                    return "\n".join(lines)
                else:
                    return rp.format_structure()

            elif mode == "measures":
                cross_check = arguments.get("cross_check", False)
                bim_path = arguments.get("bim_path", os.environ.get("PBI_BIM_PATH", ""))
                rp = ReportParser(pbix_path, bim_path=bim_path if cross_check else None)
                return rp.format_measures(cross_check=cross_check)

            elif mode == "field_usage":
                field_name = arguments.get("field_name", "")
                if not field_name:
                    return ToolFailure("Error: field_name is required for mode=field_usage")
                rp = ReportParser(pbix_path)
                return rp.format_usage(field_name)

            else:
                return ToolFailure(f"Unknown mode: {mode}. Use: structure | measures | field_usage")

        elif tool_name == "validate_dax_change":
            expression = arguments.get("expression", "")
            old_text = arguments.get("old_text", "")
            new_text = arguments.get("new_text", "")

            if not expression or not old_text:
                return ToolFailure("Error: expression and old_text are required.")

            dm = DaxModifier(expression)
            lines = []

            ranges = dm._comment_ranges(expression)
            if ranges:
                lines.append("=== // Comments Found ===")
                for start, end, text in ranges:
                    commented = text[2:].strip()
                    lines.append("  Comment: %s" % text)
                    lines.append("  Range: chars %d-%d (full scope, not just //)" % (start, end))
                    lines.append("  Commented-out content: '%s'" % commented)
                lines.append("")

            lines.append("=== Proposed Change ===")
            if old_text in expression:
                dm.proposed = expression.replace(old_text, new_text)
                old_ok, old_msg = dm._check_brackets(expression)
                new_ok, new_msg = dm._check_brackets(dm.proposed)
                lines.append("  Remove: %s" % old_text[:80])
                lines.append("  Add:    %s" % new_text[:80])
                lines.append("  Bracket status: %s -> %s" % (old_msg, new_msg))
                if old_ok and not new_ok:
                    lines.append("  WARNING: This change introduces bracket mismatch!")
                lines.append("")
                lines.append("=== Proposed Expression ===")
                lines.append(dm.proposed)
            else:
                lines.append("  ERROR: '%s' not found in expression." % old_text)
                return ToolFailure("\n".join(lines))

            return "\n".join(lines)

        else:
            return ToolFailure(f"Invalid tool: {tool_name}")

    except Exception as e:
        log.error(f"Tool error: {traceback.format_exc()}")
        return ToolFailure(f"Error: {e}")

# ──────────────────────────────────────────────────────────────
#  Main Loop
# ──────────────────────────────────────────────────────────────

def main(*, bim_local: bool = False) -> None:
    server_name = "pbi-bim-local" if bim_local else SERVER_NAME
    tool_catalog = BIM_TOOLS if bim_local else TOOLS
    log.info("%s MCP Server v%s starting...", server_name, SERVER_VERSION)
    consecutive_errors = 0
    MAX_CONSECUTIVE_ERRORS = 20
    while True:
        request = read_message()
        if request is EOF:
            log.info("EOF received, shutting down")
            break
        if request is None:
            consecutive_errors += 1
            if consecutive_errors > MAX_CONSECUTIVE_ERRORS:
                log.error(f"Too many consecutive parse errors ({consecutive_errors}), shutting down")
                break
            # Brief pause to avoid tight loop on persistent errors
            time.sleep(0.05)
            continue
        consecutive_errors = 0  # Reset on successful parse

        req_id = request.get("id")
        method = request.get("method", "")

        try:
            if method == "initialize":
                send_response(req_id, {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": server_name, "version": SERVER_VERSION},
                })
            elif method == "notifications/initialized":
                pass
            elif method == "tools/list":
                send_response(req_id, {"tools": BIM_TOOLS if bim_local else _available_tools()})
            elif method == "tools/call":
                params = request.get("params", {})
                if not isinstance(params, dict):
                    log.warning("Invalid tools/call params (id=%s)", req_id)
                    send_error(req_id, -32602, "Expected tool parameters as an object")
                    continue
                tool_name = params.get("name", "")
                arguments = params.get("arguments", {})
                if not isinstance(tool_name, str) or not any(tool["name"] == tool_name for tool in tool_catalog):
                    log.warning("Unknown tools/call name (id=%s)", req_id)
                    send_error(req_id, -32602, "Unknown tool")
                    continue
                if not isinstance(arguments, dict):
                    log.warning("Invalid tools/call arguments (id=%s)", req_id)
                    send_error(req_id, -32602, "Expected tool arguments as an object")
                    continue
                started = time.monotonic()
                log.info("Tool started: %s (id=%s)", tool_name, req_id)
                try:
                    with redirect_stdout(sys.stderr):
                        handler = _handle_bim_tool if bim_local else handle_tool_call
                        result = handler(tool_name, arguments)
                finally:
                    log.info("Tool finished: %s (id=%s, %.2fs)",
                             tool_name, req_id, time.monotonic() - started)
                if isinstance(result, ToolFailure):
                    log.warning("Tool failed: %s (id=%s)", tool_name, req_id)
                    send_response(req_id, {"content": [{"type": "text", "text": result.text}], "isError": True})
                else:
                    send_response(req_id, {"content": [{"type": "text", "text": result}]})
            elif method == "ping":
                send_response(req_id, {})
            elif req_id is not None:
                # Unsupported discovery probes must negotiate the legacy
                # initialize handshake, not receive a fabricated success.
                send_error(req_id, -32601, f"Method not found: {method}")
        except Exception as e:
            log.error(f"Error: {traceback.format_exc()}")
            send_error(req_id, -32603, f"Internal error: {e}")

if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--bim-local", action="store_true", help="Expose only the offline BIM file tools.")
    main(bim_local=parser.parse_args().bim_local)