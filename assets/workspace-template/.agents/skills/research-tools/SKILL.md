---
name: research-tools
description: Use for provider-backed task-pack research, local source ingestion, archive work, and explicitly authorized external result imports. Read the active route before selecting evidence tools.
---

# Research Tools

Read the task's `route_decision.json`. For `online_agent_codex_native.md`, use Codex native web search and cite original URLs. The launcher captures its observable results and handles archival. Follow that workflow's evidence instructions. For a local route, use the fixed collection and the ingestion and archival commands below.

Use the project implementation at `tools/research_tools.py`:

```bash
python3 tools/research_tools.py --task-root <TASK_WORKSPACE> search --query "<QUERY>" --num-results 10
python3 tools/research_tools.py --task-root <TASK_WORKSPACE> search --search-intent '{"must_include":["term"]}'
python3 tools/research_tools.py --task-root <TASK_WORKSPACE> library-search --query "<TERMS>"
python3 tools/research_tools.py --task-root <TASK_WORKSPACE> retrieve --url "<URL>"
python3 tools/research_tools.py --task-root <TASK_WORKSPACE> archive --payload-path "<PAYLOAD.json>"
```

When the active workflow expressly permits importing externally delivered search results, save the original result array or an object containing it, then record the actual query and backend:

```bash
python3 tools/research_tools.py --task-root <TASK_WORKSPACE> record-search --query "<QUERY>" --backend "<BACKEND>" --results-path "<RESULTS.json>"
```

The import preserves the saved result and its provenance. The result may contain only leads or excerpts. Retrieve independent source text where the workflow requires it, and keep access failures and unavailable text explicit. Direct navigation has no search query to record.

For a fixed local collection, materialize text-like files separately:

```bash
python3 tools/local_ingest.py --task-root <TASK_WORKSPACE> --path "<LOCAL_FILE>"
```

Add `--share-with-library` only when the user intends that local file to be reusable by later tasks in this workspace. Library search materializes matching sources into the active task; inspect them and archive new task-specific evidence rather than inheriting earlier conclusions.

Archive cached Markdown with `cache_key`, `start_line`, and `end_line`. The archive command validates the cached file and exact range before appending to `evidence.ndjson`. Keep `--task-root` pointed at the active task workspace.

The canonical task artifacts are `cache/cache_index.jsonl`, `cache/research_log.ndjson`, `cache/pages/*.md`, and `evidence.ndjson`. Reusable web pages and explicitly shared local sources may be materialized from the workspace library at `tasks/_global_cache/`.
