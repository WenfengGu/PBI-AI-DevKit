"""
BIM File Reader/Writer
======================
Reads and modifies Tabular Model Schema (BIM) JSON files.
BIM files are the standard format for Tabular Editor, SSDT, and Power BI Project.
"""
import codecs
import hashlib
import json
import os
import shutil
from pathlib import Path
from tempfile import NamedTemporaryFile


def expression_text(expr: str | list[str]) -> str:
    return '\n'.join(expr) if isinstance(expr, list) else str(expr or '')


def _unique_json_object(pairs: list[tuple[str, object]]) -> dict:
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"Duplicate BIM JSON property: {key!r}.")
        result[key] = value
    return result


def _named_items(value: object, label: str) -> dict[str, dict]:
    if not isinstance(value, list):
        raise ValueError(f"{label} must be an array.")
    result = {}
    for index, item in enumerate(value):
        name = item.get("name") if isinstance(item, dict) else None
        if not isinstance(name, str) or not name.strip():
            raise ValueError(f"{label}[{index}] must be an object with a non-empty name.")
        key = name.casefold()
        if key in result:
            raise ValueError(f"Duplicate name in {label}: {name!r}.")
        result[key] = item
    return result


def _check_expression(expression: object, label: str) -> None:
    if isinstance(expression, str) or (
        isinstance(expression, list) and all(isinstance(line, str) for line in expression)
    ):
        return
    raise ValueError(f"{label} must be a string or an array of strings.")


class BimModel:
    def __init__(self, bim_path: str):
        self.path = Path(bim_path)
        self._original = self.path.read_bytes()
        self.data = json.loads(self._original.decode("utf-8-sig"), object_pairs_hook=_unique_json_object)
        if not isinstance(self.data, dict):
            raise ValueError("BIM root must be a JSON object.")
        self.model = self.data.get('model', {})

    @property
    def sha256(self) -> str:
        return hashlib.sha256(self._original).hexdigest()

    def validate_structure(self) -> None:
        if not isinstance(self.data.get("model"), dict):
            raise ValueError("BIM must contain a model object.")
        tables = _named_items(self.model.get("tables"), "model.tables")
        table_columns = {}
        for key, table in tables.items():
            label = f"Table {table['name']!r}"
            table_columns[key] = _named_items(table.get("columns", []), f"{label}.columns")
            for measure in _named_items(table.get("measures", []), f"{label}.measures").values():
                _check_expression(measure.get("expression"), f"{label} measure {measure['name']!r}.expression")
            for partition in _named_items(table.get("partitions", []), f"{label}.partitions").values():
                source = partition.get("source")
                if not isinstance(source, dict):
                    raise ValueError(f"{label} partition {partition['name']!r} must have a source object.")
                if "expression" in source:
                    _check_expression(source["expression"], f"{label} partition {partition['name']!r}.expression")

        roles = self.model.get("roles", [])
        role_items = roles.get("roles", []) if isinstance(roles, dict) else roles
        _named_items(role_items, "model.roles")
        relationships = _named_items(self.model.get("relationships", []), "model.relationships")
        for relationship in relationships.values():
            for end in ("from", "to"):
                table = relationship.get(f"{end}Table")
                column = relationship.get(f"{end}Column")
                if not (
                    isinstance(table, str) and isinstance(column, str)
                    and column.casefold() in table_columns.get(table.casefold(), {})
                ):
                    raise ValueError(f"Relationship {relationship['name']!r} has an invalid {end} column reference.")
        for expression in _named_items(self.model.get("expressions", []), "model.expressions").values():
            if expression.get("kind") not in ("m", "dax"):
                raise ValueError(f"Expression {expression['name']!r} has an unsupported kind.")
            _check_expression(expression.get("expression"), f"Expression {expression['name']!r}.expression")

    @property
    def name(self) -> str:
        return self.data.get('name', 'Unknown')

    @property
    def compatibility_level(self) -> int:
        return self.data.get('compatibilityLevel', 0)

    def get_tables(self) -> list[dict]:
        return self.model.get('tables', [])

    def get_measures(self, table_filter: str = None, name_filter: str = None) -> list[dict]:
        results = []
        for t in self.get_tables():
            if table_filter and table_filter.lower() not in t['name'].lower():
                continue
            for m in t.get('measures', []):
                if name_filter and name_filter.lower() not in m['name'].lower():
                    continue
                results.append({
                    'name': m['name'],
                    'table': t['name'],
                    'expression': expression_text(m.get('expression', '')),
                    'displayFolder': m.get('displayFolder', ''),
                    'formatString': m.get('formatString', ''),
                    'description': m.get('description', ''),
                })
        return results

    def get_columns(self, table_name: str) -> list[dict]:
        for t in self.get_tables():
            if t['name'] == table_name:
                return t.get('columns', [])
        return []

    def get_partition(self, table_name: str, partition_name: str) -> dict | None:
        table = next((item for item in self.get_tables() if item.get("name") == table_name), None)
        if table is None:
            return None
        return next((part for part in table.get("partitions", []) if part.get("name") == partition_name), None)

    def get_expressions(self) -> list[dict]:
        return self.model.get("expressions", [])

    def set_partition_expression(self, table_name: str, partition_name: str, expression: str) -> str:
        partition = self.get_partition(table_name, partition_name)
        if partition is None:
            raise ValueError(f"Partition not found: {partition_name!r} in {table_name!r}.")
        source = partition.get("source")
        if not isinstance(source, dict) or source.get("type") not in ("m", "calculated"):
            raise ValueError("Only M and calculated DAX partitions can be edited; other partition types are unsupported.")
        original = source.get("expression")
        _check_expression(original, "Partition expression")
        before = expression_text(original)
        if expression == before:
            raise ValueError("The proposed expression is unchanged.")
        source["expression"] = expression.split("\n") if isinstance(original, list) else expression
        return before

    def set_shared_expression(self, name: str, expression: str) -> str:
        shared = next((item for item in self.get_expressions() if item.get("name") == name), None)
        if shared is None:
            raise ValueError(f"Shared expression not found: {name!r}.")
        if shared.get("kind") != "m":
            raise ValueError("Only shared M expressions can be edited.")
        original = shared.get("expression")
        _check_expression(original, "Shared M expression")
        before = expression_text(original)
        if expression == before:
            raise ValueError("The proposed expression is unchanged.")
        shared["expression"] = expression.split("\n") if isinstance(original, list) else expression
        return before

    def build_table(
        self,
        table_name: str,
        columns: list[dict],
        partition_name: str,
        partition_type: str,
        expression: str,
    ) -> dict:
        existing_tables = _named_items(self.model.get("tables"), "model.tables")
        if table_name.casefold() in existing_tables:
            raise ValueError(f"Table already exists: {table_name!r}.")
        if partition_type not in ("m", "calculated"):
            raise ValueError("New tables support only M or calculated DAX partitions.")
        if not isinstance(columns, list) or not columns:
            raise ValueError("At least one column definition is required.")
        column_names = set()
        table_columns = []
        data_types = {"string", "int64", "double", "decimal", "dateTime", "boolean", "date", "time", "binary", "variant"}
        for index, column in enumerate(columns):
            if not isinstance(column, dict) or set(column) - {"name", "data_type", "source_column"}:
                raise ValueError(f"columns[{index}] must contain only name, data_type, and optional source_column.")
            name, data_type = column.get("name"), column.get("data_type")
            source_column = column.get("source_column", name)
            if not isinstance(name, str) or not name.strip():
                raise ValueError(f"columns[{index}].name must be a non-empty string.")
            if name.casefold() in column_names:
                raise ValueError(f"Duplicate column name: {name!r}.")
            if not isinstance(data_type, str) or data_type not in data_types:
                raise ValueError(f"Unsupported data_type for column {name!r}.")
            if not isinstance(source_column, str) or not source_column.strip():
                raise ValueError(f"columns[{index}].source_column must be a non-empty string.")
            column_names.add(name.casefold())
            table_columns.append({"name": name, "dataType": data_type, "sourceColumn": source_column})

        if partition_type == "m":
            partition = {
                "name": partition_name,
                "dataView": "full",
                "source": {"type": "m", "expression": expression.split("\n")},
            }
        else:
            partition = {
                "name": partition_name,
                "mode": "import",
                "source": {"type": "calculated", "expression": expression},
            }
        candidate = {"name": table_name, "columns": table_columns, "partitions": [partition]}
        self.model["tables"].append(candidate)
        try:
            self.validate_structure()
        finally:
            self.model["tables"].pop()
        return candidate

    def get_relationships(self) -> list[dict]:
        return self.model.get('relationships', [])

    def get_roles(self) -> list[dict]:
        roles = self.model.get('roles', {})
        if isinstance(roles, list):
            return roles
        return roles.get('roles', [])

    def get_partitions(self) -> list[dict]:
        results = []
        for t in self.get_tables():
            for p in t.get('partitions', []):
                src = p.get('source', {})
                expr = expression_text(src.get('expression', ''))
                if expr:
                    results.append({
                        'table': t['name'],
                        'name': p['name'],
                        'expression': expr,
                        'type': src.get('type', 'm'),
                    })
        return results

    def search_dax(self, pattern: str, case_sensitive: bool = False) -> list[dict]:
        results = []
        for m in self.get_measures():
            expr = m['expression']
            if case_sensitive:
                found = pattern in expr
            else:
                found = pattern.lower() in expr.lower()
            if found:
                results.append(m)
        return results

    def replace_in_measure(self, table_name: str, measure_name: str,
                           old_text: str, new_text: str) -> bool:
        for t in self.model.get('tables', []):
            if t['name'] == table_name:
                for m in t.get('measures', []):
                    if m['name'] == measure_name:
                        original = m.get('expression', '')
                        expr = expression_text(original)
                        if old_text and old_text in expr:
                            updated = expr.replace(old_text, new_text)
                            m['expression'] = updated.split('\n') if isinstance(original, list) else updated
                            return True
                        return False
        return False

    def _write_backup(self, path: Path) -> Path:
        backup_path = path.with_suffix(".bim.bak")
        try:
            descriptor = os.open(backup_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            file = NamedTemporaryFile("wb", dir=path.parent, prefix=f"{path.stem}.", suffix=".bim.bak", delete=False)
            backup_path = Path(file.name)
        else:
            file = os.fdopen(descriptor, "wb")
        try:
            with file:
                file.write(self._original)
                file.flush()
                os.fsync(file.fileno())
        except OSError:
            backup_path.unlink(missing_ok=True)
            raise
        return backup_path

    def save(self, backup: bool = True) -> Path | None:
        path = self.path.resolve(strict=True)
        if not os.access(path, os.W_OK):
            raise PermissionError("BIM file is read-only or not writable.")
        if path.read_bytes() != self._original:
            raise ValueError("BIM changed on disk; reopen it before saving.")
        encoding = "utf-8-sig" if self._original.startswith(codecs.BOM_UTF8) else "utf-8"
        newline = "\r\n" if b"\r\n" in self._original else "\n"
        body = json.dumps(self.data, indent=2, ensure_ascii=False, allow_nan=False).replace("\n", newline)
        if self._original.endswith(b"\n"):
            body += newline
        updated = body.encode(encoding)
        staged = None
        try:
            with NamedTemporaryFile("wb", dir=path.parent, suffix=".tmp", delete=False) as file:
                staged = Path(file.name)
                file.write(updated)
                file.flush()
                os.fsync(file.fileno())
            shutil.copymode(path, staged)
            backup_path = self._write_backup(path) if backup else None
            if path.read_bytes() != self._original:
                raise ValueError("BIM changed on disk; reopen it before saving.")
            os.replace(staged, path)
        finally:
            if staged is not None:
                staged.unlink(missing_ok=True)
        self._original = updated
        return backup_path

    def get_summary(self) -> dict:
        tables = self.get_tables()
        measures = self.get_measures()
        partitions = self.get_partitions()
        return {
            'name': self.name,
            'compatibility_level': self.compatibility_level,
            'tables': len(tables),
            'visible_tables': len([t for t in tables if not t.get('isHidden')]),
            'measures': len(measures),
            'relationships': len(self.get_relationships()),
            'roles': len(self.get_roles()),
            'partitions_with_m': len(partitions),
        }