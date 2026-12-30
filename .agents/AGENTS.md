<!-- @import /home/lab/.claude/CLAUDE.md -->

# Project-Specific Configuration

This file is a thin overlay. It imports and does not duplicate:

- **User-level** (global, every project on this machine): `/home/lab/.claude/CLAUDE.md`

All its rules apply here. Only project-specific rules live below.

## Mandatory Bans (Reinforced)

The following rules are STRICTLY ENFORCED for this project:

- **No automatic git tags** - only create tags when user explicitly requests
- **No automatic version changes** - only modify version in package.json/pyproject.toml/etc. when user explicitly requests
- **No automatic publishing** - never run `make publish`, `npm publish`, `twine upload`, or similar without explicit user request
- **No manual package installs if Makefile exists** - use `make install` or equivalent Makefile targets, not direct `pip install`/`uv install`/`npm install`
- **No automatic git commits or pushes** - only when user explicitly requests

## Build Lifecycle - Makefile Only

**MANDATORY**: the project `Makefile` owns the entire build lifecycle. Never run `pip`, `jlpm`, `yarn`, `npm`, build, publish, or clean commands directly.

- `make install` - raise the patch version, build and install the extension
- `make publish` - release (explicit user request only, per the bans above)
- `make clean` - remove build artefacts and uninstall the extension; `make build` runs it first and does not install again
- `make mrproper` - remove all build and venv artefacts, and `tmp/` (workflow checkpoints) and `logs/`, but not `ui-tests/.venv`
- `make test` - run Jest, pytest and the endpoint authentication check; the Playwright suite runs as `ui-tests/README.md` says
- `make help` - list all targets

**Makefile currency**: always check the local `Makefile` version header against the canonical `/home/lab/workspace/private/jupyterlab/@utils/jupyterlab-extensions/Makefile` and update the local copy as soon as a newer version is found. Both files carry `# Makefile for Jupyterlab extensions version N.NN` on line 1.

## Repository Rules

- **Always commit `package.json` and `package-lock.json` together** - a lockfile that drifts from the manifest breaks reproducible builds. CI installs from `yarn.lock`, so a changed `yarn.lock` goes in the same commit

## Feature and Defect Tracking

- **Both disciplines live in the `project-management` plugin** (skill `project-management:project-management`): every read and write goes through its `pm-tools` CLI, never a hand edit; ids are permanent (`ACC-<CAT>-<N>-<CODE>`, `DEF-<CAT>-<N>-<CODE>`; older items have no code); author handle `@kj`
- **Acceptance criteria** - one consolidated doc, `docs/acc-crit-jupyterlab-ai-code-assistants.md`
- **Defects** - single master list `docs/defects.md`; severity CRITICAL / MAJOR / MEDIUM / MINOR triaged on filing
- **Gate** - `pm-tools check docs/` must exit 0 after every edit session

## Required Workspace Skills

Skills live at `/home/lab/.claude/skills/` (global, available in every project).

- **`jupyterlab-extension`** - extension development guidelines, CI/CD with jupyter-releaser, TypeScript compatibility, common caveats. Mandatory for all work in this repository
- **`my-browser`** - Playwright browser automation for screenshots and UI verification of the extension in a running JupyterLab

## Project Context

JupyterLab 4 extension that consolidates `jupyterlab_claude_code_extension`, `jupyterlab_codex_extension` and `jupyterlab_kimi_code_extension` into a single package: one joint capability layer, one shared settings page, and an individual sidebar panel per code assistant (right sidebar by default). Settings decide which assistants are active (default - all enabled); a panel also needs the CLI of its assistant on `PATH`.

**Purpose is retirement, not coexistence.** This extension replaced the three standalone extensions. Feature parity, settings and favourites migration, and duplicate-panel conflict detection remain first-class requirements. The `stellars_jupyterlab_extensions` metapackage now depends on this package, and the standalone READMEs are marked superseded.

**Architecture is a provider registry.** Assistant-specific behaviour lives in one TS module plus one Python module per assistant, registered through the barrel `src/providers/index.ts`; the server finds the modules in `providers/` itself. Core code never names an assistant - divergences are capability flags on the descriptor (`forkStrategy`, `colourSource`, `launchModes`, `hasRemoteControl` and the others in `src/core/types.ts`). Adding or removing an assistant touches no core file. Assistants toggle live from settings, with no JupyterLab reload.

**Seven assistants**, each in `src/providers/<id>.ts` and `jupyterlab_ai_code_assistants_extension/providers/<id>.py`; the module docstring of the Python file describes the store. `lab-utils install-ai-assistant/<name>` installs each CLI. The first three replaced a standalone extension, which has no checkout in the workspace.

- **`claude`** - **the base**, and the reference implementation for panel behaviour, session handling, and settings shape. The only one with remote control, background agents and its own colour command; forks through the CLI
- **`codex`** - forks through the Codex app-server; approval-bypass launch mode
- **`kimi`** - no fork CLI flag, so the server copies the session; the default tab colour is derived from the session id; `--yolo` launch mode
- **`gemini`** - Gemini CLI (`@google/gemini-cli`). Store: `~/.gemini/projects.json` registry maps project root to short id, chats under `~/.gemini/tmp/<shortId>/chats/` (`.jsonl`, older `.json`). Server-side fork like Kimi, no colour command, `--yolo` launch mode, `--session-id` for new and `--resume <id>` for resume; `--session-file` makes a copy
- **`deepseek`** - DeepSeek Harness through the community TUI bundle (`dsh tui`); sessions under `~/.dsh/sessions` (or `$DSH_HOME/sessions`). Server-side fork, no launch mode
- **`copilot`** - GitHub `copilot`; sessions under `~/.copilot/session-state` (or `$COPILOT_HOME/session-state`). Server-side fork, `--yolo` launch mode
- **`antigravity`** - Google `agy`; store `~/.gemini/antigravity-cli/`. Never write its `conversation_summaries.db`: agy rebuilds it on every start. Server-side fork, skip-permissions launch mode. A second Python module, `agy_title.py` outside `providers/`, is the command agy runs for the terminal title

**Stack**: TypeScript frontend (`src/`) against `@jupyterlab/application` 4.7 or newer, Python `jupyter_server` extension (`jupyterlab_ai_code_assistants_extension/core/routes.py`), settings schema in `schema/plugin.json` (the build generates it from the provider descriptors - do not hand-edit it), Jest and pytest unit tests, Playwright UI tests in `ui-tests/`. Scaffolded from the `jupyterlab/extension-template` copier template (`.copier-answers.yml`) - do not hand-edit that file.

**Packaging**: npm package `@stellarshenson/jupyterlab-ai-code-assistants-extension`, PyPI package `jupyterlab-ai-code-assistants-extension`. The wheel also ships the `jupyterlab-ai-code-assistants` command (`cli.py`) and the skill in `.agents/skills/`.

## Journal Rules (Project-Specific)

- **APPEND ONLY**: New journal entries MUST be appended at the end of the file, never inserted between existing entries
- Entries maintain strict chronological order by position - the last entry in the file is always the most recent work
- Never reorder, move, or insert entries out of sequence
- The Stellars **journal plugin** is the canonical tool for this file: create via `/journal:create`, append via `/journal:update`, archive via `/journal:archive`. Run `journal-tools check .claude/JOURNAL.md` after every write; the real file is `.agents/JOURNAL.md`, and `.claude/JOURNAL.md` is a link to it
- Direct edits to `JOURNAL.md` are a last resort - prefer the plugin so modus secundis format, continuous numbering and append-only order are enforced automatically

## Strengthened Rules

- **Version bumps are the Makefile's job** - `make install` runs `increment_version` (`make build` alone does not); never hand-edit the version in `package.json`
- **Surgical changes** - this extension absorbed three standalone extensions; when porting behaviour, copy the mechanism, not the whole file, and keep each assistant's panel isolated behind its settings toggle
- **UI claims need verification** - never state that a panel, menu, or icon renders correctly without a Playwright screenshot from a running JupyterLab
