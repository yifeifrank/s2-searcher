"""Run real subprocesses/validators with a synthetic worker; never call models."""
from __future__ import annotations

import argparse
import asyncio
import contextlib
import copy
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SKILL = ROOT.parents[1]
sys.path.insert(0, str(ROOT))
import batch
from tools.task_integrity import verify_completion


class LifecycleTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.workspace = self.root / "workspace"
        result = subprocess.run([sys.executable, str(SKILL / "scripts/create_workspace.py"),
                                 "--target", str(self.workspace), "--codebook", str(ROOT / "inputs/codebook.json")],
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.framework = json.loads((self.workspace / "framework.json").read_text())
        self.source = self.workspace / "inputs/documents/example.txt"
        self.tasks = self.workspace / "tasks/fixture"
        self.row = {"task_id": "example", "objective": "Summarize synthetic local evidence",
                    "route": "local_agent", "documents": "inputs/documents/example.txt"}
        self.args = argparse.Namespace(runtime="codex", model="synthetic", coder_mode=None,
            resume=False, dry_run=False, retries=0, ignore_user_config=False, unsafe_unattended=False,
            child_agent_audit="enforce", session_timeout_sec=0, direct_api_timeout_sec=30,
            coder_api_timeout_sec=30, codex_search_mode="provider", native_archive_mode="metadata",
            native_retriever_backend="jina", native_retrieval_timeout_sec=30)
        self.commands = []
        self.research_efforts = []

    def run_row(self, mode="success", row=None):
        selected_row = row or self.row

        def command(model, task_root, session_ref="", *args, **kwargs):
            self.commands.append((model, session_ref))
            self.research_efforts.append(kwargs.get("research_effort"))
            return [sys.executable, str(ROOT / "tests/fixtures/fake_worker.py"),
                    str(task_root), str(self.workspace), mode]

        def api_command(task_root, coder=False):
            self.commands.append(("coder" if coder else "direct", ""))
            return [sys.executable, str(ROOT / "tests/fixtures/fake_worker.py"),
                    str(task_root), str(self.workspace), "coder" if coder else "success"]

        async def exercise():
            progress = batch.Progress(self.tasks, [selected_row["task_id"]])
            registry = batch.ProcessRegistry()
            control = batch.BatchControl("abort", 1, 0, progress, registry)
            return await batch.run_one(selected_row, 0, self.framework, self.args, self.tasks,
                                       asyncio.Semaphore(1), progress, control, registry)

        with mock.patch.object(batch, "FRAMEWORK_ROOT", self.workspace), \
             mock.patch.object(batch, "codex_command", side_effect=command), \
             mock.patch.object(batch, "api_command", side_effect=api_command), \
             contextlib.redirect_stdout(io.StringIO()):
            return asyncio.run(exercise())

    def test_research_lifecycle_and_sealed_completed_resume(self):
        result = self.run_row()
        self.assertEqual(result["status"], "pass", result)
        task = self.tasks / "example"
        verify_completion(task)
        original = {p.relative_to(task).as_posix(): p.read_bytes() for p in task.rglob("*") if p.is_file()}
        self.args.resume = True
        resumed = self.run_row()
        self.assertEqual(resumed["status"], "resumed", resumed)
        self.assertEqual(len(self.commands), 1)
        self.assertEqual(original, {p.relative_to(task).as_posix(): p.read_bytes() for p in task.rglob("*") if p.is_file()})

    def test_same_session_structured_lifecycle(self):
        self.row["deliverable"] = "structured"
        result = self.run_row()
        self.assertEqual(result["status"], "pass", result)
        self.assertTrue((self.tasks / "example/output/final_report.json").is_file())
        verify_completion(self.tasks / "example")

    def test_missing_sealed_output_cannot_restart_worker(self):
        result = self.run_row()
        self.assertEqual(result["status"], "pass", result)
        (self.tasks / "example/research_report.md").unlink()
        self.args.resume = True
        result = self.run_row()
        self.assertEqual(result["status"], "fail", result)
        self.assertIn("completion manifest", result["error"])
        self.assertEqual(len(self.commands), 1)

    def test_failed_gate_then_same_session_continuation(self):
        self.args.retries = 1
        result = self.run_row("fail-first")
        self.assertEqual(result["status"], "pass", result)
        self.assertEqual([ref for _, ref in self.commands], ["", "fixture-session"])
        self.assertTrue((self.tasks / "example/session.attempt-2.log").exists())
        state = json.loads((self.tasks / "example/session_state.json").read_text())
        self.assertEqual([item["attempt"] for item in state["attempts"]], [1, 2])

    def test_missing_identity_cannot_start_an_independent_retry(self):
        self.args.retries = 2
        result = self.run_row("no-session")
        self.assertEqual(result["status"], "fail", result)
        self.assertEqual(len(self.commands), 1)
        self.args.resume = True
        resumed = self.run_row()
        self.assertEqual(resumed["status"], "fail", resumed)
        self.assertIn("session identity", resumed["error"])
        self.assertEqual(len(self.commands), 1)

    def test_explicit_partial_resume_keeps_old_attempt_logs(self):
        first = self.run_row("fail-first")
        self.assertEqual(first["status"], "fail", first)
        log = self.tasks / "example/session.attempt-1.log"
        original = log.read_bytes()
        self.args.resume = True
        result = self.run_row()
        self.assertEqual(result["status"], "pass", result)
        self.assertEqual(log.read_bytes(), original)
        self.assertTrue((self.tasks / "example/session.attempt-2.log").is_file())
        self.assertEqual(self.commands[-1][1], "fixture-session")

    def test_changed_session_is_rejected(self):
        self.args.retries = 1
        result = self.run_row("changed-session")
        self.assertEqual(result["status"], "fail", result)
        self.assertIn("different session", result["error"])
        self.assertFalse((self.tasks / "example/completion_manifest.json").exists())

    def test_direct_api_launch_path_uses_no_agent(self):
        self.row["route"] = "direct_api"
        result = self.run_row()
        self.assertEqual(result["status"], "pass", result)
        self.assertEqual(self.commands, [("direct", "")])

    def test_optional_api_coder_launch_path(self):
        self.row["coder_mode"] = "api"
        result = self.run_row()
        self.assertEqual(result["status"], "pass", result)
        self.assertEqual(self.commands, [("synthetic", ""), ("coder", "")])

    def test_valid_files_from_failed_research_do_not_authorize_coder_on_resume(self):
        self.row["coder_mode"] = "api"
        first = self.run_row("valid-nonzero")
        self.assertEqual(first["status"], "fail", first)
        task = self.tasks / "example"
        state = json.loads((task / "session_state.json").read_text())
        self.assertTrue(state["attempts"][-1]["validation_ok"])
        self.assertEqual(state["attempts"][-1]["returncode"], 23)
        self.args.resume = True
        resumed = self.run_row("valid-nonzero")
        self.assertEqual(resumed["status"], "fail", resumed)
        self.assertEqual(self.commands, [("synthetic", ""), ("synthetic", "fixture-session")])
        self.assertFalse((task / "completion_manifest.json").exists())

        recovered = self.run_row()
        self.assertEqual(recovered["status"], "pass", recovered)
        self.assertEqual(self.commands[2:], [("synthetic", "fixture-session"), ("coder", "")])
        verify_completion(task)

    def run_admission_failure(self, *, defer_coder=False):
        async def exercise():
            ids = ["auth", "healthy", "queued"]
            progress = batch.Progress(self.tasks, ids)
            registry = batch.ProcessRegistry()
            control = batch.BatchControl("abort", 1, 0, progress, registry)
            semaphore = asyncio.Semaphore(2)
            rows = [{**self.row, "task_id": key} for key in ids]
            if defer_coder:
                rows[1]["coder_mode"] = "api"
            tasks = [
                asyncio.create_task(batch.run_one(
                    row, index, self.framework, self.args,
                    self.tasks, semaphore, progress, control, registry,
                ))
                for index, row in enumerate(rows)
            ]
            try:
                await asyncio.wait_for(control.abort_event.wait(), 5)
            finally:
                # Release the healthy worker only after the actual auth diagnostic
                # stopped admission. The third row remains queued at that point.
                (self.tasks / "admission-stopped").touch()
                results = await asyncio.gather(*tasks)
                await registry.kill_all()
            return {item["task_id"]: item for item in results}

        def command(model, task_root, session_ref="", *args, **kwargs):
            mode = f"admission-{task_root.name}" if task_root.name != "queued" else "success"
            return [sys.executable, str(ROOT / "tests/fixtures/fake_worker.py"),
                    str(task_root), str(self.workspace), mode]

        with mock.patch.object(batch, "FRAMEWORK_ROOT", self.workspace), \
             mock.patch.object(batch, "codex_command", side_effect=command), \
             mock.patch.object(batch, "api_command", side_effect=AssertionError("Admission stopped")), \
             contextlib.redirect_stdout(io.StringIO()):
            return asyncio.run(exercise())

    def test_auth_failure_stops_admission_but_preserves_an_active_worker(self):
        results = self.run_admission_failure()
        self.assertEqual(results["auth"]["status"], "fail", results["auth"])
        self.assertEqual(results["healthy"]["status"], "pass", results["healthy"])
        self.assertEqual(results["queued"]["status"], "skipped", results["queued"])
        self.assertFalse((self.tasks / "queued/fixture_calls.json").exists())
        verify_completion(self.tasks / "healthy")

    def test_verified_research_is_reused_for_deferred_coder(self):
        results = self.run_admission_failure(defer_coder=True)
        self.assertEqual(results["healthy"]["status"], "aborted", results["healthy"])
        task = self.tasks / "healthy"
        self.assertFalse((task / "completion_manifest.json").exists())
        self.assertFalse(list(task.glob("coder_api.attempt-*.log")))
        self.args.resume = True
        resumed = self.run_row(row={**self.row, "task_id": "healthy", "coder_mode": "api"})
        self.assertEqual(resumed["status"], "pass", resumed)
        self.assertEqual(self.commands, [("coder", "")])
        self.assertFalse((task / "session.attempt-2.log").exists())
        verify_completion(task)

    def test_newer_unrecorded_worker_log_requires_research_resume(self):
        results = self.run_admission_failure(defer_coder=True)
        self.assertEqual(results["healthy"]["status"], "aborted", results["healthy"])
        task = self.tasks / "healthy"
        unrecorded = task / "session.attempt-2.log"
        unrecorded.write_text(
            json.dumps({"type": "thread.started", "thread_id": "fixture-session"}) + "\n",
            encoding="utf-8",
        )
        self.args.resume = True
        resumed = self.run_row(row={**self.row, "task_id": "healthy", "coder_mode": "api"})
        self.assertEqual(resumed["status"], "pass", resumed)
        self.assertEqual(self.commands, [("synthetic", "fixture-session"), ("coder", "")])
        self.assertTrue((task / "session.attempt-3.log").exists())
        verify_completion(task)

    def test_pending_queued_row_keeps_batch_incomplete(self):
        rows = [{**self.row, "task_id": key} for key in ("finished", "queued")]
        manifest = self.workspace / "test_manifest.json"
        manifest.write_text(json.dumps(rows), encoding="utf-8")
        self.tasks.mkdir(parents=True)
        self.args.api_failure_mode = "abort"
        self.args.quota_pause_seconds = 1
        self.args.quota_max_pause_seconds = 0
        self.args.max_parallel = 1
        self.args.progress_interval_sec = 1
        self.args.retry_manifest = None

        async def run_row(row, index, framework, args, tasks_dir, semaphore, progress, control, *rest):
            if index == 0:
                await control.handle_global_failure(row["task_id"], ["auth"], "Synthetic auth diagnostic")
                status = "pass"
            else:
                self.assertFalse(await control.wait_until_runnable())
                status = "skipped"
            result = {"task_id": row["task_id"], "status": status, "manifest_index": index}
            await progress.update_task(row["task_id"], **result)
            return result

        with mock.patch.object(batch, "run_one", side_effect=run_row), contextlib.redirect_stdout(io.StringIO()):
            code = asyncio.run(batch.run_prepared_batch(
                self.args, self.framework, manifest, rows, self.tasks, ["finished", "queued"],
            ))
        self.assertEqual(code, 1)
        progress = json.loads((self.tasks / "batch_progress.json").read_text())
        summary = json.loads((self.tasks / "batch_summary.json").read_text())
        self.assertEqual(progress["batch_state"], "incomplete")
        self.assertEqual(progress["summary"], summary)
        self.assertEqual(summary["failed"], 0)
        self.assertEqual(summary["skipped"], 1)
        self.assertEqual(json.loads(Path(summary["retry_manifest"]).read_text()), [rows[1]])

    def test_codex_app_opt_in_is_part_of_resume_identity(self):
        with mock.patch.dict(os.environ, {"CODEX_RESEARCH_APPS": "0"}):
            result = self.run_row()
        self.assertEqual(result["status"], "pass", result)
        self.args.resume = True
        with mock.patch.dict(os.environ, {"CODEX_RESEARCH_APPS": "1"}):
            result = self.run_row()
        self.assertEqual(result["status"], "fail", result)
        self.assertIn("execution settings changed", result["error"])
        self.assertEqual(len(self.commands), 1)

    def test_row_model_override_reaches_worker_and_identity(self):
        self.row["model"] = "another-synthetic-model"
        result = self.run_row()
        self.assertEqual(result["status"], "pass", result)
        self.assertEqual(self.commands[0][0], self.row["model"])
        identity = json.loads((self.tasks / "example/input_identity.json").read_text())
        self.assertEqual(identity["execution"]["model"], self.row["model"])

    def test_row_research_effort_reaches_resume_and_the_attempt_receipt(self):
        self.args.research_effort = "low"
        self.row["research_effort"] = "high"
        result = self.run_row("fail-first")
        self.assertEqual(result["status"], "fail", result)
        task = self.tasks / "example"
        identity = json.loads((task / "input_identity.json").read_text())
        self.assertEqual(identity["execution"]["research_effort"], "high")
        self.args.resume = True
        self.row["research_effort"] = "xhigh"
        result = self.run_row()
        self.assertEqual(result["status"], "fail", result)
        self.assertEqual(self.research_efforts, ["high"])
        self.row["research_effort"] = "high"
        result = self.run_row()
        self.assertEqual(result["status"], "pass", result)
        self.assertEqual(self.research_efforts, ["high", "high"])
        self.assertEqual(self.commands[-1][1], "fixture-session")
        receipts = json.loads((task / "session_state.json").read_text())["attempts"]
        self.assertEqual([r["research_effort"] for r in receipts], ["high", "high"])

    def test_research_runs_while_coder_uses_its_independent_slot(self):
        ids = ["first", "second"]
        rows = [{**self.row, "task_id": key, "coder_mode": "api"} for key in ids]
        manifest = self.workspace / "test_manifest.json"
        manifest.write_text(json.dumps(rows), encoding="utf-8")
        self.tasks.mkdir(parents=True)
        args = argparse.Namespace(**vars(self.args), api_failure_mode="abort", quota_pause_seconds=1,
                                  quota_max_pause_seconds=0, max_parallel=1, max_coder_parallel=1,
                                  progress_interval_sec=1, retry_manifest=None)

        def command(model, task_root, *rest, **kwargs):
            mode = "research-wait" if task_root.name == "second" else "success"
            return [sys.executable, str(ROOT / "tests/fixtures/fake_worker.py"),
                    str(task_root), str(self.workspace), mode]

        def api_command(task_root, coder=False):
            self.assertTrue(coder)
            mode = "coder-wait" if task_root.name == "first" else "coder"
            return [sys.executable, str(ROOT / "tests/fixtures/fake_worker.py"),
                    str(task_root), str(self.workspace), mode]

        with mock.patch.object(batch, "FRAMEWORK_ROOT", self.workspace), \
             mock.patch.object(batch, "codex_command", side_effect=command), \
             mock.patch.object(batch, "api_command", side_effect=api_command), \
             contextlib.redirect_stdout(io.StringIO()):
            status = asyncio.run(batch.run_prepared_batch(
                args, self.framework, manifest, rows, self.tasks, ids,
            ))
        results = json.loads((self.tasks / "batch_results.json").read_text())
        self.assertEqual(status, 0, results)
        self.assertEqual([(r["task_id"], r["status"]) for r in results], [(key, "pass") for key in ids])
        for key in ids:
            verify_completion(self.tasks / key)

    def test_dry_run_dispatch_bounds_inflight_rows_and_preserves_order(self):
        ids = [f"row-{i}" for i in range(12)]
        rows = [{**self.row, "task_id": key} for key in ids]
        manifest = self.workspace / "test_manifest.json"
        self.tasks.mkdir(parents=True)
        args = argparse.Namespace(**vars(self.args), api_failure_mode="abort", quota_pause_seconds=1,
                                  quota_max_pause_seconds=0, max_parallel=2, max_coder_parallel=1,
                                  progress_interval_sec=1, retry_manifest=None)
        args.dry_run = True

        async def exercise():
            all_workers_ready = asyncio.Event()
            allow_finish = asyncio.Event()
            started = []

            async def run_row(row, index, *rest):
                started.append(index)
                if len(started) == args.max_parallel:
                    all_workers_ready.set()
                await allow_finish.wait()
                return {"task_id": row["task_id"], "status": "dry-run", "manifest_index": index}

            with mock.patch.object(batch, "run_one", side_effect=run_row):
                controller = asyncio.create_task(batch.run_prepared_batch(
                    args, self.framework, manifest, rows, self.tasks, ids,
                ))
                try:
                    await asyncio.wait_for(all_workers_ready.wait(), 5)
                    self.assertEqual(started, [0, 1])
                finally:
                    allow_finish.set()
                    self.assertEqual(await controller, 0)

        with contextlib.redirect_stdout(io.StringIO()):
            asyncio.run(exercise())
        results = json.loads((self.tasks / "batch_results.json").read_text())
        self.assertEqual([r["task_id"] for r in results], ids)


class ScaffoldTests(unittest.TestCase):
    def test_user_literals_and_bytes_are_preserved(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            instruction = root / "instruction.md"
            supplied = b'# Contract\r\nKeep __PROJECT_NAME__ literal.\r\n## Codebook\r\n```json\r\n{"value":"__PROJECT_NAME__"}\r\n```\r\n'
            instruction.write_bytes(supplied)
            schema = root / "schema.json"
            schema.write_text('{"type":"object","description":"__PROJECT_NAME__"}')
            workspace = root / "workspace"
            result = subprocess.run([sys.executable, str(SKILL / "scripts/create_workspace.py"),
                                     "--target", str(workspace), "--instruction", str(instruction),
                                     "--output-schema", str(schema), "--project-name", 'quoted "name"'],
                                    capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertEqual((workspace / "inputs/instruction.md").read_bytes(), supplied)
            self.assertEqual((workspace / "schemas/user_output.schema.json").read_bytes(), schema.read_bytes())
            self.assertEqual(json.loads((workspace / "inputs/codebook.json").read_text()), {"value": "__PROJECT_NAME__"})

    def test_case_collision_fails_before_task_preparation(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            manifest = root / "manifest.json"
            manifest.write_text(json.dumps([{"task_id": value, "objective": "A fixture"} for value in ("Case", "case")]))
            tasks = root / "tasks"
            result = subprocess.run([sys.executable, str(ROOT / "batch.py"), "--manifest", str(manifest),
                                     "--tasks-dir", str(tasks), "--dry-run"], cwd=ROOT, capture_output=True, text=True)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("case-insensitive duplicate", result.stdout + result.stderr)
            self.assertFalse(tasks.exists())


if __name__ == "__main__":
    unittest.main()
