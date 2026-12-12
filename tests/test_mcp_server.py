from __future__ import annotations

import asyncio
import json
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from mcp import Client, MCPError, StdioServerParameters

from test_mcp_data import publish_snapshot
from wazzup.mcp_data import MAX_RESULT_BYTES, ArtifactReader
from wazzup.mcp_server import create_server

ROOT = Path(__file__).resolve().parents[1]
TOOLS = {"list_briefings", "get_briefing", "search_articles", "get_article", "get_source_status", "get_transparency_report"}
RESOURCES = {"wazzup://briefings/latest", "wazzup://manifest", "wazzup://sources/status", "wazzup://transparency/latest"}


class ServerTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = publish_snapshot(Path(self.temp.name))
        self.reader = ArtifactReader(data_dir=self.root)

    async def exercise_client(self, client: Client) -> None:
        tools = (await client.list_tools()).tools
        self.assertEqual(TOOLS, {tool.name for tool in tools})
        for tool in tools:
            schema = tool.model_dump(by_alias=True)
            self.assertTrue(schema["annotations"]["readOnlyHint"])
            self.assertTrue(schema["annotations"]["idempotentHint"])
            self.assertFalse(schema["annotations"]["destructiveHint"])
            self.assertEqual("object", schema["inputSchema"]["type"])
            self.assertIn("data", schema["outputSchema"]["properties"])
        cases = {
            "list_briefings": {},
            "get_briefing": {},
            "search_articles": {"query": "release"},
            "get_article": {"article_id": "related-a"},
            "get_source_status": {"source_id": "source-a"},
            "get_transparency_report": {},
        }
        for name, arguments in cases.items():
            with self.subTest(tool=name):
                result = await client.call_tool(name, arguments)
                self.assertFalse(result.is_error, result.content)
                self.assertIn("data", result.structured_content)
                self.assertIn("manifestGeneration", result.structured_content["provenance"])
                self.assertEqual(result.structured_content, json.loads(result.content[0].text))
                self.assertLessEqual(len(result.model_dump_json(by_alias=True).encode()), MAX_RESULT_BYTES)
        resources = (await client.list_resources()).resources
        self.assertEqual(RESOURCES, {str(resource.uri) for resource in resources})
        for uri in RESOURCES:
            result = await client.read_resource(uri)
            data = json.loads(result.contents[0].text)
            self.assertIn("data", data)
            self.assertIn("provenance", data)

    async def test_protocol_contract_current_and_legacy_in_memory(self) -> None:
        for mode in ("auto", "legacy"):
            with self.subTest(mode=mode), patch("wazzup.mcp_data.build_opener", side_effect=AssertionError("Unexpected network")):
                async with Client(create_server(self.reader), mode=mode) as client:
                    await self.exercise_client(client)

    async def test_errors_are_not_success_shaped_results(self) -> None:
        async with Client(create_server(self.reader)) as client:
            for name, args in (
                ("get_briefing", {"ref": "evening"}),
                ("get_article", {"article_id": "missing"}),
                ("search_articles", {"limit": 101}),
                ("list_briefings", {"kind": "invented"}),
            ):
                with self.subTest(name=name, args=args):
                    result = await client.call_tool(name, args)
                    self.assertTrue(result.is_error)
                    self.assertIsNone(result.structured_content)
            (self.root / "sources/status.json").unlink()
            with self.assertRaises(MCPError):
                await client.read_resource("wazzup://sources/status")

    async def test_operation_deadline_returns_an_explicit_tool_error(self) -> None:
        released = threading.Event()

        def delayed(*args, **kwargs):
            released.wait(2)

        try:
            with patch.object(self.reader, "query", side_effect=delayed), patch("wazzup.mcp_server.OPERATION_SECONDS", 0.02):
                async with Client(create_server(self.reader)) as client:
                    result = await client.call_tool("get_briefing")
                    self.assertTrue(result.is_error)
                    self.assertIn("deadline", result.content[0].text)
        finally:
            released.set()

    async def test_hidden_stdio_subprocess_current_and_legacy(self) -> None:
        parameters = StdioServerParameters(
            command=sys.executable,
            args=["-m", "wazzup.mcp_server", "--data-dir", str(self.root)],
            env={"PYTHONPATH": str(ROOT / "src"), "AI_PROVIDER": "must-not-be-loaded"},
            cwd=str(ROOT),
        )
        for mode in ("auto", "legacy"):
            with self.subTest(mode=mode):
                async with asyncio.timeout(30):
                    async with Client(parameters, mode=mode) as client:
                        await self.exercise_client(client)

    def test_import_has_no_pipeline_or_ai_side_effects(self) -> None:
        script = (
            "import sys; from wazzup.mcp_server import create_server; create_server(); "
            "assert not {'wazzup.ai', 'wazzup.pipeline', 'wazzup.feeds', 'wazzup.model_policy'} & sys.modules.keys()"
        )
        result = self.run_python(["-c", script])
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertEqual("", result.stdout)

    def test_cli_rejects_bad_source_configuration_before_serving(self) -> None:
        for args in (["--base-url", "http://example.com/"],
                     ["--data-dir", str(self.root / "missing")],
                     ["--data-dir", str(self.root), "--base-url", "https://example.com/"]):
            with self.subTest(args=args):
                result = self.run_python(["-m", "wazzup.mcp_server", *args])
                self.assertEqual(2, result.returncode)
                self.assertEqual("", result.stdout)
                self.assertIn("error:", result.stderr)

    def run_python(self, args: list[str]) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, *args], cwd=ROOT, capture_output=True, text=True, timeout=30,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )


if __name__ == "__main__":
    unittest.main()
