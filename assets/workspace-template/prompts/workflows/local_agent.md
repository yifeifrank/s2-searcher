# Workflow: Direct Local Research Agent

Use this workflow when the route decision selects `local_agent` for a fixed local collection.

1. Read the task contract, route decision, combined `inputs/instruction.md` or `instructions_path` (including its embedded codebook), extracted codebook mirror, and output schema.
2. Create `<workspace>/plan.md` from the combined prose and codebook coverage targets.
3. Resolve contract document paths relative to the framework root unless already absolute.
4. Use `rg`, bounded reads, and ordinary local file tools to inspect the fixed collection. Do not use external search.
   You may also search sources shared by earlier workspace tasks with `python3 tools/research_tools.py --task-root <workspace> library-search --query "<terms>"`. Inspect every materialized page and archive evidence for this task rather than inheriting earlier conclusions.
5. Materialize relevant text-like sources with:

   ```bash
   python3 tools/local_ingest.py --task-root <workspace> --path <local-file>
   ```

   Add `--share-with-library` only when the user intends that local source to be reusable by later tasks in this workspace.

   For a selected PDF in the declared collection, follow `inputs/documents/PDF_EVIDENCE.md`. Inspect the cached physical pages and archive the supporting lines using `tools/pdf_ingest.py archive`.

6. Inspect cached Markdown and archive source-linked line ranges through `tools/research_tools.py archive`.
7. Track conflicts, missing fields, and identity or case ambiguity.
8. Write `<workspace>/research_report.md`, citing cache keys or evidence records and keeping missing information explicit. If the contract omits `validation_policy`, use the legacy headings `# Research Report`, `## Summary`, `## Evidence`, `## Conflicts and Uncertainty`, and `## Open Gaps`.
9. Freeze `cache/pages/*.md`, `cache/cache_index.jsonl`, `cache/research_log.ndjson`, `evidence.ndjson`, and `research_report.md`.
10. Run `python3 validate.py research --task-root <workspace>` and correct failures before completion.

You are the only agent in this route. Do not delegate to a coder or another research agent. Do not introduce a RAG, vector, or standalone synthesizer stage. Iterative local inspection and evidence selection are activities inside this route. If `coder_mode=api`, the launcher may make one separate API call after your research freeze; that is outside your work.

For an explicit `deliverable=structured` with `coder_mode=none`, also write
`output/final_report.json` in this same session and run `validate.py task`
instead of stopping at the research-only gate. Preserve the research report and
evidence freeze; do not launch a separate extraction agent.
