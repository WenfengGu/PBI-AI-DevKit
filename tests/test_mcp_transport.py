"""Offline MCP regressions. Run: python -m unittest discover -s tests -p test_mcp_transport.py"""

import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import server
import ssas_client
import launch_fendi_mcp
import bim_reader
import power_query_tom
import power_query


class McpTransportTests(unittest.TestCase):
    def test_whitespace_json_does_not_consume_next_request(self):
        request = {"jsonrpc": "2.0", "id": 1, "method": "ping"}
        data = b" \t" + json.dumps(request).encode() + b"\n"
        with patch.object(sys, "stdin", io.TextIOWrapper(io.BytesIO(data))):
            self.assertEqual(server.read_message(), request)

    def test_bad_line_does_not_consume_next_request(self):
        request = {"jsonrpc": "2.0", "id": 2, "method": "ping"}
        data = b"not-json\n" + json.dumps(request).encode() + b"\n"
        with patch.object(sys, "stdin", io.TextIOWrapper(io.BytesIO(data))):
            self.assertIsNone(server.read_message())
            self.assertEqual(server.read_message(), request)

    def test_legacy_framing_and_eof_still_work(self):
        request = {"jsonrpc": "2.0", "id": 3, "method": "ping"}
        body = json.dumps(request).encode()
        data = b"\xef\xbb\xbfContent-Length: " + str(len(body)).encode() + b"\r\n\r\n" + body
        with patch.object(sys, "stdin", io.TextIOWrapper(io.BytesIO(data))):
            self.assertEqual(server.read_message(), request)
            self.assertIs(server.read_message(), server.EOF)

    def test_discovery_probe_falls_back_to_legacy_handshake(self):
        requests = [
            {"jsonrpc": "2.0", "id": "probe", "method": "server/discover"},
            {"jsonrpc": "2.0", "id": 1, "method": "initialize"},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
            server.EOF,
        ]
        with patch.object(server, "read_message", side_effect=requests), \
                patch.object(server, "send_message") as send:
            server.main()
        messages = [call.args[0] for call in send.call_args_list]
        self.assertEqual(messages[0]["error"]["code"], -32601)
        self.assertEqual(messages[0]["id"], "probe")
        self.assertEqual(messages[1]["result"]["protocolVersion"], "2024-11-05")
        self.assertIn("tools", messages[2]["result"])
        self.assertEqual(len(messages), 3)

    def test_unknown_notifications_have_no_response(self):
        requests = [
            {"jsonrpc": "2.0", "method": "notifications/cancelled",
             "params": {"requestId": 99}},
            {"jsonrpc": "2.0", "id": 0, "method": "ping"},
            server.EOF,
        ]
        with patch.object(server, "read_message", side_effect=requests), \
                patch.object(server, "send_message") as send:
            server.main()
        send.assert_called_once_with({"jsonrpc": "2.0", "id": 0, "result": {}})

    def test_tool_prints_do_not_corrupt_protocol_output(self):
        requests = [
            {"jsonrpc": "2.0", "id": 4, "method": "tools/call",
             "params": {"name": "discover", "arguments": {}}},
            server.EOF,
        ]
        def noisy_tool(name, arguments):
            print("diagnostic output")
            return "ok"

        output = io.TextIOWrapper(io.BytesIO(), encoding="utf-8")
        errors = io.StringIO()
        with patch.object(server, "read_message", side_effect=requests), \
                patch.object(server, "handle_tool_call", side_effect=noisy_tool), \
                patch.object(sys, "stdout", output), patch.object(sys, "stderr", errors):
            server.main()
        output.flush()
        response = json.loads(output.buffer.getvalue())
        self.assertEqual(response["result"]["content"][0]["text"], "ok")
        self.assertNotIn("isError", response["result"])
        self.assertIn("diagnostic output", errors.getvalue())

    def test_invalid_tool_selection_and_tool_failures_are_distinguished(self):
        calls = [
            ("not_a_tool", {}),
            ("report_analyze", {"mode": "field_usage", "pbix_path": "example.pbix"}),
            ("report_analyze", {"pbix_path": "missing.pbix"}),
        ]
        requests = [
            {"jsonrpc": "2.0", "id": request_id, "method": "tools/call",
             "params": {"name": name, "arguments": arguments}}
            for request_id, (name, arguments) in enumerate(calls, 1)
        ]
        with patch.object(server, "read_message", side_effect=[*requests, server.EOF]), \
                patch.object(server, "send_message") as send, \
                patch.object(server, "ReportParser", side_effect=FileNotFoundError("missing.pbix")):
            server.main()

        unknown, invalid, missing = [call.args[0] for call in send.call_args_list]
        self.assertEqual(unknown["error"]["code"], -32602)
        self.assertIs(invalid["result"]["isError"], True)
        self.assertIn("field_name is required", invalid["result"]["content"][0]["text"])
        self.assertIs(missing["result"]["isError"], True)
        self.assertIn("missing.pbix", missing["result"]["content"][0]["text"])


class ColumnMetadataTests(unittest.TestCase):
    def test_column_metadata_preserves_names_and_resolves_automatic_types(self):
        raw = [
            {"Name": "Legacy", "DataType": "2", "TableID": "1"},
            {"ExplicitName": "Amount", "InferredName": "SourceAmount",
             "ExplicitDataType": "8", "InferredDataType": "6", "SourceColumn": "AmountRaw"},
            {"ExplicitName": "", "InferredName": "Quantity",
             "ExplicitDataType": "1", "InferredDataType": "6"},
        ]
        with patch.object(ssas_client, "execute_dmv", return_value=raw):
            rows = ssas_client.get_all_columns(Mock())

        self.assertEqual([(row["Name"], row["DataType"]) for row in rows],
                         [("Legacy", "2"), ("Amount", "8"), ("Quantity", "6")])
        self.assertEqual(rows[0]["TableID"], "1")
        self.assertEqual(rows[1]["SourceColumn"], "AmountRaw")


class RemoteSchemaToolTests(unittest.TestCase):
    class RemoteClient:
        def __init__(self):
            self.closed = False
            self.relationships = [
                {
                    "fromTable": "Calendar",
                    "fromColumn": "Date",
                    "toTable": "Sales",
                    "toColumn": "Date",
                    "crossFilteringBehavior": None,
                },
                {
                    "fromTable": "Customer",
                    "fromColumn": "ID",
                    "toTable": "Sales",
                    "toColumn": "CustomerID",
                    "isActive": False,
                    "crossFilteringBehavior": "bothDirections",
                },
            ]
            self.measures = [
                {
                    "Name": "% Appointment Rate",
                    "TableName": "KPI_Curr_CN",
                    "Expression": "DIVIDE([Checked In], [Contacted])",
                    "DisplayFolder": "Appointments",
                    "FormatString": "",
                },
            ]

        def close(self):
            self.closed = True

        def get_tables(self):
            return [
                {"Name": "Calendar", "IsHidden": "False"},
                {"Name": "Sales", "IsHidden": "False"},
                {"Name": "KPI_Curr_CN", "IsHidden": "True"},
            ]

        def get_columns(self, table_name):
            columns = {
                "Calendar": [
                    {"Name": "Date", "DataType": "dateTime", "IsHidden": "False",
                     "SourceColumn": "Date"},
                ],
                "Sales": [
                    {"Name": "Date", "DataType": "dateTime", "IsHidden": "False",
                     "SourceColumn": "SalesDate"},
                    {"Name": "CustomerID", "DataType": "string", "IsHidden": "False",
                     "SourceColumn": "CustomerID"},
                ],
                "KPI_Curr_CN": [],
            }
            return columns[table_name]

        def get_measures(self, **_filters):
            return [dict(measure) for measure in self.measures]

        def search_dax(self, _pattern, _case_sensitive):
            return [dict(measure) for measure in self.measures]

        def get_relationships(self):
            return [dict(relationship) for relationship in self.relationships]

        def execute_dax(self, query):
            self.validation_query = query
            return [{"[x]": 2}]

    def setUp(self):
        self.remote = self.RemoteClient()
        self.connection = self.enterContext(
            patch.object(
                server,
                "_get_connection",
                return_value=(self.remote, None, "target Sales", "", True),
            )
        )

    def test_search_dax_uses_remote_table_name(self):
        result = server.handle_tool_call("search_dax", {"pattern": "DIVIDE"})

        self.assertIn("[KPI_Curr_CN] % Appointment Rate", result)
        self.assertIn(">>> DIVIDE([Checked In], [Contacted])", result)

    def test_relationships_normalize_bim_keys_and_default_values(self):
        result = server.handle_tool_call("get_relationships", {})

        self.assertIn("[Calendar] Date -> [Sales] Date  [ACTIVE] [CrossFilter=Single]", result)
        self.assertIn("[Customer] ID -> [Sales] CustomerID  [INACTIVE] [CrossFilter=Both]", result)

    def test_remote_dax_validation_uses_query_scoped_measure(self):
        result = server.handle_tool_call("validate_dax", {"expression": "1 + 1"})

        self.assertEqual(result, "VALID: 1 + 1")
        self.assertIn("DEFINE MEASURE 'Calendar'[_McpValidate_", self.remote.validation_query)
        self.assertIn("EVALUATE ROW(\"x\", [_McpValidate_", self.remote.validation_query)
        self.assertTrue(self.remote.closed)

    def test_remote_dax_validation_reports_query_errors(self):
        with patch.object(self.remote, "execute_dax", side_effect=RuntimeError("invalid expression")):
            result = server.handle_tool_call("validate_dax", {"expression": "NOT VALID DAX"})

        self.assertIsInstance(result, server.ToolFailure)
        self.assertIn("INVALID: invalid expression", result.text)
        self.assertTrue(self.remote.closed)

    def test_remote_model_graph_uses_bim_metadata(self):
        with patch.object(server, "execute_dmv", side_effect=AssertionError("local DMV used")):
            result = server.handle_tool_call("get_model_graph", {})

        self.assertIn("Tables: 3 (2 visible)", result)
        self.assertIn("SalesDate", result)
        self.assertIn("[Calendar] Date -> [Sales] Date [ACTIVE] [CrossFilter=Single]", result)
        self.assertIn("[Customer] ID -> [Sales] CustomerID [INACTIVE] [CrossFilter=Both]", result)
        self.assertTrue(self.remote.closed)

    def test_remote_snapshot_uses_bim_metadata(self):
        import json

        with patch.object(server, "execute_dmv", side_effect=AssertionError("local DMV used")):
            result = server.handle_tool_call("export_model_snapshot", {})

        snapshot = json.loads(result)
        self.assertEqual(snapshot["summary"], {
            "tables": 3,
            "visible_tables": 2,
            "measures": 1,
            "columns": 3,
            "relationships": 2,
        })
        self.assertEqual(snapshot["measures"][0]["table"], "KPI_Curr_CN")
        self.assertEqual(snapshot["relationships"][0]["from"], "Calendar[Date]")
        self.assertTrue(snapshot["relationships"][0]["active"])
        self.assertFalse(snapshot["relationships"][1]["active"])
        self.assertTrue(self.remote.closed)

    def test_remote_bpa_includes_measure_table_name(self):
        result = server.handle_tool_call("bpa_analyze", {"table_filter": "KPI_Curr_CN"})

        self.assertIn("[KPI_Curr_CN] % Appointment Rate", result)
        self.assertNotIn("[?] % Appointment Rate", result)


class RemoteOnlyProfileTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(server.os.environ, {
            "PBI_REMOTE_ONLY": "1",
            "PBI_XMLA_SERVER": "powerbi://api.powerbi.cn/v1.0/myorg/Sales%20DEV",
            "PBI_XMLA_DATABASE": "Sales Model",
            "PBI_BIM_PATH": "",
        }))

    def test_explicit_port_and_writes_never_reach_local_connection(self):
        with patch.object(server, "discover_pbi_instances") as discover, \
                patch.object(server, "connect_to_instance") as connect:
            for name, args in (
                ("run_dax", {"port": 60000, "query": 'EVALUATE ROW("x", 1)'}),
                ("update_power_query", {}),
                ("read_power_query_partition", {"table_name": "T"}),
            ):
                self.assertIsInstance(server.handle_tool_call(name, args), server.ToolFailure)
            discover.assert_not_called()
            connect.assert_not_called()
        remote_tools = {tool["name"] for tool in server._available_tools()}
        self.assertNotIn("update_power_query", remote_tools)
        self.assertNotIn("read_power_query_partition", remote_tools)

    def test_exact_target_does_not_fall_back_to_similar_workspace(self):
        with patch.object(ssas_client.RemotePowerBI, "list_workspaces", return_value=[
            {"id": "test-prod", "name": "Sales DEV Backup"},
        ]), patch.object(ssas_client.RemotePowerBI, "list_datasets") as datasets, \
                patch.object(server, "discover_pbi_instances") as discover:
            with self.assertRaisesRegex(RuntimeError, "exact workspace match"):
                server._get_connection()
            datasets.assert_not_called()
            discover.assert_not_called()

    def test_duplicate_models_are_not_selected(self):
        with patch.object(ssas_client.RemotePowerBI, "list_workspaces", return_value=[
            {"id": "test-dev", "name": "Sales DEV"},
        ]), patch.object(ssas_client.RemotePowerBI, "list_datasets", return_value=[
            {"id": "test-ds1", "name": "Sales Model"},
            {"id": "test-ds2", "name": "Sales Model"},
        ]) as datasets:
            with self.assertRaisesRegex(RuntimeError, "exact model match"):
                server._get_connection()
            datasets.assert_called_once_with("test-dev")

    def test_workspace_profile_requires_model_and_never_uses_default_or_bim(self):
        with patch.dict(server.os.environ, {
            "PBI_SELECT_MODEL": "1", "PBI_BIM_PATH": "other-model.bim",
        }), patch.object(server, "RemotePowerBIWithSchema") as schema, \
                patch.object(ssas_client.RemotePowerBI, "list_workspaces", return_value=[
                    {"id": "test-dev", "name": "Sales DEV"}, {"id": "test-prod", "name": "Sales PROD"},
                ]), patch.object(ssas_client.RemotePowerBI, "list_datasets", return_value=[
                    {"id": "test-ds1", "name": "Sales Model"},
                    {"id": "test-ds2", "name": "Other Model"},
                ]) as datasets:
            with self.assertRaisesRegex(RuntimeError, "no default model"):
                server._get_connection()
            datasets.assert_not_called()
            discovery = server.handle_tool_call("discover", {})
            self.assertIn("Other Model", discovery)
            self.assertNotIn("test-prod", discovery)
            tools = {tool["name"]: tool["inputSchema"] for tool in server._available_tools()}
            self.assertIn("model", tools["run_dax"]["required"])
            self.assertNotIn("get_tables", tools)
            for selection, expected in (("test-ds2", "Other Model"), ("Sales Model", "Sales Model")):
                conn, _, db, _, _ = server._get_connection(model=selection)
                self.assertEqual(db, expected)
                self.assertEqual(conn.get_info()["workspace_id"], "test-dev")
            with self.assertRaisesRegex(RuntimeError, "exact model match"):
                server._get_connection(model="Outside Model")
            self.assertTrue(all(call.args == ("test-dev",) for call in datasets.call_args_list))
            schema.assert_not_called()

    def test_fixed_profile_rejects_model_override(self):
        with patch.object(server, "RemotePowerBI") as client:
            with self.assertRaisesRegex(RuntimeError, "cannot select another"):
                server._get_connection(model="Other Model")
            client.assert_not_called()


class PowerQueryTomTests(unittest.TestCase):
    class SourceType:
        Name = "MPartitionSource"

    class NonMSourceType:
        Name = "PolicyRangePartitionSource"

    class Source:
        def __init__(self, expression, source_type="MPartitionSource"):
            self.Expression = expression
            self.source_type = source_type

        def GetType(self):
            return (PowerQueryTomTests.SourceType if self.source_type == "MPartitionSource"
                    else PowerQueryTomTests.NonMSourceType)()

    class Partition:
        def __init__(self, name, expression, source_type="MPartitionSource"):
            self.Name = name
            self.Source = PowerQueryTomTests.Source(expression, source_type)

    class Model:
        def __init__(self):
            self.save_count = 0
            self.fail_save = False

        def SaveChanges(self):
            self.save_count += 1
            if self.fail_save:
                raise RuntimeError("save rejected")

    class Server:
        def __init__(self, database_name, model):
            self.Databases = [Mock(Name=database_name, Model=model)]
            self.Disconnect = Mock()

    def setUp(self):
        self.model = self.Model()
        self.partition = self.Partition("Query Partition", "let Source = 1 in Source")
        self.policy = self.Partition("Incremental", "", "PolicyRangePartitionSource")
        self.table = Mock(Name="Query", Partitions=[self.partition, self.policy])
        self.model.Tables = [self.table]
        self.server = self.Server("Local Model", self.model)
        self.connect = self.enterContext(patch.object(power_query_tom, "_connect", return_value=self.server))

    def test_reads_complete_m_partitions_and_excludes_policy_partitions(self):
        result = power_query_tom.read_m_partitions(65064, "Local Model", "Query")
        self.assertEqual(result, [{
            "partition_name": "Query Partition",
            "expression": "let Source = 1 in Source",
        }])
        self.connect.assert_called_once_with(65064)
        self.server.Disconnect.assert_called_once()

    def test_update_changes_only_requested_partition_and_saves_model(self):
        saved = power_query_tom.update_m_partition(
            65064, "Local Model", "Query", "Query Partition",
            "let Source = 1 in Source", "let Source = 2 in Source",
        )
        self.assertEqual(saved, "let Source = 2 in Source")
        self.assertEqual(self.policy.Source.Expression, "")
        self.assertEqual(self.model.save_count, 1)
        self.server.Disconnect.assert_called_once()

    def test_update_rejects_stale_expression_without_saving(self):
        with self.assertRaisesRegex(ValueError, "changed after preview"):
            power_query_tom.update_m_partition(
                65064, "Local Model", "Query", "Query Partition",
                "stale expression", "let Source = 2 in Source",
            )
        self.assertEqual(self.partition.Source.Expression, "let Source = 1 in Source")
        self.assertEqual(self.model.save_count, 0)

    def test_save_failure_restores_in_memory_expression(self):
        self.model.fail_save = True
        with self.assertRaisesRegex(RuntimeError, "save rejected"):
            power_query_tom.update_m_partition(
                65064, "Local Model", "Query", "Query Partition",
                "let Source = 1 in Source", "let Source = 2 in Source",
            )
        self.assertEqual(self.partition.Source.Expression, "let Source = 1 in Source")
        self.assertEqual(self.model.save_count, 1)


class PowerQueryLiveToolTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(server.os.environ, {"PBI_REMOTE_ONLY": "0"}))
        self.connection = Mock()
        self.connection_context = self.enterContext(patch.object(
            server, "_get_connection",
            return_value=(self.connection, 65064, "Local Model", "QA", False),
        ))
        self.read_partitions = self.enterContext(patch.object(
            power_query_tom, "read_m_partitions",
            return_value=[{
                "partition_name": "Query Partition",
                "expression": "let Source = 1 in Source",
            }],
        ))
        self.update_partition = self.enterContext(patch.object(
            power_query_tom, "update_m_partition",
            return_value="let Source = 2 in Source",
        ))
        self.base = {
            "table_name": "Query",
            "partition_name": "Query Partition",
            "new_code": "let Source = 2 in Source",
        }

    def test_read_returns_complete_partition_expression_from_local_model(self):
        result = server.handle_tool_call("read_power_query_partition", {"table_name": "Query"})
        payload = json.loads(result)
        self.assertEqual(payload["partitions"][0]["expression"], "let Source = 1 in Source")
        self.connection_context.assert_called_once_with(None, mode="local")
        self.connection.Close.assert_called_once()

    def test_update_previews_full_diff_without_saving(self):
        result = server.handle_tool_call("update_power_query", self.base)
        preview = json.loads(result)
        self.assertFalse(preview["applied"])
        self.assertIn("Source = 1", preview["before"])
        self.assertIn("Source = 2", preview["after"])
        self.assertIn("-let Source = 1", preview["diff"])
        self.assertIn("+let Source = 2", preview["diff"])
        self.assertFalse(self.update_partition.called)
        self.assertIn("No refresh or PBIX disk save", preview["message"])

    def test_apply_requires_matching_preview_hash_and_saves_local_model(self):
        preview = json.loads(server.handle_tool_call("update_power_query", self.base))
        self.update_partition.return_value = self.base["new_code"]
        result = server.handle_tool_call("update_power_query", {
            **self.base, "apply": True, "expected_sha256": preview["sha256"],
        })
        payload = json.loads(result)
        self.assertTrue(payload["applied"])
        self.assertTrue(payload["verified"])
        self.assertEqual(self.update_partition.call_args.args,
                         (65064, "Local Model", "Query", "Query Partition",
                          "let Source = 1 in Source", "let Source = 2 in Source"))

    def test_apply_rejects_stale_or_different_preview(self):
        result = server.handle_tool_call("update_power_query", {
            **self.base, "apply": True, "expected_sha256": "stale",
        })
        self.assertIsInstance(result, server.ToolFailure)
        self.assertIn("preview is stale", result.text)
        self.assertFalse(self.update_partition.called)

    def test_apply_rejects_changed_code_even_if_preview_hash_is_reused(self):
        preview = json.loads(server.handle_tool_call("update_power_query", self.base))
        result = server.handle_tool_call("update_power_query", {
            **self.base, "new_code": "let Source = 3 in Source",
            "apply": True, "expected_sha256": preview["sha256"],
        })
        self.assertIsInstance(result, server.ToolFailure)
        self.assertFalse(self.update_partition.called)

    def test_legacy_file_path_write_is_rejected(self):
        result = server.handle_tool_call("update_power_query", {
            "pbix_path": "report.pbix",
            "table_name": "Query",
            "new_code": "let Source = 2 in Source",
        })
        self.assertIsInstance(result, server.ToolFailure)
        with self.assertRaisesRegex(NotImplementedError, "Direct PBIX DataMashup edits are disabled"):
            power_query.update_m_code("report.pbix", "let Source = 2 in Source")


class FendiProfileLauncherTests(unittest.TestCase):
    def test_dev_launcher_clears_inherited_default_model(self):
        config_data = {
            "mcpServers": {
                "fendi-prod": {"env": {
                    "PBI_XMLA_SERVER": "prod-server",
                    "PBI_XMLA_DATABASE": "fixed-prod-model",
                    "PBI_USERNAME": "test-user",
                    "PBI_PASSWORD": "test-password",
                }},
                "fendi-dev": {"env": {"PBI_XMLA_SERVER": "dev-workspace"}},
            },
        }
        snapshot = {}
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / "mcp.json"
            config.write_text(json.dumps(config_data), encoding="utf-8")
            with patch.object(sys, "argv", ["launch_fendi_mcp.py", str(config), "fendi-dev"]), \
                    patch.dict(server.os.environ, {"PBI_XMLA_DATABASE": "stale-prod-model"}), \
                    patch.object(server, "main", side_effect=lambda: snapshot.update(server.os.environ)):
                launch_fendi_mcp.main()

        self.assertNotIn("PBI_XMLA_DATABASE", snapshot)
        self.assertEqual(snapshot["PBI_XMLA_SERVER"], "dev-workspace")
        self.assertEqual(snapshot["PBI_SELECT_MODEL"], "1")
        self.assertEqual(snapshot["PBI_REMOTE_ONLY"], "1")
        self.assertEqual(snapshot["PBI_PASSWORD"], "test-password")

    def test_dev_launcher_requires_profile_workspace_not_inherited_server(self):
        config_data = {
            "mcpServers": {
                "fendi-prod": {"env": {
                    "PBI_XMLA_SERVER": "prod-server",
                    "PBI_XMLA_DATABASE": "fixed-prod-model",
                }},
                "fendi-dev": {"env": {}},
            },
        }
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / "mcp.json"
            config.write_text(json.dumps(config_data), encoding="utf-8")
            with patch.object(sys, "argv", ["launch_fendi_mcp.py", str(config), "fendi-dev"]), \
                    patch.dict(server.os.environ, {"PBI_XMLA_SERVER": "inherited-prod-server"}):
                with patch.object(server, "main") as run_server, self.assertRaises(SystemExit) as error:
                    launch_fendi_mcp.main()
                self.assertEqual(error.exception.code, 2)
                run_server.assert_not_called()


class LocalBimProfileTests(unittest.TestCase):
    def setUp(self):
        self.directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.path = self.directory / "model.bim"
        self.document = {
            "name": "BIM test",
            "compatibilityLevel": 1601,
            "model": {
                "tables": [
                    {"name": "Sales", "columns": [{"name": "Amount"}, {"name": "DateKey"}],
                     "partitions": [
                         {"name": "Sales M", "dataView": "full",
                          "source": {"type": "m", "expression": ["let", "    Source = #table({}, {})", "in", "    Source"]}},
                         {"name": "Sales Calculated", "mode": "import",
                          "source": {"type": "calculated", "expression": "DATATABLE(\"Amount\", INTEGER, {{1}})"}},
                         {"name": "Sales Incremental", "mode": "import",
                          "source": {"type": "policyRange", "start": "2024-01-01", "end": "2024-12-31",
                                     "granularity": "month"}},
                     ],
                     "measures": [{"name": "Revenue", "expression": ["SUM(Sales[Amount])", "+ 1"]}]},
                    {"name": "Dates", "columns": [{"name": "Key"}]},
                ],
                "relationships": [{"name": "date", "fromTable": "Sales", "fromColumn": "DateKey",
                                   "toTable": "Dates", "toColumn": "Key"}],
                "expressions": [{"name": "SharedQuery", "kind": "m", "expression": "let Source = #table({}, {}) in Source"},
                                {"name": "SharedParameter", "kind": "m", "expression": "let Source = 1 in Source"}],
                "annotations": [{"name": "other", "value": "retain"}],
            },
        }
        self.path.write_bytes((json.dumps(self.document, indent=2).replace("\n", "\r\n") + "\r\n").encode("utf-8-sig"))
        self.target = {"bim_path": str(self.path), "table_name": "Sales", "measure_name": "Revenue"}

    def call(self, tool, **arguments):
        result = server._handle_bim_tool(tool, arguments)
        self.assertIsInstance(result, str, result)
        return json.loads(result)

    def test_profile_only_routes_bim_tools_even_with_remote_settings(self):
        requests = [
            {"id": 1, "method": "initialize"},
            {"id": 2, "method": "tools/list"},
            {"id": 3, "method": "tools/call", "params": {"name": "bim_read_model", "arguments": self.target}},
            {"id": 4, "method": "tools/call", "params": {"name": "run_dax", "arguments": {}}},
            server.EOF,
        ]
        with patch.dict(server.os.environ, {"PBI_REMOTE_ONLY": "1", "PBI_SELECT_MODEL": "1"}), \
                patch.object(server, "read_message", side_effect=requests), \
                patch.object(server, "send_message") as send, \
                patch.object(server, "handle_tool_call") as live_handler:
            server.main(bim_local=True)
            live_handler.assert_not_called()
            self.assertFalse(any(tool["name"].startswith("bim_") for tool in server._available_tools()))

        messages = [call.args[0] for call in send.call_args_list]
        self.assertEqual(messages[0]["result"]["serverInfo"]["name"], "pbi-bim-local")
        self.assertEqual({tool["name"] for tool in messages[1]["result"]["tools"]}, {
            "bim_read_model", "bim_validate_structure", "bim_edit_measure", "bim_edit_partition",
            "bim_edit_expression", "bim_create_table",
        })
        self.assertEqual(json.loads(messages[2]["result"]["content"][0]["text"])["measure"]["expression"],
                         "SUM(Sales[Amount])\n+ 1")
        self.assertEqual(messages[3]["error"]["code"], -32602)

    def test_structure_rejects_missing_column_and_duplicate_json_properties(self):
        result = self.call("bim_validate_structure", bim_path=str(self.path))
        self.assertTrue(result["valid"])
        self.document["model"]["relationships"][0]["toColumn"] = "Missing"
        self.path.write_text(json.dumps(self.document), encoding="utf-8")
        invalid = server._handle_bim_tool("bim_validate_structure", {"bim_path": str(self.path)})
        self.assertIsInstance(invalid, server.ToolFailure)
        self.assertIn("invalid to column reference", invalid.text)
        self.path.write_text('{"model":{"tables":[],"tables":[]}}', encoding="utf-8")
        invalid = server._handle_bim_tool("bim_validate_structure", {"bim_path": str(self.path)})
        self.assertIsInstance(invalid, server.ToolFailure)
        self.assertIn("Duplicate BIM JSON property", invalid.text)

    def test_preview_apply_and_repeat_save_preserve_contents_and_backups(self):
        original = self.path.read_bytes()
        expression = 'SUM(Sales[Amount])\n+ 2 // comment with an unmatched ('
        preview = self.call("bim_edit_measure", **self.target, expression=expression)
        self.assertFalse(preview["applied"])
        self.assertEqual(preview["after"], expression)
        self.assertEqual(self.path.read_bytes(), original)
        self.assertEqual(list(self.directory.iterdir()), [self.path])

        saved = self.call("bim_edit_measure", **self.target, expression=expression, apply=True,
                          expected_sha256=preview["sha256"])
        self.assertTrue(saved["applied"])
        self.assertEqual(Path(saved["backup_path"]).read_bytes(), original)
        self.document["model"]["tables"][0]["measures"][0]["expression"] = expression.split("\n")
        after = self.path.read_bytes()
        self.assertEqual(json.loads(after.decode("utf-8-sig")), self.document)
        self.assertTrue(after.startswith(b"\xef\xbb\xbf"))
        self.assertIn(b"\r\n", after)

        later = self.call("bim_edit_measure", **self.target, expression='LEN("quoted )")', apply=True,
                          expected_sha256=saved["sha256"])
        self.assertNotEqual(saved["backup_path"], later["backup_path"])
        self.assertEqual(Path(saved["backup_path"]).read_bytes(), original)
        self.assertEqual(Path(later["backup_path"]).read_bytes(), after)

    def test_rejects_invalid_dax_and_stale_preview_without_writing(self):
        preview = self.call("bim_edit_measure", **self.target, expression="1")
        for expression in ("SUM(Sales[Amount]", "/* comment only */", "1 /* unclosed"):
            with self.subTest(expression=expression):
                result = server._handle_bim_tool("bim_edit_measure", {
                    **self.target, "expression": expression, "apply": True,
                    "expected_sha256": preview["sha256"],
                })
                self.assertIsInstance(result, server.ToolFailure)
                self.assertIn("DAX structure check failed", result.text)
        with self.path.open("ab") as file:
            file.write(b"\r\n")
        changed = self.path.read_bytes()
        result = server._handle_bim_tool("bim_edit_measure", {
            **self.target, "expression": "1", "apply": True, "expected_sha256": preview["sha256"],
        })
        self.assertIsInstance(result, server.ToolFailure)
        self.assertIn("stale", result.text)
        self.assertEqual(self.path.read_bytes(), changed)
        self.assertEqual(list(self.directory.iterdir()), [self.path])

    def test_failed_atomic_replace_keeps_original_and_removes_temp_file(self):
        preview = self.call("bim_edit_measure", **self.target, expression="1")
        original = self.path.read_bytes()
        with patch.object(bim_reader.os, "replace", side_effect=PermissionError("file locked")):
            result = server._handle_bim_tool("bim_edit_measure", {
                **self.target, "expression": "1", "apply": True, "expected_sha256": preview["sha256"],
            })
        self.assertIsInstance(result, server.ToolFailure)
        self.assertIn("file locked", result.text)
        self.assertEqual(self.path.read_bytes(), original)
        self.assertEqual(self.path.with_suffix(".bim.bak").read_bytes(), original)
        self.assertEqual(list(self.directory.glob("*.tmp")), [])

    def test_reads_m_and_calculated_partitions_and_shared_expressions(self):
        table = self.call("bim_read_model", bim_path=str(self.path), table_name="Sales")
        self.assertEqual(table["partitions"][0]["type"], "m")
        self.assertIn("Source", table["partitions"][0]["expression"])
        self.assertEqual(table["partitions"][2]["type"], "policyRange")

        partition = self.call("bim_read_model", bim_path=str(self.path), table_name="Sales",
                              partition_name="Sales Calculated")
        self.assertEqual(partition["partition"]["type"], "calculated")
        self.assertIn("DATATABLE", partition["partition"]["expression"])

        shared = self.call("bim_read_model", bim_path=str(self.path), expression_name="SharedQuery")
        self.assertEqual(shared["expression"]["kind"], "m")
        self.assertIn("#table", shared["expression"]["expression"])

    def test_m_partition_edit_preview_apply_and_rejects_policy_partition(self):
        original = self.path.read_bytes()
        expression = "let\n    Source = #table({}, {{1}})\nin\n    Source"
        arguments = {
            "bim_path": str(self.path), "table_name": "Sales",
            "partition_name": "Sales M", "expression": expression,
        }
        preview = self.call("bim_edit_partition", **arguments)
        self.assertEqual(preview["type"], "m")
        self.assertFalse(preview["applied"])
        self.assertEqual(self.path.read_bytes(), original)

        saved = self.call("bim_edit_partition", **arguments, apply=True, expected_sha256=preview["sha256"])
        self.assertTrue(saved["applied"])
        self.assertEqual(Path(saved["backup_path"]).read_bytes(), original)
        self.assertEqual(bim_reader.BimModel(str(self.path)).get_partition("Sales", "Sales M")["source"]["expression"],
                         expression.split("\n"))

        unsupported = server._handle_bim_tool("bim_edit_partition", {
            **arguments, "partition_name": "Sales Incremental",
        })
        self.assertIsInstance(unsupported, server.ToolFailure)
        self.assertIn("unsupported", unsupported.text)

    def test_calculated_partition_edit_requires_basic_dax_structure(self):
        args = {
            "bim_path": str(self.path), "table_name": "Sales",
            "partition_name": "Sales Calculated", "expression": "DATATABLE(\"Amount\", INTEGER, {{2}})",
        }
        original = self.path.read_bytes()
        preview = self.call("bim_edit_partition", **args)
        self.assertEqual(preview["type"], "calculated")
        invalid = server._handle_bim_tool("bim_edit_partition", {**args, "expression": "DATATABLE("})
        self.assertIsInstance(invalid, server.ToolFailure)
        self.assertIn("DAX structure check failed", invalid.text)
        self.assertEqual(self.path.read_bytes(), original)

    def test_shared_expression_edit_requires_m_kind_and_preserves_string_shape(self):
        original = self.path.read_bytes()
        args = {"bim_path": str(self.path), "expression_name": "SharedQuery",
                "expression": "let Source = #table({}, {{2}}) in Source"}
        preview = self.call("bim_edit_expression", **args)
        self.assertEqual(preview["kind"], "m")
        self.assertFalse(preview["applied"])
        self.assertEqual(self.path.read_bytes(), original)
        saved = self.call("bim_edit_expression", **args, apply=True, expected_sha256=preview["sha256"])
        self.assertTrue(saved["applied"])
        self.assertEqual(bim_reader.BimModel(str(self.path)).get_expressions()[0]["expression"], args["expression"])
        self.assertEqual(Path(saved["backup_path"]).read_bytes(), original)
        self.document["model"]["expressions"][0]["kind"] = "dax"
        self.path.write_text(json.dumps(self.document), encoding="utf-8")
        unsupported = server._handle_bim_tool("bim_edit_expression", args)
        self.assertIsInstance(unsupported, server.ToolFailure)
        self.assertIn("Only shared M expressions", unsupported.text)

    def test_create_m_and_calculated_tables_preview_and_apply(self):
        columns = [{"name": "Amount", "data_type": "double"}, {"name": "Category", "data_type": "string"}]
        base = {"bim_path": str(self.path), "table_name": "New Sales", "partition_name": "New Sales Partition",
                "columns": columns, "partition_type": "m", "expression": "let Source = #table({}, {}) in Source"}
        original = self.path.read_bytes()
        preview = self.call("bim_create_table", **base)
        self.assertFalse(preview["applied"])
        self.assertEqual(len(preview["columns"]), 2)
        self.assertEqual(self.path.read_bytes(), original)
        saved = self.call("bim_create_table", **base, apply=True, expected_sha256=preview["sha256"])
        self.assertTrue(saved["applied"])
        self.assertEqual(Path(saved["backup_path"]).read_bytes(), original)
        loaded = bim_reader.BimModel(str(self.path))
        created = next(table for table in loaded.get_tables() if table["name"] == "New Sales")
        self.assertEqual(created["partitions"][0]["source"]["type"], "m")
        self.assertEqual(created["partitions"][0]["source"]["expression"],
                         ["let Source = #table({}, {}) in Source"])
        calculated = self.call("bim_create_table", **{
            **base, "table_name": "New Calc", "partition_name": "New Calc Partition",
            "partition_type": "calculated", "expression": "DATATABLE(\"Amount\", INTEGER, {{1}})",
        })
        self.assertEqual(calculated["type"], "calculated")

    def test_create_table_rejects_duplicates_and_invalid_columns(self):
        base = {"bim_path": str(self.path), "table_name": "New Sales", "partition_name": "New Part",
                "partition_type": "m", "columns": [{"name": "Amount", "data_type": "double"}],
                "expression": "let Source = #table({}, {}) in Source"}
        for changes, error in (
            ({"table_name": "Sales"}, "already exists"),
            ({"columns": [{"name": "A", "data_type": "double"}, {"name": "a", "data_type": "string"}]}, "Duplicate column"),
            ({"columns": [{"name": "A", "data_type": "not-a-type"}]}, "Unsupported data_type"),
            ({"partition_type": "calculated", "expression": "DATATABLE("}, "DAX structure check failed"),
        ):
            with self.subTest(changes=changes):
                result = server._handle_bim_tool("bim_create_table", {**base, **changes})
                self.assertIsInstance(result, server.ToolFailure)
                self.assertIn(error, result.text)
                self.assertNotIn("New Sales", {table["name"] for table in bim_reader.BimModel(str(self.path)).get_tables()})


class McpAuthenticationTests(unittest.TestCase):
    def setUp(self):
        self.app = Mock()
        self.app.initiate_device_flow.return_value = {
            "verification_uri": "https://example.invalid/login", "user_code": "TEST",
        }
        self.app.acquire_token_by_device_flow.return_value = {"access_token": "test-token"}
        self.msal = Mock()
        self.msal.PublicClientApplication.return_value = self.app
        self.enterContext(patch.dict(sys.modules, {"msal": self.msal}))
        self.enterContext(patch.dict(ssas_client.os.environ, {
            "PBI_USERNAME": "", "PBI_PASSWORD": "",
        }))
        self.enterContext(patch.object(sys, "stdin", io.StringIO()))
        self.enterContext(patch.object(ssas_client, "_get_cached_token", return_value=None))
        self.save = self.enterContext(patch.object(ssas_client, "_save_token"))

    def test_missing_credentials_never_start_device_polling_in_stdio(self):
        with self.assertRaisesRegex(RuntimeError, "interactive"):
            ssas_client.acquire_token("powerbi://api.powerbi.cn/")
        self.app.initiate_device_flow.assert_not_called()
        self.app.acquire_token_by_device_flow.assert_not_called()

    def test_failed_password_never_falls_back_to_device_polling_in_stdio(self):
        self.app.acquire_token_by_username_password.return_value = {
            "error": "interaction_required",
        }
        with self.assertRaisesRegex(RuntimeError, "interaction_required"):
            ssas_client.acquire_token("powerbi://api.powerbi.cn/",
                                      username="test-user", password="test-password")
        self.app.initiate_device_flow.assert_not_called()
        self.app.acquire_token_by_device_flow.assert_not_called()

    def test_successful_password_and_cached_auth_are_preserved(self):
        self.app.acquire_token_by_username_password.return_value = {"access_token": "test-token"}
        self.assertEqual(
            ssas_client.acquire_token("powerbi://api.powerbi.cn/",
                                      username="test-user", password="test-password"),
            "test-token",
        )
        with patch.object(ssas_client, "_get_cached_token", return_value={"access_token": "cached"}):
            self.assertEqual(ssas_client.acquire_token("powerbi://api.powerbi.cn/"), "cached")
        self.app.acquire_token_by_username_password.assert_called_once()
        self.app.initiate_device_flow.assert_not_called()

    def test_interactive_login_prompts_use_stderr(self):
        self.app.initiate_device_flow.return_value = {
            "verification_uri": "https://example.invalid/login", "user_code": "TEST",
        }
        self.app.acquire_token_by_device_flow.return_value = {"access_token": "test-token"}
        output, errors = io.StringIO(), io.StringIO()
        with patch.object(sys.stdin, "isatty", return_value=True), \
                patch.object(sys, "stdout", output), patch.object(sys, "stderr", errors):
            self.assertEqual(ssas_client.acquire_token("powerbi://api.powerbi.cn/"), "test-token")
        self.assertEqual(output.getvalue(), "")
        self.assertIn("TEST", errors.getvalue())


if __name__ == "__main__":
    unittest.main()
