"""Deterministic storage compatibility tests; no model or network requests."""
from __future__ import annotations

import errno
import hashlib
import json
import os
import argparse
import contextlib
import io
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import batch
import validate
from tools import immutable_storage as storage
from tools import research_tools as research


def paths_at(root: Path, task: str = "one") -> research.TaskPaths:
    base = root / "tasks" / task
    cache = base / "cache"
    global_root = root / "tasks/_global_cache"
    return research.TaskPaths(base, root, cache / "pages", cache / "cache_index.jsonl",
                              cache / "research_log.ndjson", base / "evidence.ndjson",
                              global_root / "pages", global_root / "index.jsonl")


class ImmutableEvidenceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="evidence-storage-offline-")
        self.root = Path(self.temp.name)
        self.paths = paths_at(self.root)

    def tearDown(self):
        self.temp.cleanup()

    def test_refresh_preserves_original_citation_and_latest_lookup(self):
        old = research.store_cache(self.paths, "https://example.test/doc", "old\nline2\n", "one")
        new = research.store_cache(self.paths, "https://example.test/doc", "new\n", "two")
        self.assertNotEqual(old["cache_key"], new["cache_key"])
        self.assertEqual(research.lookup_cache(self.paths.local_index, old["canonical_url"]), new)
        page = research.cached_markdown_path(self.paths, old["cache_key"])
        self.assertEqual(page.read_bytes(), b"old\nline2\n")
        citation = research.validate_archive_citation(self.paths, {
            "cache_key": old["cache_key"], "start_line": 2, "end_line": 2})
        self.assertEqual(citation["citation_text_preview"], "line2")
        self.assertEqual(citation["retrieval_backend"], "one")

    def test_identical_body_distinct_observations_share_readonly_object(self):
        a = research.store_cache(self.paths, "https://a.test/doc", "same\n", "a")
        b = research.store_cache(paths_at(self.root, "two"), "https://b.test/doc", "same\n", "b")
        self.assertNotEqual(a["capture_id"], b["capture_id"])
        self.assertNotEqual(a["cache_key"], b["cache_key"])
        self.assertEqual(a["page_sha256"], b["page_sha256"])
        self.assertEqual(len(list((self.paths.global_pages.parent / "objects").rglob("*.md"))), 1)
        p, q = self.paths.task_root / a["markdown_path"], paths_at(self.root, "two").task_root / b["markdown_path"]
        self.assertTrue(storage.readonly(p))
        self.assertTrue(storage.readonly(q))
        # This test runs on a local NTFS/POSIX temp volume with hardlink support.
        self.assertEqual((os.stat(p).st_dev, os.stat(p).st_ino), (os.stat(q).st_dev, os.stat(q).st_ino))
        self.assertGreaterEqual(os.stat(p).st_nlink, 3)

    def test_concurrent_process_captures_commit_complete_indexes(self):
        code = r'''import sys
from pathlib import Path
sys.path.insert(0,sys.argv[1])
from tools.research_tools import TaskPaths,store_cache
r=Path(sys.argv[2]);t=r/'tasks'/'parallel';c=t/'cache';g=r/'tasks/_global_cache'
p=TaskPaths(t,r,c/'pages',c/'cache_index.jsonl',c/'research_log.ndjson',t/'evidence.ndjson',g/'pages',g/'index.jsonl')
for n in range(3):store_cache(p,'https://example.test/'+sys.argv[3],'shared body\n','worker-'+sys.argv[3])
'''
        processes = [subprocess.Popen([sys.executable, "-c", code, str(ROOT), str(self.root), str(i)],
                                      stdout=subprocess.PIPE, stderr=subprocess.PIPE) for i in range(4)]
        results = []
        try:
            for process in processes:
                out, err = process.communicate(timeout=40)
                results.append((process.returncode, out, err))
        finally:
            for process in processes:
                if process.poll() is None:
                    process.kill()
                    process.communicate()
        self.assertTrue(all(code == 0 for code, _, _ in results), results)
        p = paths_at(self.root, "parallel")
        local, global_rows = research.read_ndjson(p.local_index), research.read_ndjson(p.global_index)
        self.assertEqual(len(local), 12)
        self.assertEqual(len(global_rows), 12)
        self.assertEqual(len({r["cache_key"] for r in local}), 12)
        for row in local:
            research.verify_cached_page(p.task_root / row["markdown_path"], row)
        self.assertEqual(len(list((p.global_pages.parent / "objects").rglob("*.md"))), 1)

    def test_legacy_global_capture_is_copied_never_hardlinked(self):
        key = "legacy_url_key"
        source = self.paths.global_pages / (key + ".md")
        source.parent.mkdir(parents=True)
        source.write_bytes(b"old legacy text\n")
        row = {"cache_key": key, "canonical_url": "https://old.test/", "backend": "old", "page_sha256": hashlib.sha256(source.read_bytes()).hexdigest(), "content_kind": "source_text"}
        result = research.materialize_global_hit(self.paths, row)
        target = self.paths.task_root / result["markdown_path"]
        self.assertNotEqual(os.stat(source).st_ino, os.stat(target).st_ino)
        source.write_bytes(b"changed by legacy writer\n")
        self.assertEqual(target.read_bytes(), b"old legacy text\n")
        research.validate_archive_citation(self.paths, {"cache_key": key, "start_line": 1, "end_line": 1})

    def test_v2_global_hit_keeps_original_observation_and_shared_bytes(self):
        row = research.store_cache(self.paths, "https://example.test/capture", "stable\n", "original")
        global_row = research.lookup_cache(self.paths.global_index, row["canonical_url"])
        other = paths_at(self.root, "other")
        result = research.materialize_global_hit(other, global_row)
        for key in ("cache_key", "capture_id", "page_sha256", "stored_at", "backend"):
            self.assertEqual(result[key], row[key])
        self.assertEqual(os.stat(other.task_root / result["markdown_path"]).st_ino,
                         os.stat(self.paths.task_root / row["markdown_path"]).st_ino)
        research.verify_cached_page(other.task_root / result["markdown_path"], result)

    def test_local_ingest_refresh_uses_immutable_writer(self):
        import importlib.util
        sys.path.insert(0, str(ROOT / "tools"))
        try:
            spec = importlib.util.spec_from_file_location("local_ingest_storage_test", ROOT / "tools/local_ingest.py")
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            source = self.root / "source.txt"
            source.write_text("original\n", encoding="utf-8")
            args = argparse.Namespace(path=str(source), task_root=str(self.paths.task_root), title=None, force_refresh=False)
            with patch.object(module, "task_paths", return_value=self.paths), contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(module.command_ingest(args), 0)
                first = research.lookup_cache(self.paths.local_index, source.as_uri())
                old_bytes = (self.paths.task_root / first["markdown_path"]).read_bytes()
                source.write_text("updated\n", encoding="utf-8")
                args.force_refresh = True
                self.assertEqual(module.command_ingest(args), 0)
            latest = research.lookup_cache(self.paths.local_index, source.as_uri())
            self.assertNotEqual(first["cache_key"], latest["cache_key"])
            self.assertEqual((self.paths.task_root / first["markdown_path"]).read_bytes(), old_bytes)
            self.assertEqual(latest["source_sha256"], hashlib.sha256(source.read_bytes()).hexdigest())
            self.assertFalse(self.paths.global_index.exists())
        finally:
            sys.path.remove(str(ROOT / "tools"))

    def test_local_ingest_shares_only_after_opt_in_and_reuses_unchanged_capture(self):
        import importlib.util

        source = self.root / "local.txt"
        source.write_bytes(b"a private local document\n")
        args = argparse.Namespace(path=str(source), task_root=str(self.paths.task_root),
                                  title=None, force_refresh=False, share_with_library=False)
        sys.path.insert(0, str(ROOT / "tools"))
        try:
            spec = importlib.util.spec_from_file_location("local_ingest_opt_in_test", ROOT / "tools/local_ingest.py")
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
        finally:
            sys.path.remove(str(ROOT / "tools"))

        def ingest():
            with patch.object(module, "task_paths", return_value=self.paths), contextlib.redirect_stdout(io.StringIO()) as stream:
                self.assertEqual(module.command_ingest(args), 0)
            return json.loads(stream.getvalue())

        private = ingest()
        repeated_private = ingest()
        self.assertEqual(private["cache_key"], repeated_private["cache_key"])
        self.assertTrue(repeated_private["cache_hit"])
        self.assertFalse(self.paths.global_index.exists())
        args.share_with_library = True
        shared = ingest()
        repeated_shared = ingest()
        self.assertNotEqual(private["cache_key"], shared["cache_key"])
        self.assertEqual(shared["cache_key"], repeated_shared["cache_key"])
        self.assertTrue(repeated_shared["cache_hit"])
        self.assertEqual(len(research.read_ndjson(self.paths.global_index)), 1)

    def test_native_snapshot_uses_shared_capture_without_changing_cli_contract(self):
        args = argparse.Namespace(task_root=str(self.paths.task_root), url="https://example.test/source",
                                  force_refresh=False, timeout=1, backend="direct", fallbacks="",
                                  log_context="native_snapshot")
        with patch.object(research, "task_paths", return_value=self.paths), \
                patch.object(research, "retrieve_backend", return_value=(args.url, "Example source\n")), \
                contextlib.redirect_stdout(io.StringIO()) as stream:
            self.assertEqual(research.command_retrieve(args), 0)
        result = json.loads(stream.getvalue())
        self.assertEqual(set(result), {"status", "cache_hit", "source", "backend", "canonical_url", "cache_key", "markdown_path"})
        self.assertEqual(result["status"], "success")
        row = research.lookup_cache_key(self.paths.global_index, result["cache_key"])
        self.assertEqual(row["content_sha256"], row["page_sha256"])
        self.assertEqual(row["storage_version"], 2)
        self.assertEqual(research.read_ndjson(self.paths.local_log)[0]["context"], "native_snapshot")
        self.assertTrue(storage.readonly(self.paths.task_root / result["markdown_path"]))

    def test_cross_volume_link_failure_is_verified_readonly_copy(self):
        body = b"immutable text\n"
        sha = hashlib.sha256(body).hexdigest()
        source, target = self.root / "body", self.root / "copy"
        storage.publish_bytes(source, body)
        with patch.object(storage.os, "link", side_effect=OSError(errno.EXDEV, "different device")), \
                patch.object(Path, "read_bytes", side_effect=AssertionError("copy must stream")):
            self.assertEqual(storage.materialize(source, target, sha, share=True), "copy")
        self.assertEqual(target.read_bytes(), body)
        self.assertTrue(storage.readonly(target))
        self.assertNotEqual(os.stat(source).st_ino, os.stat(target).st_ino)

    def test_mutable_sources_and_different_existing_bytes_are_rejected(self):
        source = self.root / "mutable"
        source.write_bytes(b"body")
        with self.assertRaisesRegex(ValueError, "mutable"):
            storage.materialize(source, self.root / "target", hashlib.sha256(b"body").hexdigest(), share=True)
        with self.assertRaisesRegex(ValueError, "SHA256 mismatch"):
            storage.publish_bytes(source, b"different")
        immutable = self.root / "immutable"
        storage.publish_bytes(immutable, b"body")
        target = self.root / "already_writable"
        target.write_bytes(b"body")
        with self.assertRaisesRegex(ValueError, "target is writable"):
            storage.materialize(immutable, target, hashlib.sha256(b"body").hexdigest(), share=True)

    def test_hash_mismatch_is_rejected_by_citation_and_validator(self):
        row = research.store_cache(self.paths, "https://example.test/", "evidence\n", "fake")
        page = self.paths.task_root / row["markdown_path"]
        page.chmod(stat.S_IRUSR | stat.S_IWUSR)
        page.write_bytes(b"tampered\n")
        with self.assertRaisesRegex(ValueError, "SHA256 mismatch"):
            research.validate_archive_citation(self.paths, {"cache_key": row["cache_key"], "start_line": 1, "end_line": 1})
        self.paths.evidence_file.write_text("", encoding="utf-8")
        check = validate.Validation()
        validate.evidence_check(self.paths.task_root, check)
        self.assertTrue(any("SHA256 mismatch" in x or "mismatched page_sha256" in x for x in check.errors), check.errors)

    def test_legacy_validator_and_path_escape(self):
        page = self.paths.local_pages / "legacy.md"
        page.parent.mkdir(parents=True)
        page.write_text("legacy\n", encoding="utf-8")
        research.append_ndjson(self.paths.local_index, {"cache_key": "legacy", "markdown_path": "cache/pages/legacy.md", "page_sha256": hashlib.sha256(page.read_bytes()).hexdigest()})
        self.paths.evidence_file.write_text("", encoding="utf-8")
        check = validate.Validation()
        validate.evidence_check(self.paths.task_root, check)
        self.assertFalse(check.errors, check.errors)
        with self.assertRaises(ValueError):
            research.cached_markdown_path(self.paths, "../outside")
        with self.assertRaises(ValueError):
            research.materialize_global_hit(self.paths, {"cache_key": "../outside"})
        with self.assertRaises(ValueError):
            storage.contained(self.paths.task_root, self.root / "outside")

    def test_interrupted_index_tail_does_not_swallow_next_capture(self):
        path = self.root / "index.jsonl"
        path.write_bytes(b'{"interrupted":')
        research.append_ndjson(path, {"committed": True})
        self.assertEqual(research.read_ndjson(path), [{"committed": True}])

    def test_second_writer_platform_fails_before_modifying_existing_capture(self):
        first = research.store_cache(self.paths, "https://shared.test/", "original\n", "first")
        page = self.paths.task_root / first["markdown_path"]
        original_index = self.paths.global_index.read_bytes()
        original_marker = (self.paths.global_pages.parent / ".writer-platform.json").read_bytes()
        other = paths_at(self.root, "other_platform")
        with patch.object(storage, "writer_platform", return_value="different-kernel"):
            with self.assertRaisesRegex(storage.StorageIntegrityError, "writer platform"):
                research.store_cache(other, first["canonical_url"], "changed\n", "other")
            with self.assertRaisesRegex(storage.StorageIntegrityError, "writer platform"):
                research.lookup_cache(self.paths.global_index, first["canonical_url"])
        self.assertEqual(page.read_bytes(), b"original\n")
        self.assertEqual(self.paths.global_index.read_bytes(), original_index)
        self.assertEqual((self.paths.global_pages.parent / ".writer-platform.json").read_bytes(), original_marker)

    def test_long_windows_capture_paths_remain_contained_before_and_after_creation(self):
        deep = self.root / ("nested_" * 12) / ("deeper_" * 10)
        paths = paths_at(deep)
        key = "capture_v2_" + "0" * 64 + "_" + "1" * 32
        storage.contained(paths.local_pages, paths.local_pages / (key + ".md"))
        row = research.store_cache(paths, "https://long.test/", "stable long-path capture\n", "offline")
        page = research.cached_markdown_path(paths, row["cache_key"])
        self.assertGreater(len(str(page)), 260)
        research.verify_cached_page(page, row)
        research.validate_archive_citation(paths, {"cache_key": row["cache_key"], "start_line": 1, "end_line": 1})

    def test_retrieval_http_payload_schema_unchanged(self):
        class Response:
            headers = {}
            def __init__(self): self.body = b'{"ok":true}'
            def __enter__(self): return self
            def __exit__(self, *_): pass
            def read(self, n): body, self.body = self.body[:n], self.body[n:]; return body
        sent = []
        def opener(request, **kwargs): sent.append(request); return Response()
        original = {"query": "offline", "nested": {"keep": [1, 2]}}
        with patch.object(research, "_urlopen", side_effect=opener):
            self.assertEqual(research.http_json("https://example.test/", method="POST", payload=original), {"ok": True})
        self.assertEqual(json.loads(sent[0].data), original)


class IndexedLogTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="indexed-log-offline-")
        self.root = Path(self.temp.name)
    def tearDown(self): self.temp.cleanup()

    def test_index_stream_preserves_usage_identity_and_complete_bytes(self):
        a, b, aggregate = self.root / "session.attempt-1.log", self.root / "session.attempt-2.log", self.root / "session.log"
        a.write_bytes(b'{"type":"thread.started","thread_id":"session-a"}\n')
        b.write_bytes(b'{"type":"turn.completed","usage":{"input_tokens":7,"output_tokens":2}}\n')
        batch.combine_output_logs([a, b], aggregate)
        self.assertFalse(aggregate.exists())
        self.assertEqual(b"".join(batch.iter_output_log_chunks(aggregate)), a.read_bytes() + b.read_bytes())
        result = batch.read_output_log(aggregate)
        self.assertEqual(result.output_bytes, a.stat().st_size + b.stat().st_size)
        self.assertEqual(batch.parse_session_events(result)["session_ref"], "session-a")
        self.assertEqual(batch.parse_session_events(result)["usage"]["input_tokens"], 7)
        self.assertLessEqual(len(result), batch.OUTPUT_TAIL_BYTES)

    def test_legacy_log_remains_unchanged_and_new_index_wins(self):
        legacy, part = self.root / "session.log", self.root / "session.attempt-1.log"
        legacy.write_bytes(b"historical aggregate remains untouched\n")
        self.assertEqual(batch.read_output_log(legacy, event_mode=False).output_bytes, legacy.stat().st_size)
        part.write_bytes(b"new segment\n")
        batch.combine_output_logs([part], legacy)
        self.assertEqual(legacy.read_bytes(), b"historical aggregate remains untouched\n")
        self.assertEqual(b"".join(batch.iter_output_log_chunks(legacy)), b"new segment\n")

    def test_changed_segment_path_escape_and_unknown_version_fail_explicitly(self):
        part, aggregate = self.root / "part.log", self.root / "session.log"
        part.write_bytes(b"first")
        batch.combine_output_logs([part], aggregate)
        part.write_bytes(b"other")
        with self.assertRaisesRegex(ValueError, "identity changed"):
            batch.read_output_log(aggregate)
        index = batch.output_log_index_path(aggregate)
        index.write_text(json.dumps({"format": "research-log-index-v1", "segments": [{"path": "../escape", "sha256": "0" * 64}]}))
        with self.assertRaisesRegex(ValueError, "escapes"):
            batch.read_output_log(aggregate)
        index.write_text(json.dumps({"format": "future-unknown", "segments": []}))
        with self.assertRaisesRegex(ValueError, "versioned"):
            batch.read_output_log(aggregate)

    def test_index_preserves_and_validates_diagnostic_sidecar(self):
        segment = self.root / "session.attempt-1.log"
        diagnostic = segment.with_name(segment.name + ".stderr")
        aggregate = self.root / "session.log"
        segment.write_bytes(b'{"type":"thread.started","thread_id":"fixture"}\n')
        diagnostic.write_bytes(b"plain diagnostic\n")
        batch.combine_output_logs([segment], aggregate)
        self.assertEqual(b"".join(batch.iter_output_log_chunks(aggregate)), segment.read_bytes() + diagnostic.read_bytes())
        segments = list(batch.output_log_segments(aggregate))
        self.assertEqual([path.name for path, _ in segments], [segment.name, diagnostic.name])
        diagnostic.write_bytes(b"changed diagnostic\n")
        with self.assertRaisesRegex(ValueError, "identity changed"):
            batch.read_output_log(aggregate)


if __name__ == "__main__":
    unittest.main()
