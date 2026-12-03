"""Offline historical transcript replay fixtures."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from tools import historical_replay as replay
from api_coder import historical_search_excerpts


def response(kind, call_id, **fields):
    return {"type": "response_item", "payload": {"type": kind, "call_id": call_id, **fields}}


def completed(event_id, results):
    return {"type": "item.completed", "item": {
        "type": "web_search", "id": event_id, "action": {"type": "search", "query": "fixture"},
        "results": results,
    }}


def write_events(path, *events):
    path.write_bytes(b"".join(json.dumps(event, ensure_ascii=True).encode() + b"\n" for event in events))


class HistoricalReplayTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.task = self.root / "frozen"
        self.task.mkdir()
        (self.task / "task_contract.json").write_text('{"task_id":"fixture"}')
        (self.task / "route_decision.json").write_text('{"selected_route":"online_agent"}')
        (self.task / "research_report.md").write_text("Original report bytes.\n")
        self.transcript = self.root / "supplied.jsonl"
        self.prior = self.root / "prior-request.json"
        self.receipt = self.root / "replay.json"

    def write_receipt(self, receipt):
        self.receipt.write_text(json.dumps(receipt, ensure_ascii=True))

    def test_cli_writes_only_new_receipt_and_replays_original_request(self):
        write_events(self.transcript, completed("observed", [
            {"ref_id": "ref-1", "url": "https://EXAMPLE.test/source#title", "title": "Title",
             "snippet": "Previously delivered passage.",
             "description": " New literal passage.\u2028 "},
            {"ref_id": "ref-2", "title": "Title only"},
        ]))
        self.prior.write_text(json.dumps({
            "system": " New literal passage.\u2028 ",
            "input": {"archived_evidence": [{"archived_text": "Previously delivered passage."}]},
        }))
        original = {path.name: path.read_bytes() for path in self.task.iterdir()}
        argv = [sys.executable, str(ROOT / "tools/historical_replay.py"),
                "--task-root", str(self.task), "--transcript", str(self.transcript),
                "--prior-coder-request", str(self.prior), "--output", str(self.receipt)]
        subprocess.run(argv, capture_output=True, check=True)
        if os.name == "posix":
            self.assertEqual(self.receipt.stat().st_mode & 0o077, 0)
        result = replay.load_replay(self.receipt, self.task, transcripts=[self.transcript],
                                    prior_coder_request=self.prior)
        row, metadata = result["results"]
        self.assertEqual(row["source_url"], "https://example.test/source")
        self.assertEqual(row["ref_id"], "ref-1")
        self.assertEqual(row["returned_text"]["description"], " New literal passage.\u2028 ")
        self.assertEqual(row["prior_fields"], {"snippet": "present", "description": "new"})
        self.assertEqual(row["prior_presence"], "new")
        self.assertEqual(metadata["representation"], "search_result_metadata")
        self.assertEqual(metadata["prior_presence"], "unknown")
        self.assertEqual({path.name: path.read_bytes() for path in self.task.iterdir()}, original)
        original_receipt = self.receipt.read_bytes()
        self.assertNotEqual(subprocess.run(argv, capture_output=True).returncode, 0)
        self.assertEqual(self.receipt.read_bytes(), original_receipt)
        inside = self.task / "denied.json"
        self.assertNotEqual(subprocess.run([*argv[:-1], str(inside)], capture_output=True).returncode, 0)
        self.assertFalse(inside.exists())

    def test_delayed_mixed_wrapped_reply_attribution(self):
        write_events(self.transcript,
            response("custom_tool_call", "search-a", name="exec",
                     input="await tools.web__run({search_query: [], open: []}); await tools.other()"),
            response("custom_tool_call", "search-b", name="exec",
                     input="await tools.web__run({search_query: []})"),
            response("custom_tool_call_output", "search-b", output="Script running with cell ID 90\nOutput:\n"),
            response("custom_tool_call_output", "search-a", output=[
                {"type": "input_text", "text": "Script running with cell ID 30\nWall time: 0.1\nOutput:"},
            ]),
            response("function_call", "wait-a", name="wait", arguments='{"cell_id":"30"}'),
            response("function_call_output", "wait-a", output=[
                {"type": "input_text", "text": "Script running with cell ID 30\nOutput:\n"},
                {"type": "input_text", "text": " An intermediate literal. "},
            ]),
            response("function_call", "wait-b", name="functions.wait", arguments='{"cell_id":90}'),
            response("function_call_output", "wait-b", output="A separate search result."),
            response("function_call", "wait-a-again", name="wait", arguments='{"cell_id":"30"}'),
            response("function_call_output", "wait-a-again", output=[
                {"type": "input_text", "text": "Script completed\nWall time: 0.1\nOutput:"},
                {"type": "input_text", "text": "Mixed text names https://example.test/mentioned as a lead.\u2029"},
            ]),
            response("function_call_output", "orphan", output="Unrelated orphan output."),
        )
        receipt = replay.make_replay(self.task, [self.transcript])
        partial, separate, final = receipt["results"]
        self.assertEqual(partial["returned_text"], {"native_return": " An intermediate literal. "})
        self.assertEqual(separate["provenance"]["search_call_id"], "search-b")
        self.assertEqual(final["provenance"]["search_call_id"], "search-a")
        self.assertEqual(final["provenance"]["reply_call_id"], "wait-a-again")
        self.assertEqual(final["provenance"]["reply_line"], 10)
        self.assertEqual(final["provenance"]["web_actions"], ["open", "search_query"])
        self.assertEqual(final["provenance"]["other_tools"], ["other"])
        self.assertTrue(final["provenance"]["mixed_tool_call"])
        self.assertIsNone(final["source_url"])
        self.assertEqual(final["representation"], "historical_tool_return")
        self.assertEqual(final["prior_presence"], "unknown")
        self.assertTrue(final["returned_text"]["native_return"].endswith("\u2029"))
        self.assertEqual(historical_search_excerpts(receipt), [])

    def test_structured_direct_and_inline_transport_result(self):
        write_events(self.transcript,
            response("function_call", "direct", name="web.run", arguments='{"search_query":[{"q":"fixture"}]}'),
            response("function_call_output", "direct", output=[
                {"type": "input_text", "text": json.dumps({"results": [
                    {"url": "https://example.test/a", "snippet": "Exact structured snippet."},
                ]})},
            ]),
            response("custom_tool_call", "wrapper", name="functions.exec",
                     input="await tools.web__run({search_query: []})"),
            response("custom_tool_call_output", "wrapper", output="Script completed\nOutput:\nBody exactly. "),
        )
        receipt = replay.make_replay(self.task, [self.transcript])
        structured, raw = receipt["results"]
        self.assertEqual(structured["source_url"], "https://example.test/a")
        self.assertEqual(structured["result_location"], "output[0].text.results[0]")
        self.assertEqual(raw["returned_text"], {"native_return": "Body exactly. "})
        self.assertIsNone(raw["source_url"])

    def test_delayed_web_only_structured_payload_keeps_explicit_source(self):
        write_events(self.transcript,
            response("custom_tool_call", "origin", name="exec",
                     input="await tools.web__run({search_query: []})"),
            response("custom_tool_call_output", "origin", output="Script running with cell ID 7\r\nOutput:"),
            response("function_call", "wait-reply", name="wait", arguments='{"cell_id":"7"}'),
            response("function_call_output", "wait-reply", output=[{"type": "input_text", "text": json.dumps({
                "results": [{"url": "https://example.test/source", "snippet": "Exact delayed structured text."}],
            })}]),
        )
        receipt = replay.make_replay(self.task, [self.transcript])
        result, = receipt["results"]
        self.assertEqual(result["source_url"], "https://example.test/source")
        self.assertEqual(result["provenance"]["search_call_id"], "origin")
        self.assertEqual(result["provenance"]["reply_call_id"], "wait-reply")
        (_, admitted), = historical_search_excerpts(receipt)
        self.assertEqual(admitted["archived_text"], "Exact delayed structured text.")
        self.assertEqual(admitted["source_url"], result["source_url"])

    def test_call_and_cell_collisions_fail_closed(self):
        write_events(self.transcript,
            response("custom_tool_call", "a", name="exec", input="await tools.web__run({search_query: []})"),
            response("custom_tool_call", "b", name="exec", input="await tools.web__run({search_query: []})"),
            response("custom_tool_call_output", "a", output="Script running with cell ID 30\nOutput:"),
            response("custom_tool_call_output", "b", output="Script running with cell ID 30\nOutput:"),
            response("function_call", "wait-same", name="wait", arguments='{"cell_id":"30"}'),
            response("function_call_output", "wait-same", output="Ambiguous delayed text."),
            response("custom_tool_call", "dup", name="exec", input="await tools.web__run({search_query: []})"),
            response("custom_tool_call", "dup", name="exec", input="await tools.web__run({search_query: []})"),
            response("custom_tool_call_output", "dup", output="Ambiguous immediate text."),
        )
        receipt = replay.make_replay(self.task, [self.transcript])
        self.assertEqual(receipt["transcripts"][0]["ambiguous_call_ids"], 1)
        self.assertEqual(receipt["transcripts"][0]["ambiguous_cell_ids"], 1)
        self.assertEqual(receipt["results"], [])

    def test_strict_replay_rejects_changed_inputs_or_receipt(self):
        original = completed("two", [{"snippet": "Exact text."}])
        write_events(self.transcript, original)
        self.prior.write_text('{"input":"Prior literal."}')
        receipt = replay.make_replay(self.task, [self.transcript], self.prior)
        self.write_receipt(receipt)
        self.assertEqual(replay.load_replay(self.receipt, self.task, transcripts=[self.transcript],
                                           prior_coder_request=self.prior), receipt)
        with self.assertRaisesRegex(ValueError, "differs"):
            replay.load_replay(self.receipt, self.task, transcripts=[self.transcript])
        self.prior.write_text('{"input":"Edited prior input."}')
        with self.assertRaisesRegex(ValueError, "differs"):
            replay.load_replay(self.receipt, self.task, transcripts=[self.transcript], prior_coder_request=self.prior)
        self.prior.write_text('{"input":"Prior literal."}')
        write_events(self.transcript, completed("two", [{"snippet": "Edited transcript."}]))
        with self.assertRaisesRegex(ValueError, "differs"):
            replay.load_replay(self.receipt, self.task, transcripts=[self.transcript], prior_coder_request=self.prior)
        write_events(self.transcript, original)
        receipt["results"][0]["returned_text"]["snippet"] = "Edited receipt."
        receipt.pop("receipt_id")
        receipt["receipt_id"] = replay._sha(replay._json_bytes(receipt))
        self.write_receipt(receipt)
        with self.assertRaisesRegex(ValueError, "differs"):
            replay.load_replay(self.receipt, self.task, transcripts=[self.transcript], prior_coder_request=self.prior)
        (self.task / "task_contract.json").write_text('{"task_id":"different"}')
        with self.assertRaisesRegex(ValueError, "binding"):
            replay.load_replay(self.receipt, self.task)

    def test_rejects_limits_and_missing_prior_input(self):
        write_events(self.transcript, completed("large", [{"snippet": "a" * 200}]))
        for constant in ("MAX_RECORD_BYTES", "MAX_RECEIPT_BYTES", "MAX_INPUT_BYTES"):
            with self.subTest(constant=constant), mock.patch.object(replay, constant, 100):
                with self.assertRaisesRegex(ValueError, "byte limit"):
                    replay.make_replay(self.task, [self.transcript])
        with self.assertRaisesRegex(ValueError, "distinct"):
            replay.make_replay(self.task, [self.transcript, self.transcript])
        self.prior.write_text('{"input_character_count":23}')
        with self.assertRaisesRegex(ValueError, "actual input"):
            replay.make_replay(self.task, [self.transcript], self.prior)


if __name__ == "__main__":
    unittest.main()
