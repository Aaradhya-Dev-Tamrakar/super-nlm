<img src="frontend/logo.svg" alt="Super-NLM logo" width="96">

# Super-NLM Hub 🚀
> **Multi-Account Unified Dashboard & Parallel Agent MCP Server for Google Gemini NotebookLM**  
> Access, search, chat, categorize, synthesize, schedule, and sync across $N$ Google accounts simultaneously.

---

## 🌟 Key Features

- **$N$-Account Architecture:** Add, edit, test, and delete an arbitrary number of Google accounts (Personal, Work, College, School, Business, etc.) with per-profile display labels, badge colors, and tier designations.
- **Editable Profile Customization:** Modify display labels, Google emails, account tiers (`Standard` vs. `Pro AI`), and custom badge colors (palette swatches or hex) without re-authenticating.
- **Pro AI Engine Routing:** A designated Pro AI profile is used for heavy workloads, high rate limits, and multi-notebook synthesis via `isDefaultPro` flag.
- **Unified Notebook Explorer & Study Filter:** Parallel fetching aggregates all notebooks from every account into a single searchable dashboard. Filters: **All**, **Study / Course NLMs** (auto-detected via course code regex), and **Projects**.
- **Global Fast Search (`Ctrl+K` or `/`):** Instantly filter notebooks across all accounts by title, owner email, or course code.
- **Interactive Keyboard Shortcuts (`?`):** Navigate the hub with single-key shortcuts (`/`, `s`, `r`, `a`, `c`, `g`, `u`, `?`, `Esc`).
- **In-App Quick Chat:** Ask questions directly to any notebook without switching accounts, with persistent session pinning, markdown rendering, and citations.
- **Cross-Account Synthesis:** Select 2+ notebooks across different accounts and synthesize them using your Pro AI model, with a real-time progression indicator and floating background dock pill.
- **Google Calendar Agenda & Study Copilot:** Reads your private Google Calendar via iCal (`.env`), automatically matches upcoming exams, lectures, and labs to course notebooks (`CT653`, `CT704`, `EX751`, `EX752`, `ME708`, `EX725`), and surfaces 1-click Quick Chat and NotebookLM links — no GCP setup needed.
- **Hybrid Folder Mapping & Drive Sync:** Map local directories or Google Drive Web folders per notebook with live 300-source Pro capacity tracking, automated diffing (new vs. ingested vs. stale), academic code adapter (`.ipynb`, `.py`, `.c`, `.m`), and sequential rate-limited ingestion.
- **Usage & Quota Dashboard:** View real-time rolling and weekly usage percentages, reset timestamps, and per-account health status (healthy / warning / critical) across the entire fleet — with 60s in-memory cache for efficiency.
- **Rotating Batch Studio Scheduler & Download Alarms:** Queue Cinematic Videos, Audio Overviews, Study Guides, Quizzes, Flashcards, Mindmaps, Infographics, and more in a background multi-account rotating queue. Features Web Audio API 4-tone melodic chimes ($C_5 \rightarrow E_5 \rightarrow G_5 \rightarrow C_6$), interactive download toasts with 1-click open, and native OS audio cues upon artifact download to the external downloads folder.
- **Export to PDF:** Save synthesis summaries and source notebook responses as clean PDF reports with scope selection (*Both Synthesis & Raw*, *Synthesis Only*, or *Raw Notebooks Only*).
- **Model Context Protocol (MCP) Server:** Native MCP integration with round-robin multi-account rotation, allowing parallel AI agents (Antigravity, Claude Desktop, or Claude Code) to query notebooks without exhausting rate limits on any single account.
- **Automated Git Synchronization (`sync.ps1`):** Built-in repository synchronization engine with pre-commit secret leak protection, intelligent component-scoped conventional commits, and rebase conflict auto-recovery.

---

## 🤖 Super-NLM MCP Server (Account Rotation for Parallel Agents)

Super-NLM includes a built-in MCP server (`super-nlm-mcp`) designed specifically for parallel agent orchestration. When multiple AI agents query notebooks concurrently, single-account quotas are quickly exhausted. Super-NLM distributes queries evenly across all your configured Google accounts and handles rate limits automatically.

### Key Capabilities

- **Round-Robin Rotation:** A global monotonic counter alternates queries across all authenticated Google accounts so quota load is balanced evenly.
- **Two-Tiered Intelligent Quota Cooldown:**
  - **Burst Concurrency (HTTP 429 / RPM):** When rapid parallel queries trigger a temporary throttle, the account enters a **120s cooldown** while Google's per-minute token bucket refills.
  - **Daily Quota Ceiling (RPD):** When a free/standard account hits its daily query limit (*"reached your daily limit"*), it is placed in a **cooldown until 00:00 UTC midnight** (~12–24h). Parallel agents won't waste any time pinging an account whose daily quota is depleted.
- **Seamless Retry Fallback:** When any account triggers either type of cooldown, the pending query is instantly retried on the next available account without failing the agent's task.
- **Smart Recovery Prioritization:** If all accounts happen to be in cooldown, the engine prioritizes short-burst accounts over daily-exhausted accounts, picking the one nearest recovery.
- **Direct Pro Routing:** Include phrases like `"use pro"`, `"pro account"`, or pass `use_pro=True` to route directly to your designated Pro AI account.
- **Lazy Auto-Sharing Cache:** If an account needs to query a notebook owned by another account, Super-NLM invites the query account as an editor behind the scenes and caches the permission in-memory.
- **Multi-Turn Session Pinning:** Conversation IDs are pinned to their originating Google account so multi-turn chats remain coherent across a rotating pool.
- **Zero-Quota Catalog Exploration:** Notebook and profile listings are served directly from the local cache without consuming any Google API quota.

### Available MCP Tools

| Tool | Parameters | Description |
|---|---|---|
| `query_notebook` | `notebook_id`, `query`, `conversation_id?`, `source_ids?`, `timeout?`, `new_conversation?`, `use_pro?` | Main query tool with automatic multi-account rotation, rate-limit fallback, and optional Pro AI bypass. |
| `list_notebooks` | `search?`, `profile_id?`, `category?` | Search and list notebooks across all accounts from cache (**0 quota used**). Category: `study`, `projects`, or `all`. |
| `list_profiles` | *none* | List all registered accounts, connection statuses, tiers, badge colors, and emails. |
| `sync_notebooks` | *none* | Force a complete background refresh of notebooks across all Google accounts from Google NotebookLM. |
| `cross_query` | `notebook_ids[]`, `query`, `synthesizer_profile_id?` | Parallel query across multiple notebooks with Pro AI synthesis. |
| `rotation_status` | *none* | Real-time diagnostics: global query count, active cooldown timers, and per-account stats. |
| `batch_share_notebooks` | `notebook_ids[]`, `target_profile_ids?`, `role?`, `auto_sync?` | Batch shares notebooks across specified (or all other) Google accounts. |
| `auto_share_study_courses` | `role?`, `auto_sync?` | Auto-detects all Study/Course notebooks and shares them with every configured account. |
| `get_agenda` | `days?` | Retrieve upcoming schedule with smart automatic matching against course notebooks (max 30 days). |
| `schedule_batch_creation` | `notebook_ids[]`, `artifact_type?`, `format_option?`, `style?`, `custom_prompt?`, `quantity?`, `difficulty?`, `preferred_profile_id?` | Queue batch studio artifact generation (video, audio, quiz, flashcards, etc.) across notebooks. |
| `get_scheduled_queue` | `status_filter?` | Returns current fleet queue state, active workers, and all job records with optional status filter. |
| `cancel_scheduled_job` | `job_id` | Cancels a queued or scheduled artifact generation job by UUID. |
| `start_scheduler` | *none* | Starts the persistent worker and dispatches due jobs. |
| `stop_scheduler` | *none* | Stops local dispatch/polling while preserving jobs; does not cancel work already submitted to Google. |
| `run_scheduled_job_now` | `job_id` | Retries or runs an existing job in place; does not create a duplicate. |
| `create_video_now` | `notebook_id`, `custom_prompt?`, `format_option?`, `style?`, `profile_id?` | Submits a video directly to Google without a local queue job. |
| `map_notebook_folder` | `notebook_id`, `target_path`, `folder_type?`, `display_name?`, `auto_sync?`, `recursive?` | Map a local directory or Google Drive folder URL/ID to a notebook. |
| `get_folder_status` | `notebook_id` | Check mapped folder status, diffed file list (ingested, new, stale, unsupported), and 300-source capacity meter. |
| `sync_notebook_folder` | `notebook_id`, `action?`, `selected_files?` | Sequentially ingest new files and/or refresh stale Google Drive docs with 1.5s rate-limit delay. |

### Immediate execution controls

The standalone MCP worker is controlled explicitly. After reconnecting the MCP
client to load these tools, use `start_scheduler()` to resume persisted due jobs.
It reuses the existing queue, respects account capacity and cooldowns, and retains
the scheduler's automatic sharing/download behavior. Run a single existing job
with `run_scheduled_job_now(job_id="<job UUID>")`; the returned job status shows
whether it is running or still waiting for capacity.

For direct submission without a local queue entry, use
`create_video_now(notebook_id="<notebook UUID>", custom_prompt="Explain the topic",
format_option="explainer", style="whiteboard", profile_id="<existing profile>")`.
The profile is optional and is chosen from authenticated accounts already associated
with the cached notebook. This command performs no account sharing or automatic
retry. Success confirms submission, not a finished video. Do not submit an existing
queued job this way unless you also cancel its queue entry to prevent duplicates.

### Fleet operations

Press **F** to open Fleet Batches; **Esc** closes it. The shortcut is inactive while typing, and other global actions are blocked while the dialog is open.

Notebook card account badges show the verified owner from collaborator metadata. Colored circles and `+N` show verified collaborators other than the owner; tooltips identify accounts and roles, with pending invitations faded. Shared account routing and Pro account promotion do not change the owner label; unverifiable ownership appears as `Owner unknown`. Sync refreshes cached ownership and sharing metadata.

Select notebook cards and click **Batch Download** in the selection bar to open a prefilled download batch. Review folders, artifact types and connection mode, then start the batch.

`download_mode="auto"` starts at one transfer and probes up to six using completed transfer windows (bytes / elapsed time, including CLI/server overhead). It backs off after failures or absent throughput gains, ignores tiny/incomplete samples for tuning, and shows observed MiB/s plus concurrency. This is a heuristic, not an internet line-speed test. Manual concurrency remains available. Paused batches can select Auto on resume.

Notebooks download sequentially in input order. `artifact_concurrency` controls simultaneous artifacts within the current notebook (1-6, default 1 for slow connections). The GUI offers sequential or parallel modes; a paused batch can change concurrency when resumed.

Clean filenames use the artifact title and extension (for example `Evolution of Context.mp4`). Add a short ID suffix only for name collisions; keep full IDs in the local catalog and batch manifests. Recognize and safely rename legacy type/title/UUID filenames without re-downloading. The scheduler also uses the actual artifact title when available.

Downloads always use the `default` account; generation retains fleet rotation. The download CLI has no `--profile` option: set `NLM_PROFILE=default` only in the child process environment, removing inherited `NOTEBOOKLM_COOKIES`. Never switch the saved CLI default for each download.


- Use the Hub **Fleet batch** dialog to paste notebook URLs/UUIDs or include selected, filtered, or all notebooks. Download all Studio artifacts by default, optionally filter types, preview per-notebook folders, and choose an external destination.
- `get_notebook_share_status(notebook_id, profile_id?)` reads collaborators, roles and pending invitations without sharing. Unlisted accounts remain unknown. `list_notebook_sources` returns IDs/titles; `preflight_studio_generation(notebook_ids, exclude_sources?)` checks access and scope without creation.
- `schedule_batch_creation` accepts `source_ids`, `source_ids_by_notebook`, `exclude_sources`, `prompts`, and `request_key`. Notebooks multiply by prompts; `{notebook_title}` expands titles. Source exclusions can include `seed.sql`. Browser source checkboxes are not read. Explicit source IDs are validated and passed to creation.
- `pause_scheduler_dispatch` retains submitted work; `resume_scheduler_dispatch` resumes new submissions. `cleanup_scheduled_jobs(statuses?, batch_id?)` deletes terminal history only. Retry existing jobs with `run_scheduled_job_now`.
- `batch_download_artifacts(notebook_ids, artifact_types?, output_root?, notebook_folders?, skip_existing?, request_key?)` starts persistent bulk downloads. Omit types for all supported types: video, audio, report, quiz, flashcards, mindmap, slides, infographic, data-table.
- Inspect with `get_download_batch(batch_id)` / `list_download_batches()`. `resume_download_batch` retries/re-scans without generation; `pause_download_batch` pauses a locally owned batch. `download_batch_results(batch_id, output_root?)` restricts downloads to exact IDs from a generation batch.
- Output paths are on the Super-NLM host, outside repositories. Default scheduler output is `~/Downloads/Super-NLM/Generated`. Bulk batches export manifests; nonempty files indexed by artifact ID are skipped. Keep the same request key for retrying an identical submission; changed settings require a new key.
- OS leases enforce one scheduler writer. MCP forwards queue controls to the owning Hub at loopback `SUPER_NLM_HUB_URL` (default port 8000), with its configured access key. Download batch/profile/folder leases coordinate processes.
- Accepted artifact IDs persist before polling; restart resumes those IDs. Legacy interrupted jobs without IDs fail for inspection rather than automatic regeneration. Finish old-worker generations before upgrading/restarting Hub and MCP, since old workers ignore the new leases.
- Errors retain stage, notebook, profile, exit code, stdout/stderr and provider details. A generic upstream source error marks the cause unavailable; do not invent an explanation. Sharing status alone does not prove generation permission or remaining quota.
- Automated coverage uses isolated storage and mocked CLI calls. Fleet throughput and provider quotas have not been benchmarked.

### MCP Client Setup

Add Super-NLM to your MCP client configuration (e.g. `mcp_config.json` in Antigravity, Claude Desktop, or Claude Code):

```json
{
  "mcpServers": {
    "super-nlm": {
      "command": "F:\\Aaradhya-Dev-Tamrakar\\super-nlm\\.venv\\Scripts\\python.exe",
      "args": [
        "-m",
        "mcp_server"
      ],
      "env": {
        "PYTHONUNBUFFERED": "1"
      }
    }
  }
}
```

Or run directly from the terminal via the installed console script:
```powershell
.venv\Scripts\super-nlm-mcp.exe
```

---

## 🛠️ Quick Start

### Verify the project

Use the repository-owned verification entrypoint from any machine with
[uv](https://docs.astral.sh/uv/) installed. It resolves the locked
dependencies from `uv.lock`, runs the complete pytest suite, and writes
JUnit XML plus stable JSON run metadata to `verification-results/`.

```powershell
uv run --locked --group dev python scripts/verify.py
```

### 1. Launch Locally
Run the launcher script:
```powershell
# Double-click launch.bat or run via PowerShell:
.\launch.ps1
```
Or directly via Python:
```powershell
.venv\Scripts\python run.py
```
This starts the backend on `http://127.0.0.1:8000` (automatically increments port if occupied) and opens your default browser.

---

## ⌨️ Keyboard Shortcuts

Press `?` anywhere in the app to view the interactive shortcut reference dialog:

| Shortcut | Action |
|---|---|
| `/` or `Ctrl + K` | Focus Global Search Bar |
| `s` or `r` | Sync All Notebooks across all accounts |
| `a` | Open Google Accounts Manager modal |
| `c` | Open Multi-Notebook Cross-Synthesis modal |
| `u` | Toggle Study / Course NLMs filter |
| `g` | Toggle Today's Agenda & Study Copilot strip |
| `?` | Toggle Keyboard Shortcuts cheat-sheet |
| `Esc` | Close active dialog or modal |

---

## 🌍 Access From Anywhere (Phone, Tablet, Laptop)

You don't have to keep this restricted to your local desk. Choose between two remote access methods:

### Option A: Cloudflare Quick Tunnel (Instant HTTPS Link Anywhere)
* Zero configuration, no apps needed on your phone or laptop.
* Provides a secure public HTTPS link (e.g. `https://random-words.trycloudflare.com`).
* **Automatically copies the URL to your Windows clipboard** and displays an **ASCII QR code** directly in the terminal for instant mobile phone scanning.
* **Run:**
  ```powershell
  # Double-click launch_remote.bat or run:
  .venv\Scripts\python run.py --tunnel
  ```

### Option B: Tailscale (Private Encrypted Mesh)
* 100% private to your devices, zero public internet exposure.
* Direct peer-to-peer connection with ultra-low latency.
* **Setup:**
  ```powershell
  powershell -ExecutionPolicy Bypass -File setup_tailscale.ps1
  ```
  Install the Tailscale app on your phone/laptop, and navigate to `http://<your-pc-name>:8000`.

---

## ☁️ 24/7 Hosting on Google Cloud Run ($0 / Free)

If you don't want to keep your PC powered on, deploy Super-NLM directly to **Google Cloud Run**:
* **Cost:** $0 (fits entirely within Google Cloud's permanent free tier of 2M requests/month).
* **Speed:** Hosted directly on Google's infrastructure for ultra-low latency to Gemini Notebook.
* **Deploy in 1 Click:**
  ```powershell
  # Double-click deploy_cloud_run.bat or run:
  powershell -ExecutionPolicy Bypass -File deploy_cloud_run.ps1
  ```
  It automatically containerizes and deploys your hub, outputting a permanent HTTPS URL like `https://super-nlm-xxxx.a.run.app` that you can bookmark on mobile or desktop 24/7.

---

## 🔄 Repository Synchronization (`sync.ps1` & `sync.bat`)

Super-NLM includes a specialized automation engine for Git synchronization, secret protection, and conventional commits:

```powershell
# Routine sync: pull updates, stage, auto-commit with conventional message, and push
.\sync.ps1

# Custom commit message
.\sync.ps1 -m "feat(rotator): add intelligent quota backoff"

# Switch or target a specific branch
.\sync.ps1 -Branch feature-name

# Dry-run mode: preview staged changes, secret scan, and auto-generated commit message
.\sync.ps1 -WhatIf

# Telemetry: check ahead/behind commits and working tree status
.\sync.ps1 -Status

# Pull only (rebase + autostash) without committing or pushing
.\sync.ps1 -PullOnly

# Push existing commits only
.\sync.ps1 -PushOnly

# Commit locally without pushing
.\sync.ps1 -NoPush

# Synchronize Git and trigger background notebook refresh on running Hub
.\sync.ps1 -SyncNotebooks

# Run test suites before committing
.\sync.ps1 -Test
```

### Automation Guardrails:
1. **Pre-Commit Secret Scanner:** Prevents accidental commits of API keys (Gemini `AIza`, OpenAI `sk-`, Anthropic, GitHub PATs, AWS, private keys).
2. **Contextual Conventional Commits:** Scopes commits automatically to affected components (`rotator`, `nlm`, `mcp`, `ui`, `backend`, `storage`, `tunnel`, `tests`, `docs`, `scripts`).
3. **Rebase Conflict Recovery:** Retries rejected pushes by automatically rebasing with `--autostash`.

---

## 👥 Managing Multiple Accounts

1. Click **Accounts** (`a`) in the top navigation.
2. Under **Connected Google Accounts**:
   - View connection health, Google emails, tiers, and badge colors.
   - Click **Edit** on any account card to modify its display label, email, tier (`Standard` vs `Pro AI`), badge color (presets or custom hex), or set it as the **Default Pro AI Engine**.
   - Click **Re-login** if a Google session token has expired.
   - Click **Remove** to unlink an account.
3. Under **Connect Another Google Account**:
   - Enter a profile key (e.g. `work`, `college`, `school`, `business`).
   - Enter a display label (e.g. `Work / Acme Corp`, `College Classes`).
   - Select the account tier (`Standard` or `Pro AI`).
   - Choose a badge color.
   - Click **Add & Connect Account**.
4. A Google sign-in window will open in Chrome. Log in with that account.
5. Once completed, your profile session is saved permanently, and its notebooks appear in the unified hub!

---

## 📊 Usage & Quota Monitoring

Super-NLM exposes a live fleet usage dashboard via REST API:

| Endpoint | Method | Description |
|---|---|---|
| `GET /api/usage` | GET | Fleet summary: avg rolling usage %, healthy/warning/critical counts, per-account windows. 60s in-memory cache. |
| `GET /api/usage?force_refresh=true` | GET | Bypass cache and fetch live usage from Google for all accounts. |
| `GET /api/profiles/{id}/usage` | GET | Per-profile real-time usage with rolling/weekly window breakdown and reset timestamps. |

Each account reports:
- **Rolling window** (5-hour): current burst usage % and projected reset time.
- **Weekly window**: cumulative weekly usage and next weekly reset.

---

## 📅 Batch Studio Scheduler

Queue and execute heavy **NotebookLM Studio** artifact generations autonomously:

- **Artifact types:** `video` (Cinematic), `audio` (Audio Overview), `report`, `quiz`, `flashcards`, `mindmap`, `slides`, `infographic`, `data-table`.
- **Trigger types:** `immediate`, `next_reset_window`, `custom_time`, `calendar_event`.
- **Fleet rotation:** Jobs are assigned across connected profiles in round-robin waves. Each wave accommodates one job per available account.
- **Automatic retry:** Quota-limited accounts are temporarily skipped and retried on the next tick (every 12s worker loop).
- **Download artifacts:** Generated files are streamed and saved outside the repository to `~/Downloads/Super-NLM/Generated`, served via `GET /api/scheduler/downloads/{filename}`.
- **Job persistence:** Jobs are saved to `data/scheduled_jobs.json` and restored on restart (accepted artifact IDs resume polling; legacy interrupted jobs require inspection).

### Scheduler REST API

| Endpoint | Method | Description |
|---|---|---|
| `POST /api/scheduler/batch` | POST | Schedule a batch of generations across multiple notebooks. |
| `POST /api/scheduler/job` | POST | Schedule a single creation job. |
| `GET /api/scheduler/jobs` | GET | List all jobs, with optional `?status=` filter. |
| `GET /api/scheduler/status` | GET | Live fleet queue summary and active worker state. |
| `POST /api/scheduler/jobs/{id}/run-now` | POST | Force a queued/failed job to execute immediately. |
| `POST /api/scheduler/jobs/{id}/cancel` | POST | Cancel a pending job. |
| `DELETE /api/scheduler/jobs/{id}` | DELETE | Delete a job from history. |
| `GET /api/scheduler/downloads/{filename}` | GET | Download a completed artifact file. |

---

## 📁 Architecture

### MCP Server (`mcp_server/`)
| File | Description |
|---|---|
| `fleet_tools.py` | Persistent bulk downloads, sharing/source inspection and queue controls. |
| `server.py` | MCPServer instance running over stdio transport for agent tool calls. |
| `rotator.py` | Thread-safe `AccountRotator` managing atomic query counting, 120s burst / daily midnight quota cooldowns, multi-turn conversation pinning, and auto-sharing. |
| `tools.py` | Core MCP tool registrations: `query_notebook`, `list_notebooks`, `list_profiles`, `sync_notebooks`, `cross_query`, `rotation_status`, `batch_share_notebooks`, `auto_share_study_courses`, `get_agenda`, `schedule_batch_creation`, `get_scheduled_queue`, `cancel_scheduled_job`, `map_notebook_folder`, `get_folder_status`, `sync_notebook_folder`. |

### Agent Skills (`.agents/skills/`)
| Skill | Location | Description |
|---|---|---|
| `super-nlm` | `.agents/skills/super-nlm/SKILL.md` | Comprehensive agent orchestration skill for Google NotebookLM multi-account fleets, parallel MCP queries, Studio artifact scheduling & deduplicated downloads, folder mapping, and academic course exam copiloting. |
| `antigravity-ui-motion-design-expert` | `.agents/skills/antigravity-ui-motion-design-expert/` | Spatial layouts, 3D CSS transforms, and multi-layer glassmorphism. |
| `design-taste-frontend` | `.agents/skills/design-taste-frontend/` | High-agency frontend design rules and calibrated color systems. |
| `google-stitch-integration` | `.agents/skills/google-stitch-integration/` | Google Stitch layout generator and design token ingestion. |
| `google-ux-fluidity` | `.agents/skills/google-ux-fluidity/` | Material Design 3 fluidity and tactile micro-interactions. |
| `shadcn-context` | `.agents/skills/shadcn-context/` | Exact component schemas and composition rules for shadcn/ui. |
| `ui-ux-pro-max` | `.agents/skills/ui-ux-pro-max/` | Advanced UI/UX intelligence and responsive typography hierarchy. |

### Backend (`backend/`)
| File | Description |
|---|---|
| `app.py` | FastAPI application with all REST endpoints for profiles, notebooks, queries, synthesis, rotation, calendar, scheduler, and folder mapping. |
| `nlm_client.py` | Async subprocess execution layer wrapping Google's `nlm` CLI with multi-profile isolation, studio creation, artifact download, and batch sharing. |
| `storage.py` | Thread-safe async persistence for `profiles.json`, `notebooks_cache.json`, `folder_mappings.json`, and `scheduled_jobs.json`. |
| `scheduler.py` | `JobScheduler` background daemon with FIFO queue, fleet account rotation, 12s worker tick loop, status polling, quota-aware retry, and auto-download. |
| `drive_sync_service.py` | `DriveSyncService` for local folder scanning, Google Drive web folder detection, file diffing, Academic Code Adapter (`.ipynb`, `.py`, `.c`, `.m` → Markdown), and sequential ingestion. |
| `calendar_service.py` | `CalendarService` for iCal feed fetching, recurring event expansion, smart 3-tier notebook matching (course code → acronym → fuzzy title), and event classification (exam, lab, class). |
| `models.py` | All Pydantic schemas: `AccountProfile`, `Notebook`, `QueryRequest`, `CrossQueryRequest`, `BatchShareRequest`, `CalendarAgendaEvent`, `ProfileUsage`, `FleetUsageResponse`, `ScheduledJob`, `BatchScheduleRequest`, `FolderMapping`, `FolderStatusResponse`, `FolderSyncResponse`, plus `detect_course_info()` and the hardcoded `COURSE_NOTEBOOK_IDS` / `DEFAULT_COURSE_NOTEBOOK_MAP`. |
| `config.py` | Environment configuration, Pro account routing, Gemini synthesis models, source limits, and file extension sets. |
| `tunnel.py` | Ephemeral Cloudflare Quick Tunnel orchestration, clipboard integration, and terminal ASCII QR code generator. |

### Frontend (`frontend/`)
| File | Description |
|---|---|
| `index.html` | Responsive dark-mode SPA styled with Tailwind CSS and custom glassmorphism. |
| `fleet.js` / `fleet.css` | Native bulk generation/download dialog, folder previews and saved batch controls. |
| `app.js` | Reactive event handling, search filtering, study tabs, account editor form, keyboard shortcuts, markdown rendering, usage quota display, scheduler queue panel, and PDF export. |
| `style.css` | Custom animations, spatial glassmorphism, badge themes, and scrollbars. |

### Tests (`tests/`)
| File | Description |
|---|---|
| `test_api.py` | Automated tests for profile management, editing, renaming, and notebook listing. |
| `test_study_filter.py` | Unit tests for course code extraction and study categorization. |
| `test_cross_synthesis.py` | Verification of multi-notebook synthesis workflow and error handling. |
| `test_shortcuts.py` | Automated tests for keyboard shortcuts and modal triggers. |
| `test_bugs_regression.py` | Regression test suite for quota failover, session pinning, and process stability. |
| `test_loading_states.py` | UI loading and synchronization indicator validation. |

### Scripts & Tools
| File | Description |
|---|---|
| `scripts/scaffold_iv_ii_folders.py` | Deterministic academic folder scaffolder and syllabus extractor for Year IV Part II. |
| `scripts/batch_setup_iv_ii.py` | Multi-account fleet batch provisioner for IV-II core notebooks (EX756, CE752, EX758, CT751). |
| `sync.ps1` / `sync.bat` | Unified Git synchronization, secret scanner, and auto-commit engine. |
| `launch.ps1` / `launch.bat` | Local desktop launcher with Dev Drive ReFS optimization. |
| `launch_remote.bat` | Remote launcher with automatic Cloudflare HTTPS tunneling. |
| `setup_tailscale.ps1` | Automated Tailscale mesh network configuration. |
| `deploy_cloud_run.ps1` / `deploy_cloud_run.bat` | 1-click Google Cloud Run deployment. |

### Agents & Skills (`.agents/skills/`)
| Skill | Description |
|---|---|
| `academic-notebook-architect` | End-to-end procedural workflow for scaffolding academic repositories, extracting syllabi, authoring high-yield study hubs with KaTeX formulas and exam traps, and multi-account NotebookLM provisioning. |
| `super-nlm` | Core operational skill for Super-NLM multi-account rotation, queries, and studio batch generation. |
| `super-nlm-downloads` | Automated studio artifact downloader and LocalSend network sharing companion. |

### Data (`data/`)
| File | Description |
|---|---|
| `profiles.json` | Persisted Google account profiles (id, displayName, email, tier, color, isDefaultPro, status). |
| `notebooks_cache.json` | Cached notebook metadata across all profiles (title, source_count, course_code, is_study, etc.). |
| `folder_mappings.json` | Notebook-to-folder mappings with type, path, scan settings, and last scanned timestamp. |
| `scheduled_jobs.json` | Persisted job queue for studio artifact generation (survives restarts). |
| `dsap_guide.md` | Course reference guide for CT704 Digital Signal Analysis and Processing. |
| `telecom_guide.md` | Course reference guide & exam traps for EX756 / EX703 Telecommunications. |
| `epp_guide.md` | Legal statutes & ethics case study guide for CE752 Engineering Professional Practice. |
| `ees_guide.md` | Renewable energy & PV system sizing numerical cheat sheet for EX758 Energy, Environment and Society. |
| `is_guide.md` | Architecture, Balanced Scorecard & MapReduce cheat sheet for CT751 Information Systems. |

