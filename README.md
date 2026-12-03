# S² Searcher

**Search once or study at scale—while preserving every source, citation, conflict, and gap.**

S² Searcher is an evidence-preserving research agent for Codex and Claude Code. It turns open-ended questions and repeated-case study designs into self-contained, auditable research workspaces. Each task uses one standalone session to plan and conduct the research, evaluate sources, reconcile conflicts, report gaps, write a research report, and validate the resulting evidence package.

Online work supports two acquisition paths without changing that research method. Codex uses its native web search by default while the S² launcher automatically records observable queries, search actions, cited URLs, and optional background source snapshots. The provider path uses explicit search and retrieval APIs and archives exact line-addressable evidence; it remains available for Claude, reproducible provider runs, and projects that need claim-level frozen citations.

This standalone skill, previously named Research Workspace Builder, is maintained by Yifei Zhu. The current release is [v0.4.1](https://github.com/yifeifrank/s2-searcher/releases/tag/v0.4.1). It is also the first skill curated by [S² Forge](https://github.com/yifeifrank/s2-forge). Its conceptual framework is described in the publicly available preprint [“Agentic Framework for Political Biography Extraction”](https://arxiv.org/abs/2603.18010), which remains under review.

## Two work modes, one evidence system

- **Study mode** uses the existing CSV/JSON manifest launcher when guidance is stable and targets vary.
- **Inquiry mode** takes one open-ended question without requiring a user codebook or manifest.

Both modes preserve task-local evidence and reuse full sources through the workspace library at `tasks/_global_cache/`. Reusing a source never reuses an earlier conclusion automatically: each task inspects the source and archives its own supporting line ranges.

Every generated workspace includes both entry points. Inquiry-first scaffolding only removes the initial codebook requirement; it does not create a separate or reduced research architecture.

## What it builds

```text
open question | instruction + embedded JSON codebook
                       |
                       v
        direct API | local agent | online agent
                       |
                       v
       cache + evidence.ndjson + research report
                       |
                       v
              deterministic validation
```

The online route uses one persistent research session. It does not create a supervisor, searcher children, or a coder child. Optional structured coding is a separate, single API call after evidence is frozen.

## Safety model

The default is designed to be useful without granting unrestricted host access:

- Codex runs with `workspace-write`, outbound network access, and no approval escalation. It can write inside the generated project; out-of-scope filesystem writes are denied.
- Codex workers disable account app and plugin discovery by default. Native web search stays available. Set `CODEX_RESEARCH_APPS=1` before preparing a task if it needs an approved app or plugin.
- Claude Code enables its Bash sandbox, fails closed when sandboxing is unavailable, uses `dontAsk`, blocks child agents and `.env` reads through built-in tools, and pre-allows the bundled research-service domains.
- The batch launcher does not use either session's permission-bypass flag by default.

Online research still processes untrusted content and uses network credentials. `workspace-write` constrains writes but should not be treated as a complete host read boundary. Use provider-scoped keys, avoid sensitive workspaces, and inspect outputs before relying on them. The explicit `--unsafe-unattended` option disables session permission enforcement and is intended only for externally isolated containers or virtual machines.

For Codex configuration details, see the official [configuration reference](https://developers.openai.com/codex/config-file/config-reference/). See the [least-privilege deployment guide](docs/least-privilege.md) and the complete [threat model](SECURITY.md).

## Requirements

- Python 3.10+
- Codex CLI and/or Claude Code
- Codex CLI native search, or at least one configured search backend for provider-based online research

Install Python dependencies:

```bash
python3 -m pip install -r assets/workspace-template/requirements.txt
```

The [optional PDF evidence adapter](assets/workspace-template/inputs/documents/PDF_EVIDENCE.md) archives excerpts from selected PDFs already available to the task, with physical-page locators and a pinned original. It can use Tesseract for image-only pages. With Claude's default `dontAsk` settings, the operator can run the adapter on a provisioned file or explicitly allow the specific adapter command in the project.

For a completed study with saved Codex search events, [historical replay](assets/workspace-template/README.md#replay-historical-native-returns-offline) can reconstruct eligible search excerpts offline. The optional coder writes a separate result after checking the replay against the original inputs.

## Install the skill

Ask your agent to install the skill from its canonical repository:

> Install S² Searcher from `https://github.com/yifeifrank/s2-searcher` and tell me when it is ready.

For a manual installation, clone this repository and copy or symlink its root into your agent's skill directory:

```bash
git clone https://github.com/yifeifrank/s2-searcher.git
ln -s /absolute/path/to/s2-searcher \
  ~/.codex/skills/s2-searcher
```

For Claude Code, install the same directory under `~/.claude/skills/s2-searcher`. Reload the session after installation. Use this repository for new S² Searcher installations. If you have a locally maintained `research-workspace-builder` installation, install S² separately and select it by name. A local builder may contain later fixes or project-specific changes. Use its existing copy for workspaces pinned to it.

### Upgrade and existing workspaces

Use the new template for fresh workspaces. Generated workspaces contain their own launcher, prompts and data contracts. Resume pinned studies with their original workspace. Keep original attempt logs and any segment indexes together when archiving a run. For installations configured for explicit skill invocation, preserve that host setting when installing under the new name. See the [release changes](CHANGELOG.md).

## Start with one prompt

After installing the skill, a beginner can ask an agent:

> Use S² Searcher to investigate why legislative oversight varies across democracies.

For a repeated-case project:

> Use S² Searcher to study the officials listed in `officials.csv`. For each official, find their education, career history, and party affiliation.

That is enough to begin preparation. The skill chooses the work mode, creates the workspace, applies its safety and evidence defaults, runs a dry check, and stops for explicit approval before live research. The [no-code getting-started guide](docs/getting-started.md) provides similarly short prompts for local documents, pilots, review, and resumption.

## Manual CLI example

Create an Inquiry-first workspace and prepare one question without model or web calls:

```bash
python3 scripts/create_workspace.py \
  --target ../open-inquiry \
  --inquiry \
  --runtime both
cd ../open-inquiry
python3 inquiry.py \
  "What explains variation in legislative oversight across democracies?" \
  --runtime codex \
  --dry-run
```

Remove `--dry-run` for a requested live inquiry. Codex uses native search automatically and takes background snapshots through Jina by default; a Jina key is optional. Add `--local-only` to use only local and previously preserved workspace sources, or `--codex-search-mode provider` to use the explicit provider workflow.

For a Study-mode demonstration, create the bundled elite-biography example:

```bash
python3 scripts/create_workspace.py \
  --target ../elite-biography-demo \
  --example elite-biography \
  --runtime both
```

Inspect all three routes without making model or web calls:

```bash
cd ../elite-biography-demo
python3 batch.py \
  --manifest inputs/manifest.example.csv \
  --runtime codex \
  --tasks-dir tasks/dry_run \
  --dry-run
```

Copy `.env.example` to `.env` only when you need provider-backed acquisition, higher Jina limits, direct API routing, or the optional coder. The provider sample uses Firecrawl for search and Exa for retrieval, with cross-provider fallbacks. The online defaults—40 searches and 3,600 seconds—are generous ceilings, not targets, and can be changed per task or manifest row.

A reproducible, credential-free contract and route snapshot is included under [examples/elite-biography-dry-run](examples/elite-biography-dry-run/README.md).

## Manual CLI: use your own task

Agent-first users can describe the research design in ordinary language and let the skill create these inputs. For manual use, put prose requirements and a fenced JSON object beneath `## Codebook` in one Markdown file, then run:

```bash
python3 scripts/create_workspace.py \
  --target ../my-research-project \
  --instruction /path/to/instruction.md \
  --runtime both
```

The detailed generated-workspace guide lives at [assets/workspace-template/README.md](assets/workspace-template/README.md).

Generated launchers retain complete process logs on disk while keeping bounded output tails and event metadata in memory. Research HTTP helpers enforce a finite response-body cap before decoding or parsing, and report policy violations without truncating evidence or switching providers. See [I/O memory bounds](assets/workspace-template/README.md#io-memory-bounds) for defaults and overrides. These protections do not impose an operating-system memory limit on agent processes. Existing copied workspaces need the corresponding source updates; reinstalling the skill alone only changes future scaffolds.

## Tests and continuous integration

Run the same release checks used by GitHub Actions:

```bash
python3 scripts/release_check.py
```

“CI” means GitHub automatically runs these checks for every proposed change. The workflow tests supported Python versions, validates schemas and prompts, scaffolds fresh Study and Inquiry workspaces, checks all three route decisions, verifies source-library reuse, and completes dry runs without credentials or paid services.

Build a deterministic archive to send directly to a friend:

```bash
python3 scripts/package_release.py --output-dir dist
```

The generated `dist/s2-searcher.skill` excludes Git metadata,
credential files, bytecode, and caches. CI also inspects this archive.

## Citation

Use [CITATION.cff](CITATION.cff) to cite the versioned software release. For the research design and empirical framework, cite:

> Yifei Zhu, Songpo Yang, Jiangnan Zhu, and Junyan Jiang. “Agentic Framework for Political Biography Extraction.” arXiv:2603.18010, 2026. [https://doi.org/10.48550/arXiv.2603.18010](https://doi.org/10.48550/arXiv.2603.18010).

The article is an arXiv preprint and remains under review; publication metadata can be updated after acceptance without rewriting the software release history.

## License

Licensed under Apache-2.0. See [LICENSE](LICENSE).


## Deliverable and evidence integrity

The default agent deliverable is `research_report`. Set `deliverable=structured`
in a Study manifest row (or `routing.deliverable` in a contract) to have the same
standalone session also write `output/final_report.json`, using the final-report
wrapper and the user's codebook/output schema. Keep `coder_mode=none` for this
path. `coder_mode=api` still requests one separate, post-freeze extraction call.
Inquiry remains research-only. Native search always leaves final validation to
the launcher after source capture, including for structured deliverables.

Every new task records hashes of its inputs, workflow controls and execution
settings in `input_identity.json`. `--resume` checks those identities before
writing task files. Changed inputs or unversioned legacy attempts require a new
tasks directory; the launcher does not silently migrate them. Portable task IDs
are unique without regard to case, and a directory lock prevents competing batch
or Inquiry controllers from writing the same tasks directory.

Successful tasks receive `completion_manifest.json`. A completed resume checks
the sealed files and returns without another model call. Missing or changed
sealed files are errors. These hashes detect byte changes; they do not establish
factual accuracy or include externally stored runtime sessions. Results remain
unreviewed drafts.

Source refreshes create immutable cache revisions. Evidence records bind the
page hash, exact cited lines and representation kind (`source_text`, `excerpt`,
or `summary`). Original-source quotations must match captured source text;
generated summaries cannot support such quotations. `tools/local_ingest.py`
accepts `--source-url`, `--capture-backend` and `--content-kind` for external
captures. `research_tools.py record-search` imports a saved JSON result artifact
without making a search call. Local ingestion shares sources only when
`--share-with-library` is explicitly supplied.

Inquiry progress and result receipts live under
`<tasks-dir>/.inquiry_status/<task-id>/`, outside the sealed task folder.
Updating this skill changes future scaffolds; existing workspaces and active
runs keep their copied controls. Upgrade inactive workspaces deliberately and
use a fresh task namespace for the new identity format.
