"""
Power Query (M Language) Reader/Writer
======================================
Extracts and modifies Power Query M code from PBIX DataMashup files.

The DataMashup inside a PBIX is typically a ZIP archive containing:
  Formulas/Section1.m    — Primary M language code
  Formulas/Section2.m    — Additional M modules (if present)
  Config/                — Data source configurations
  Data/                  — Cached/preview data

NOTE: In older Power BI Desktop versions, DataMashup may be an OLE Compound
Document instead of a ZIP. This module currently only handles the ZIP format
(used by Power BI Desktop 2021+). For OLE format, a third-party library like
`olefile` would be needed.

Also, the exact structure of DataMashup may vary. This has been tested on:
- Power BI Desktop 2026.06 (ZIP format confirmed)
- Cloud-downloaded PBIX files do NOT contain DataMashup

TODO: Test with real locally-created PBIX files to verify multi-section handling.
"""

import zipfile
import io
import os
from pathlib import Path
from typing import Optional


def extract_m_code(pbix_path: str) -> Optional[str]:
    """
    Extract the main Power Query M code from a PBIX file.
    Returns the content of the first .m file found in Formulas/, or None.
    For multiple modules, use extract_all_m_modules() instead.
    """
    modules = extract_all_m_modules(pbix_path)
    if not modules:
        return None
    # Return Section1.m first, then fall back to any .m file
    for preferred in ["Formulas/Section1.m"]:
        if preferred in modules:
            return modules[preferred]
    return next(iter(modules.values()))


def extract_all_m_modules(pbix_path: str) -> dict[str, str]:
    """
    Extract all M language modules from the DataMashup.
    Returns dict of {filename: content}.
    """
    pbix_path = Path(pbix_path)
    if not pbix_path.exists():
        raise FileNotFoundError(f"PBIX not found: {pbix_path}")

    with zipfile.ZipFile(pbix_path, 'r') as zf:
        if "DataMashup" not in zf.namelist():
            return {}

        mashup_bytes = zf.read("DataMashup")

    modules = {}
    with zipfile.ZipFile(io.BytesIO(mashup_bytes), 'r') as mz:
        for name in mz.namelist():
            if name.startswith("Formulas/") and name.endswith(".m"):
                modules[name] = mz.read(name).decode("utf-8-sig")

    return modules


def update_m_code(pbix_path: str, new_code: str,
                  module_name: str = "Formulas/Section1.m") -> str:
    """
    Direct DataMashup editing is disabled because it cannot safely target
    one query inside a shared M module. Use the live TOM MCP workflow.
    """
    raise NotImplementedError(
        "Direct PBIX DataMashup edits are disabled. Use update_power_query against "
        "a running local Power BI Desktop model; review the preview and save the PBIX in Desktop."
    )


def has_power_query(pbix_path: str) -> bool:
    """Check if a PBIX file contains Power Query (DataMashup with M code)."""
    try:
        modules = extract_all_m_modules(pbix_path)
        return len(modules) > 0
    except Exception:
        return False


def analyze_m_code(m_code: str) -> dict:
    """
    Analyze M code for common patterns and metrics.
    Returns a summary dict with:
      - steps: list of applied step names
      - source_type: type of data source
      - line_count: total lines
      - complexity_score: rough complexity estimate
    """
    lines = m_code.strip().split("\n")
    steps = []
    source_type = "unknown"

    for line in lines:
        stripped = line.strip()
        # Detect step names: #"Step Name" or bare identifiers before =
        if "=" in stripped:
            left = stripped.split("=")[0].strip()
            if left.startswith('#"') or (left and not left.startswith("//") and not left.startswith("in")):
                steps.append(left)

        # Detect source type
        if "Sql.Database" in stripped or "Sql.Databases" in stripped:
            source_type = "SQL Server"
        elif "Web.Contents" in stripped:
            source_type = "Web"
        elif "Csv.Document" in stripped or "Excel.Workbook" in stripped:
            source_type = "File (CSV/Excel)"
        elif "Json.Document" in stripped:
            source_type = "JSON"
        elif "OData.Feed" in stripped:
            source_type = "OData"
        elif "GoogleSheets" in stripped:
            source_type = "Google Sheets"
        elif "Table.FromRows" in stripped:
            source_type = "Inline Data"

    complexity = 0
    complexity += m_code.count("Table.") * 2
    complexity += m_code.count("List.") * 1
    complexity += m_code.count("each ") * 1
    complexity += m_code.count("let") * 0
    complexity += m_code.count("Merge") * 3
    complexity += m_code.count("Append") * 2
    complexity += m_code.count("NestedJoin") * 3

    return {
        "steps": steps,
        "step_count": len(steps),
        "source_type": source_type,
        "line_count": len(lines),
        "char_count": len(m_code),
        "complexity_score": complexity,
    }