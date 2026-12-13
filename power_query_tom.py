"""Read and update M partitions in a running local Power BI Desktop model."""

import hashlib
import json

from ssas_client import PBI_BIN


def _connect(port: int):
    import clr

    clr.AddReference(str(PBI_BIN / "Microsoft.AnalysisServices.Server.Tabular.dll"))
    clr.AddReference(str(PBI_BIN / "Microsoft.PowerBI.Tabular.dll"))
    from Microsoft.AnalysisServices.Tabular import Server

    server = Server()
    server.Connect(f"Data Source=localhost:{port};Catalog=")
    return server


def _model_target(server, database_name: str, table_name: str):
    database = next((db for db in server.Databases if db.Name == database_name), None)
    if database is None:
        raise ValueError(f"Database '{database_name}' was not found on the selected local port.")

    model = database.Model
    table = next((item for item in model.Tables if item.Name == table_name), None)
    if table is None:
        raise ValueError(f"Table '{table_name}' was not found in the selected model.")
    return model, table


def _m_partitions(table) -> list:
    return [
        partition for partition in table.Partitions
        if partition.Source is not None
        and partition.Source.GetType().Name == "MPartitionSource"
    ]


def read_m_partitions(port: int, database_name: str, table_name: str) -> list[dict]:
    """Return all M partition names and complete expressions for one table."""
    server = _connect(port)
    try:
        _, table = _model_target(server, database_name, table_name)
        partitions = _m_partitions(table)
        if not partitions:
            raise ValueError(f"Table '{table_name}' has no M-source partitions.")
        return [
            {"partition_name": partition.Name, "expression": partition.Source.Expression or ""}
            for partition in partitions
        ]
    finally:
        server.Disconnect()


def edit_fingerprint(table_name: str, partition_name: str, current_code: str, new_code: str) -> str:
    payload = json.dumps(
        [table_name, partition_name, current_code, new_code],
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def update_m_partition(
    port: int,
    database_name: str,
    table_name: str,
    partition_name: str,
    expected_current_code: str,
    new_code: str,
) -> str:
    """Update exactly one M partition after checking its current expression."""
    server = _connect(port)
    try:
        model, table = _model_target(server, database_name, table_name)
        partition = next(
            (item for item in _m_partitions(table) if item.Name == partition_name),
            None,
        )
        if partition is None:
            raise ValueError(
                f"M partition '{partition_name}' was not found in table '{table_name}'."
            )

        source = partition.Source
        current_code = source.Expression or ""
        if current_code != expected_current_code:
            raise ValueError("The M partition changed after preview; read it again before applying.")

        source.Expression = new_code
        try:
            model.SaveChanges()
        except Exception:
            source.Expression = current_code
            raise

        saved_code = source.Expression or ""
        if saved_code != new_code:
            raise RuntimeError("Power BI Desktop did not confirm the requested M expression.")
        return saved_code
    finally:
        server.Disconnect()
