---
name: s2-searcher
description: Turn an ordinary-language social science question or repeated-case study design into a reusable research workspace with auditable local and online evidence, routing, batching, caching, archiving, and validation. Use Study mode for one protocol applied across many targets, or Inquiry mode for one substantive question without a user-defined codebook or manifest. Use when the user asks an agent to conduct evidence-preserving research, scaffold or migrate a reusable workspace, preserve inspectable sources and line-cited evidence, or turn a prose study design into a codebook and case manifest. Do not use for simple fact lookups that do not need an evidence archive.
---

# S² Searcher

Requirements: Python 3.10+ and Codex CLI and/or Claude Code. Codex can use native web search without a separate search API; provider-backed online research requires a configured backend.

Create a self-contained research task-pack inside a subfolder chosen by the user. The generated package must remain general-purpose: the user's question or codebook defines the domain, while agent prompts, routing, evidence storage, and execution mechanics remain generic.

Read [design-lineage.md](references/design-lineage.md) when explaining how the generated workflow relates to the source article or when changing its architecture.
Read [getting-started.md](docs/getting-started.md) when a user needs beginner-oriented setup, provider configuration, input examples, or artifact interpretation.

## Work modes

- **Study mode** is the existing manifest-driven path: one instruction/codebook is applied repeatedly while targets vary. Use `batch.py` and preserve one standalone task folder per row.
- **Inquiry mode** accepts one free-form substantive question through `inquiry.py`. It uses an internal generic coverage contract, disables structured coding, and preserves the same report, cached sources, evidence lines, worklog, and validation artifacts as Study-mode agent tasks.

Both modes share `tasks/_global_cache/` as a workspace source library. A later task may search and materialize earlier sources, but must inspect them and create its own task-specific evidence records. Local documents enter the shared library only through the explicit `--share-with-library` option.

Every generated workspace retains both entry points. `--inquiry` only supplies a useful initial contract when the user has no codebook yet; it does not remove Study mode.

## Agent-first interface

Accept a beginner's ordinary-language research description as sufficient input. Carry out scaffolding, file creation, provider selection, dry runs, and validation instead of returning terminal instructions for the user to execute.

Do not make users repeat built-in requirements for safe permissions, dry-run preparation, evidence preservation, resumability, or validation. Apply those defaults automatically. A short request such as “Use S² Searcher to investigate this question” is sufficient for Inquiry mode; a request that supplies multiple targets and shared fields is sufficient for Study mode.

For Inquiry mode, turn the user's question and scope into the existing one-question entry point. For Study mode, draft the combined Markdown instruction, embedded JSON codebook, and CSV or JSON manifest from the user's prose. Summarize the proposed unit of analysis, fields, allowed values, missingness rules, source priorities, and case count for substantive approval before a live batch.

Ask only for missing choices that would materially change the result. Infer the current session when possible and choose a sensible workspace location when the user has no preference. Run a dry check before live research.

A user's initial research request authorizes preparation and dry-run validation only. Words such as “investigate,” “research,” “search,” or “study” in that request do not authorize live agent, provider, paid API, or web-search calls. After presenting the prepared task and consequential assumptions, require a distinct, explicit approval to start live research. Then resume that same task instead of recreating or overwriting it.

Never ask a user to paste provider keys into a chat prompt. For Codex, use native search plus automatic launcher capture by default; the background snapshotter uses anonymous Jina unless the user disables background page snapshots or another backend. For Claude or explicitly provider-backed Codex work, configure Firecrawl search with Exa fallback and Exa retrieval with Firecrawl fallback; do not add direct HTTP as a default because Claude's network allow-list does not permit arbitrary destination domains. Create credential placeholders only when needed, and tell the user where to provision keys through a local secret mechanism. Check availability without printing, logging, or copying credential values.

Use the canonical S² Searcher package for new workspaces that need Inquiry or launcher-managed native search. Locally maintained `research-workspace-builder` copies may have different fixes. Install S² separately when a builder copy is still in use, and follow the existing workspace's pinned version for continuation. See [reconciliation guidance](README.md#upgrade-and-existing-workspaces).

## Study-mode input

Prefer one Markdown file containing prose instructions and a `## Codebook` section with one or more fenced JSON objects. The user may supply it, or the agent may create it from an approved ordinary-language study design. The prose defines research/coding requirements; the JSON chunks jointly define output fields and format. Top-level keys must be unique across chunks. The builder extracts their merged object to `inputs/codebook.json`, and validation requires exact equality.

For compatibility, accept a standalone JSON codebook with optional separate prose Markdown; the builder combines them into the same `inputs/instruction.md` contract. Accept the bundled elite-biography example only when explicitly requested.

Determine:

- target subfolder;
- combined instruction Markdown path, or compatibility codebook plus optional prose paths;
- target session: Codex, Claude Code, or both (mapped internally to `--runtime`);
- optional output JSON Schema;
- optional default route override.

If the target already contains files, stop and ask whether the user wants a different target. Do not overwrite an existing project implicitly.

## Create the package

For an Inquiry-first workspace that does not require a user codebook, run:

```bash
python3 <skill-root>/scripts/create_workspace.py \
  --target <target-subfolder> \
  --inquiry \
  --runtime both
```

Then prepare one task without model or web calls:

```bash
cd <target-subfolder>
python3 inquiry.py "<substantive research question>" \
  --runtime codex \
  --dry-run
```

Remove `--dry-run` only when the user requests a live run. Use `--local-only` when the inquiry must rely exclusively on local and workspace-library sources.

For a Study-mode workspace, run:

```bash
python3 <skill-root>/scripts/create_workspace.py \
  --target <target-subfolder> \
  --instruction <instruction.md> \
  --runtime both
```

Optional arguments:

```bash
--output-schema <schema.json>
--default-route auto|direct_api|local_agent|online_agent
--project-name <name>
```

Compatibility form:

```bash
python3 <skill-root>/scripts/create_workspace.py \
  --target <target-subfolder> \
  --codebook <codebook.json> \
  --instructions <prose.md> \
  --runtime both
```

To create the bundled demonstration instead of supplying a combined instruction:

```bash
python3 <skill-root>/scripts/create_workspace.py \
  --target <target-subfolder> \
  --example elite-biography \
  --runtime both
```

The script copies the template, installs the selected session definitions, writes the combined instruction, extracts its codebook mirror, configures the project, and validates their equality.

## Routing contract

Preserve exactly three execution routes:

1. `direct_api`: compact, self-contained evidence can be sent directly to a configured Responses-compatible API.
2. `local_agent`: evidence is already in a fixed local collection and requires iterative `rg`, file reading, ingestion, or evidence selection.
3. `online_agent`: evidence must be discovered through search and retrieval.

Do not invent a RAG, embedding, vector-database, or separate synthesizer route. Evidence selection is an activity performed by the local or online agent.

For `online_agent`, the standalone task session owns planning, search strategy, source judgment, corroboration, reconciliation, gap handling, and reporting. It must not launch child agents. The acquisition path may differ: provider mode keeps the explicit search/retrieve/archive loop, while Codex-native mode delegates observable search metadata, cited-URL capture, optional background snapshots, mechanical worklog fields, and final validation to the launcher after each turn. Difficulty changes budgets and planning depth, not agent architecture.

Default to a generous ceiling of 40 search calls and 3,600 seconds for a standalone research session. These are overridable per task or manifest row and are not consumption targets: finish early when coverage is complete, while leaving enough headroom for difficult cases.

Local and online routes terminate at a validated `research_report.md` and frozen evidence package by default. A Study task may explicitly set `routing.deliverable=structured` (or manifest `deliverable=structured`) with `coder_mode=none` so the same session also writes and validates `output/final_report.json`; native-search validation remains launcher-owned after capture. Do not require or launch a coder agent. Structured coding is optional: `coder_mode=api` allows the launcher to make one Responses-compatible model call over the research report and materialized archived evidence after the research process exits. The default is `coder_mode=none`.

Read [routing.md](references/routing.md) when explaining or modifying route selection.

## Generated-folder boundary

Create one project subfolder and operate from it. Do not create a second external workspace. Inside the generated project, each task or manifest row receives a task-local directory under `tasks/` or the chosen run directory.

The generated package includes:

- combined user instruction, extracted codebook mirror, and optional output schema;
- task and routing contracts;
- `direct_api`, `local_agent`, provider-backed `online_agent`, and Codex-native `online_agent` workflows;
- standalone Codex and Claude project instructions;
- automatic Codex-native search-event and source-URL capture, optional background snapshots, the preserved provider research-tools implementation, and a separate local-document ingester;
- a one-question `inquiry.py` entry point and cross-session `batch.py` launcher over the same execution core;
- progress, retry, prompt, session, provenance, research-report, and validation artifacts;
- an optional one-call API coder that is disabled by default and is not an agent;
- `.env.example` without credentials;
- the elite-biography setup only under `examples/`.

## Permissions

The generated Codex project defaults to `workspace-write` with network access and `approval_policy = "never"`. This lets the standalone session write task artifacts and call online research services while denying filesystem escalation without pausing a non-interactive batch. Claude projects enable the Bash sandbox, fail closed when it is unavailable, restrict network access to the bundled research backends, and use `dontAsk` so unapproved actions are denied rather than paused.

The Codex launcher disables account app and plugin discovery by default. Native search remains available. Set `CODEX_RESEARCH_APPS=1` before preparation when the task explicitly needs an approved app or plugin. This enables discovery for the account. Specify the intended tools in the project workflow and keep discovery disabled for native-search-only projects. The choice is recorded with the task's execution settings.

Set `--research-effort` for an explicit Codex research effort. A Study manifest row can override it with `research_effort`. Preserve the recorded effort when resuming. Set optional API coder effort and `--max-coder-parallel` separately from research effort and concurrency.

The launchers must not bypass these protections by default. `--unsafe-unattended` is the only opt-in bypass and is appropriate only inside an externally isolated container or virtual machine. Make this distinction prominent in generated and repository documentation. Permission settings do not supply credentials or eliminate prompt-injection and data-egress risks; recommend provider-scoped keys and non-sensitive workspaces.

## Cross-session consistency

Researchers can intentionally archive a search snippet by saving its URL and exact text in the task’s `archived_search_snippets.json`. Preserve it as search-result evidence, including when the source page is unavailable. The extractor receives the selected snippets alongside line-cited page evidence.

Treat `prompts/workflows/*.md` as the research behavioral source of truth. The provider and Codex-native online prompts share the substantive search standard but use different acquisition and preservation contracts; `task_instruction.md` dispatches to the exact prompt recorded in the route decision. The standalone Codex or Claude session must execute the selected workflow itself and must not launch child agents. The optional API coding prompt is separate under `prompts/coder/` and must not be registered as an agent.

Read [agent-packaging.md](references/agent-packaging.md) when changing session packaging.
Read [prompt-preservation.md](references/prompt-preservation.md) before modifying a workflow prompt.

## Verification

For an ordinary user task, verify only the prepared path:

1. Run `python3 validate.py project` from the generated folder.
2. For Inquiry mode, run the user's prepared inquiry once with `--dry-run`.
3. For Study mode, run the user's prepared manifest once with `batch.py --dry-run`.

Do not run unrelated example routes or both work modes during ordinary task preparation. Those checks belong to package development and release validation. When modifying or releasing S² Searcher itself, run `python3 scripts/release_check.py` from the skill repository; it covers project validation, every route, Study and Inquiry dry runs, tests, scans, and deterministic packaging.

Do not launch live API, Codex, Claude, provider, or web-search work without a separate explicit approval after preparation.

## Handoff

Tell the user:

- where the standalone skill lives;
- where the generated project lives, if created;
- whether Study or Inquiry mode was used;
- that Study scaffolding prefers one Markdown instruction with an embedded JSON codebook;
- how to install the skill into `$CODEX_HOME/skills/` (normally `$HOME/.codex/skills/`) for Codex;
- how to install the same directory into `$HOME/.claude/skills/` for Claude Code;
- that a new or reloaded session may be needed before newly generated project agents are visible;
- which validation and dry-run checks passed.

## Reuse and source integrity

Generated tasks pin input, control and execution identities before launch.
Resume only unchanged tasks with `--resume`; retain completed byte seals and use
a new tasks directory when inputs or controls change. Source refreshes preserve
old cached revisions and citation hashes. Preserve source-text, excerpt and
summary distinctions, and exact source quotations. Existing copied workspaces
need an explicit upgrade; installing the skill updates future scaffolds only.
See the generated-folder README for integrity artifacts and I/O limits.
