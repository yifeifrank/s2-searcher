"""Offline acceptance, audit, and legacy compatibility regressions."""

import asyncio
import contextlib
import copy
import io
import json
from unittest import mock

from test_core_regressions import CoreFixture, ROOT
from test_native_search_returns import search_event

import batch
import validate
from router import route_contract
from tools import research_tools
from tools import task_integrity as integrity


class ValidationPolicyTests(CoreFixture):
    def setUp(self):
        super().setUp()
        stream = contextlib.redirect_stdout(io.StringIO())
        stream.__enter__()
        self.addCleanup(stream.__exit__, None, None, None)

    def test_format_acceptance_survives_a_separate_failed_provider_audit(self):
        self.assertEqual(self.contract["validation_policy"], "format")
        self.prepare()
        (self.task / "research_report.md").write_text("Result and an unresolved source gap.")
        (self.task / "evidence.ndjson").write_text("{invalid archive\n")
        with mock.patch.object(validate, "prepare_identity", side_effect=AssertionError("unexpected source rescan")):
            validate.research_check(self.task)
        with self.assertRaises(SystemExit):
            validate.research_check(self.task, audit=True)
        validate.research_check(self.task)

    def test_format_structured_gate_checks_output_codebook(self):
        self.contract["routing"]["deliverable"] = "structured"
        self.decision = route_contract(self.contract, self.framework)
        self.prepare()
        codebook = json.loads((ROOT / "inputs/codebook.json").read_text())
        report = {
            "task_id": self.contract["task_id"], "status": "complete", "summary": "Fixture",
            "execution_route": "local_agent", "final_output": dict.fromkeys(codebook),
            "open_gaps": [], "evidence_file": "evidence.ndjson",
        }
        output = self.task / "output/final_report.json"
        output.write_text(json.dumps(report))
        validate.task_check(self.task)
        report["final_output"] = {}
        output.write_text(json.dumps(report))
        with self.assertRaises(SystemExit):
            validate.task_check(self.task)

    def test_new_strict_provider_audits_a_gap_without_extra_calls(self):
        self.contract["validation_policy"] = "strict"
        self.contract["routing"]["requested_route"] = "online_agent"
        self.decision = route_contract(self.contract, self.framework)
        self.prepare()
        (self.task / "research_report.md").write_text("The source gap remains unresolved.")
        worklog = {
            "contract_version": validate.ONLINE_WORKLOG_VERSION, "status": "complete",
            "subject": "Example", "task_id": self.contract["task_id"], "objective": "Find a source",
            "todo": [{"id": "T01", "category": "source", "objective": "Retrieve source",
                      "status": "blocked", "attempts": 1, "evidence_refs": [], "notes": "Unavailable"}],
            "search_iterations": [], "search_call_count": 0, "open_gaps": ["Source unavailable"],
            "frozen_pages": [], "frozen_page_count": 0, "evidence_count": 0, "completed_at": "2026-11-06",
        }
        (self.task / "searcher_worklog.json").write_text(json.dumps(worklog))
        validate.research_check(self.task)

    def test_worklog_tolerance_preserves_legacy_and_terminal_checks(self):
        self.prepare()
        todo = {"id": "T01", "category": "source", "objective": "Verify", "status": "completed",
                "attempts": 4, "evidence_refs": [], "notes": ""}
        worklog = {
            "contract_version": validate.ONLINE_WORKLOG_VERSION, "status": "completed",
            "subject": "Example", "task_id": self.contract["task_id"], "objective": "Verify",
            "todo": [todo], "search_iterations": [], "search_call_count": 0, "open_gaps": [],
            "frozen_pages": [], "frozen_page_count": 0, "evidence_count": 0, "completed_at": "2026-11-06",
        }

        def errors(*, legacy=False):
            check = validate.Validation()
            validate.audit_online_worklog(self.task, worklog, check, legacy=legacy)
            return check.errors

        self.assertEqual(errors(), [])
        legacy_errors = errors(legacy=True)
        for message in ("not complete", "not terminal", "exceeds three attempts"):
            self.assertTrue(any(message in error for error in legacy_errors))
        todo["status"] = "in_progress"
        self.assertTrue(any("not terminal" in error for error in errors()))
        todo["status"] = "blocked"
        self.assertTrue(any("open_gaps" in error for error in errors()))
        worklog["open_gaps"] = ["Unavailable"]
        self.assertEqual(errors(), [])
        for value in (-1, 1.5, True):
            with self.subTest(attempts=value):
                todo["attempts"] = value
                self.assertTrue(errors())

    def test_native_format_rejects_tampered_returned_results(self):
        self.contract["routing"]["requested_route"] = "online_agent"
        self.decision = route_contract(self.contract, self.framework)
        batch.apply_runtime_search_mode(self.decision, "codex", "native")
        self.prepare()
        url = "https://example.test/source"
        (self.task / "research_report.md").write_text(f"Possible lead from {url}")
        (self.task / "searcher_worklog.json").write_text(json.dumps({"task_id": self.contract["task_id"]}))
        attempts = self.task / "session.attempt-1.log"
        attempts.write_bytes(search_event("web", results=[{"url": url, "snippet": "Observed source text"}]))
        asyncio.run(batch.finalize_codex_native_archive(
            self.task, [attempts], "metadata", "fixture", 1,
            batch.NativeSnapshotCoordinator(), batch.ProcessRegistry(),
        ))
        validate.research_check(self.task)
        receipt = self.task / "cache/native_searches.ndjson"
        rows = [json.loads(line) for line in receipt.read_text().splitlines()]
        rows[0]["returned_results"][0]["returned_text"]["snippet"] = "Changed source text"
        batch.write_ndjson(receipt, rows)
        with self.assertRaises(SystemExit):
            validate.research_check(self.task)

    def test_legacy_identity_and_seal_keep_scope_on_resume(self):
        old_contract = copy.deepcopy(self.contract)
        del old_contract["validation_policy"]
        batch.setup_task(self.task, old_contract, self.decision)
        _, identity = integrity.prepare_identity(old_contract, self.decision, ROOT, self.task,
                                                  version=integrity.LEGACY_INPUT_VERSION)
        identity_path = self.task / "input_identity.json"
        identity_path.write_text(json.dumps(identity))
        diagnostic = self.task / "session.log"
        diagnostic.write_text("legacy diagnostic")
        seal = {"version": integrity.LEGACY_COMPLETION_VERSION,
                "files": integrity.completion_files(self.task, legacy=True)}
        (self.task / "completion_manifest.json").write_text(json.dumps(seal))
        before = identity_path.read_bytes()
        self.assertTrue(batch.setup_task(self.task, self.contract, self.decision, resume=True))
        self.assertEqual(identity_path.read_bytes(), before)
        integrity.verify_completion(self.task)
        diagnostic.write_text("changed diagnostic")
        with self.assertRaisesRegex(ValueError, "differ"):
            integrity.verify_completion(self.task)

    def test_scoped_seal_ignores_diagnostics_and_checks_deliverables(self):
        self.prepare()
        diagnostic = self.task / "session.log"
        diagnostic.write_text("original diagnostic")
        integrity.seal_completion(self.task)
        diagnostic.write_text("changed diagnostic")
        (self.task / "notes.md").write_text("Updated operator note")
        integrity.verify_completion(self.task)
        (self.task / "research_report.md").write_text("Changed accepted result")
        with self.assertRaisesRegex(ValueError, "differ"):
            integrity.verify_completion(self.task)

    def test_resume_keeps_the_original_generated_policy(self):
        self.prepare()
        old = (self.task / "task_contract.json").read_bytes()
        new_default = {**self.framework, "validation_policy": "strict"}
        row = self.contract["metadata"]["manifest_row"]
        resumed = batch.contract_from_row(row, 0, new_default)
        self.assertEqual(resumed["validation_policy"], "strict")
        self.assertTrue(batch.setup_task(self.task, resumed, self.decision, resume=True))
        self.assertEqual((self.task / "task_contract.json").read_bytes(), old)
        explicit = batch.contract_from_row({**row, "validation_policy": "strict"}, 0, self.framework)
        with self.assertRaisesRegex(ValueError, "Resume refused"):
            batch.setup_task(self.task, explicit, self.decision, resume=True)

    def test_scoped_identity_pins_the_selected_workflow(self):
        framework = self.root / "framework"
        framework.mkdir()
        decision = {**self.decision, "workflow_prompt": "selected.md"}
        contract = copy.deepcopy(self.contract)
        for field in ("instructions_path", "codebook_path", "output_schema_path"):
            contract[field] = str(ROOT / contract[field])
        workflow = framework / "selected.md"
        workflow.write_text("Original selected workflow")
        helper = framework / "worker.py"
        helper.write_text("Original helper")
        _, first = integrity.prepare_identity(contract, decision, framework, self.task)
        helper.write_text("Edited helper")
        self.assertEqual(integrity.prepare_identity(contract, decision, framework, self.task)[1], first)
        workflow.write_text("Edited selected workflow")
        self.assertNotEqual(integrity.prepare_identity(contract, decision, framework, self.task)[1], first)

    def test_historical_replay_verifies_sealed_archive_without_live_sources(self):
        self.prepare()
        paths = self.paths()
        record = research_tools.store_cache(paths, "https://example.test/old", "Observed fixture.\n", "fixture")
        citation = research_tools.validate_archive_citation(paths, {
            "cache_key": record["cache_key"], "start_line": 1, "end_line": 1,
        })
        citation["archived_at"] = "2026-11-06"
        research_tools.append_ndjson(paths.evidence_file, citation)
        with self.assertRaises(SystemExit):
            validate.research_check(self.task, historical_replay=True)
        seal = {"version": integrity.LEGACY_COMPLETION_VERSION,
                "files": integrity.completion_files(self.task, legacy=True)}
        (self.task / "completion_manifest.json").write_text(json.dumps(seal))
        self.source.unlink()
        validate.research_check(self.task, historical_replay=True)
        with self.assertRaises(SystemExit):
            validate.research_check(self.task, audit=True)
        paths.evidence_file.write_text("")
        with self.assertRaises(SystemExit):
            validate.research_check(self.task, historical_replay=True)
