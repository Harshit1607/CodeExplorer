# CodeExplorer

**Understand an unfamiliar GitHub repository in minutes.** CodeExplorer analyzes a GitHub repository (public, or private with your own access token) and turns it into an interactive dashboard: dependency and call graphs, a layered architecture view, ready-to-run Quick Start commands, an AI architecture report, and a chat that answers questions from the repository's own code, with citations you can check.

**Live demo:** <https://code-explorer-rouge.vercel.app>

The repository is the only source of truth. Static analysis comes from real parsers (tree-sitter) and the project's manifests. The AI features get code retrieved from the repository, and every answer links back to the files and lines it used.

---

## Features

### Analysis and visualizations
- **Streaming analysis.** Results stream to the browser over Server-Sent Events (SSE), and each tab fills in as its stage finishes. A progress bar and activity log show the clone, scan, analysis and indexing as they happen.
- **Multi-language parsing.** tree-sitter parsers for **Python, JavaScript/TypeScript, Java, Rust and C/C++** extract exact functions, classes, imports and call sites. Go, Ruby, PHP, C#, Swift, Kotlin, Scala, Vue and Svelte get basic regex analysis.
- **Call graph.** Function-to-function edges come from parsed call sites. Nodes are class-qualified (`file::Class.method`), so same-named methods stay separate, and calls only resolve within the same language family. The graph also traces frontend `fetch`/`axios`/generated-SDK calls to backend routes (Express, FastAPI, Flask, Django, Spring, Actix, Rocket, Axum) and marks real database queries.
- **File dependency graph.** Imports are resolved per language: tsconfig `paths`, JS workspaces, Java packages, Rust `mod`/`use` and Cargo workspaces, and C/C++ `#include`. Circular dependencies are detected.
- **Layered architecture diagram.** Sub-projects (e.g. `backend/` and `frontend/`) are split into components, about 20 boxes at most, placed in layers and labelled with the frameworks each one uses.
- **Dependencies by ecosystem.** Reads pip / Poetry / uv / PDM / Pipfile, npm, Maven, Gradle, Cargo, CMake / Conan / vcpkg / Meson and Go modules, and detects frameworks and databases from runtime dependencies.
- **Quick Start.** Install / build / run / test commands for each project in the repo, picked from its lockfiles and wrappers (`uv`, `poetry`, `pnpm`, `bun`, `./mvnw`, `./gradlew`, `cargo`, CMake, …). Workspace members get their own card.
- **Overview, file tree, treemap, language breakdown, complexity ranking, key files and entry points**, plus a global search (Ctrl+K) across files, functions and classes.
- **Tests, examples, docs and generated code are separated from product code.** A shared path classifier keeps them from driving framework detection, key files, the architecture view or the AI report. The graphs hide them by default, with a toggle to show them.

### AI features (Groq)
- **AI architecture report** ("AI Insights" tab). It is written from retrieved code excerpts (entry points, key modules, routes, models, setup docs) plus repository metadata. Its `path:line` citations are checked against those excerpts, and only verified ones are linked to GitHub.
- **Repository chat (RAG).** Ask about the code, or how to set up, test and deploy the project. README, `docs/`, Dockerfile, compose files, CI workflows and Makefiles are indexed next to the code. Answers cite the exact files and line ranges they came from.
- **Semantic search.** Hybrid vector + keyword search over code, docs and config. Embeddings run locally with fastembed, so search needs no API key.

### Big repositories
- **Call graph served on demand.** The stream carries only a call-graph summary. The UI fetches paged function lists and bounded neighbourhoods from `/api/callgraph/...`, and long lists are virtualized, so large repositories stay responsive in the browser.
- **Analysis cache keyed by `owner/repo@commit`.** Finished analyses and chunk embeddings are stored in SQLite on disk. Re-analyzing an unchanged commit skips the clone, parsing and embedding, and a new commit only re-embeds the chunks that changed.
- **Leaner indexing.** Tests, generated files (e.g. `*.gen.ts`, `*_pb2.py`, `migrations/`, minified bundles) and vendored code stay out of the search index. Minified files and files over 1.5 MB are counted but not parsed.

### Private repositories
- **Bring your own token.** Open *Private repository? Use a GitHub access token* in the form and paste a GitHub personal access token. A [fine-grained token](https://github.com/settings/personal-access-tokens/new) limited to the repository, with read-only **Contents** and **Metadata** permissions, is enough.
- **The token is only used to read the repository.** It is sent once, in the body of `POST /api/analyze/start`, used for that analysis's GitHub metadata request and clone (instead of the server's `GITHUB_TOKEN`), then dropped. It never goes in a URL, a log line, a stream event or the clone's git config: git gets it as an HTTP header through environment variables. The browser keeps it in memory only (a reload forgets it), and *Clear token* removes it. Reloading the page reconnects to a running analysis; once the server has forgotten that analysis, you are asked to start it again with your token (it is never restarted without one).
- **Private analyses stay private.** They are never cached or shared with other sessions, and chat, search and the call graph reach them only through the analysis's unguessable session id. As with any analysis, code excerpts are sent to Groq for the AI report and chat.

### Safe to host
- Per-client rate limits, a cap on concurrent analyses, a repository size cap, a clone timeout, a request body limit and a CORS allow-list. Analyses nobody is watching any more are cancelled. See [docs/TechSpecs.md §9](docs/TechSpecs.md#9-rate-limiting--abuse-protection).
- git never uses the server's own credentials, so without a token only public repositories can be analyzed (and cached).

### Several people at once
- **A waiting line instead of "try again later".** When every analysis slot is busy, new analyses wait in line and the page shows each person's position. They start automatically.
- **One run per commit.** With the analysis cache enabled, people who open the same repository while it is being analyzed get that run's progress and results instead of a second clone, parse and embedding.
- **Responsive while busy.** All analyses share one small thread pool, search is about 10x cheaper, and big cached analyses load without freezing other requests, so chat, search and status stay fast while analyses run. When the shared Groq quota is used up, chat says so at once, with the time to wait.

---

## How it works

```
 Browser (React + Vite)                         Server (FastAPI)
 ┌──────────────────────────┐   SSE stream    ┌───────────────────────────────────────────────┐
 │ RepositoryInput          │ ◄────────────── │ GET /api/analyze/stream                        │
 │  + GitHub token (private)│ ── POST ──────► │ POST /api/analyze/start (with a token)         │
 │ useAnalysis (EventSource)│                 │   streaming_pipeline.py                        │
 │ 13 result tabs           │                 │   1. git ls-remote → analysis cache hit?       │
 │                          │   JSON APIs     │   2. GitHub metadata, shallow git clone        │
 │ CallGraph ───────────────┼───────────────► │   3. parallel scan (tree-sitter / regex)       │
 │ Chat / Search ───────────┼───────────────► │   4. deep analysis: imports, call graph,       │
 └──────────────────────────┘                 │      architecture, manifests, Quick Start      │
                                              │   5. AI report (Groq), grounded in retrieved   │
                                              │      code                                      │
                                              │   ‖  search index (fastembed) builds alongside │
                                              │ /api/callgraph · /api/chat · /api/search       │
                                              │ SQLite analysis cache (server/.cache/analysis) │
                                              └───────────────────────────────────────────────┘
```

1. The client opens an SSE connection to `GET /api/analyze/stream?repo=<github url>`. The URL is normalized to `https://github.com/<owner>/<repo>`. With an access token (private repositories), the client first sends the URL and token to `POST /api/analyze/start`, which starts the analysis and returns its session id; the SSE connection then follows that session.
2. The server looks up the current commit with `git ls-remote`. If `owner/repo@commit` is cached, the stored results are replayed and the search index is rebuilt from cached embeddings. With the analysis cache enabled, someone else analyzing that commit right now is shown instead. Analyses made with a token skip this step and are never shared.
3. Otherwise it fetches GitHub metadata, waits for a free analysis slot if all are busy (streaming its place in line), shallow-clones the repository into a temporary directory (progress streamed live), and scans files on a thread pool shared by all analyses, streaming file metrics, the file tree and languages.
4. Deep analysis then produces key files, frameworks/databases/dependencies, the file dependency graph, the call graph, the architecture diagram and the Quick Start commands.
5. Meanwhile the code is chunked along symbols and embedded locally. The AI report waits for that index, up to `AI_REPORT_INDEX_WAIT_SECONDS`, then is written from retrieved excerpts.
6. The clone is deleted. Sessions live in memory with a TTL, so chat, search and call-graph queries reuse the server-side data. The finished analysis is written to the cache, unless it was made with a token.

For the full event list, endpoints and component details, see [docs/TechSpecs.md](docs/TechSpecs.md).

---

## Tech stack

| | |
|---|---|
| **Frontend** | Vite 5, React 18, TypeScript, Tailwind CSS, D3.js v7 (graphs, treemap), ReactFlow (architecture), Recharts (charts), Axios + EventSource (HTTP / SSE) |
| **Backend** | FastAPI + Uvicorn, `git` + GitPython, tree-sitter (Python, JS/TS, Java, Rust, C/C++) with `ast`/regex fallback, fastembed + numpy (local embeddings, `BAAI/bge-small-en-v1.5`), Groq API (chat and AI report, default model `openai/gpt-oss-120b`), SSE |
| **Storage** | In-memory sessions (TTL-evicted); SQLite analysis + embedding cache on disk with an LRU size budget |

---

## Getting started

### Prerequisites
- Python 3.10+ (3.11+ recommended; `pyproject.toml` / `Cargo.toml` parsing uses `tomllib`)
- Node.js 18+
- Git (the server shells out to `git` for clones and `git ls-remote`)
- A free [Groq API key](https://console.groq.com) for chat and the AI report. Everything else works without it.

### 1. Clone

```bash
git clone https://github.com/Harshit1607/CodeExplorer.git
cd CodeExplorer
```

### 2. Server (FastAPI, port 8000)

```bash
cd server
python -m venv venv
source venv/bin/activate          # Windows: venv\Scripts\activate
pip install -r requirements.txt   # includes tree-sitter grammars and fastembed
cp .env.example .env              # then set GROQ_API_KEY
uvicorn app.main:app --reload
```

The API runs at <http://localhost:8000>, with interactive docs at <http://localhost:8000/docs>. `server/start.sh` and `server/start.bat` do the same once the venv exists. On first start the embedding model is downloaded to `server/.cache/fastembed`.

### 3. Client (Vite, port 3000)

```bash
cd client
npm install
cp .env.example .env.local        # VITE_API_URL=http://localhost:8000
npm run dev
```

Open <http://localhost:3000>, paste a public repository URL (e.g. `https://github.com/pallets/flask`) and click **Analyze Repository**.

For step-by-step setup, verification and troubleshooting, see **[SETUP.md](SETUP.md)**.

### Configuration

Server settings are read from `server/.env`. [`server/.env.example`](server/.env.example) documents every one with its default. All are optional except `GROQ_API_KEY`. The ones you are most likely to touch:

| Variable | Default | Purpose |
|---|---|---|
| `GROQ_API_KEY` | – | Required for chat and the AI report |
| `GROQ_MODEL` | `openai/gpt-oss-120b` | Groq model used for chat and the report |
| `GITHUB_TOKEN` | – | Raises the GitHub API limit (60 req/h without it). Recommended for shared deployments, because the repo size cap needs GitHub metadata. Used for metadata only, never for cloning, and not for analyses made with a user's token |
| `CORS_ALLOWED_ORIGINS` | *(localhost only)* | Comma-separated browser origins allowed to call the API |
| `RATE_LIMIT_ENABLED` | `true` | Per-client limits (`RATE_LIMIT_ANALYZE`, `RATE_LIMIT_CHAT`, `RATE_LIMIT_SEARCH`) |
| `RATE_LIMIT_PROXY_HOPS` | `0` | Set to the number of trusted reverse proxies in front of the server |
| `MAX_CONCURRENT_ANALYSES` / `MAX_QUEUED_ANALYSES` | `3` / `10` | Analyses running at once; further ones wait in line (people see their position) up to the second number, then are refused |
| `ANALYSIS_WORKERS` | `2` | Threads for analysis CPU work, shared by all running analyses (more don't help: parsing holds Python's interpreter lock) |
| `GROQ_MAX_RETRIES` | `0` | Retries of failed Groq requests. With `0`, a used-up shared quota is reported at once ("try again in N s") instead of each person waiting out the retries |
| `MAX_REPO_SIZE_MB` / `CLONE_TIMEOUT_SECONDS` | `1500` / `300` | Refuse huge repositories; kill slow clones |
| `ANALYSIS_CACHE_ENABLED` / `ANALYSIS_CACHE_DIR` / `ANALYSIS_CACHE_MAX_MB` | `true` / `server/.cache/analysis` / `2048` | The `owner/repo@commit` cache |
| `VECTOR_SEARCH_ENABLED` / `MAX_INDEX_CHUNKS` | `true` / `10000` | Local embedding index and its size bound |

The client has a single setting, `VITE_API_URL` in `client/.env.local` (default `http://localhost:8000`).

---

## Running tests

```bash
cd server
pip install -r requirements-dev.txt
pytest
```

The pytest suite (`server/tests/`) covers:
- a mini-project per language run through the full analyzer
- analysis quality (path classification, call-graph edges, architecture, workspace Quick Starts)
- big-repo support (call-graph queries, the analysis cache, indexing filters)
- docs/config indexing and AI-report grounding
- GitHub URL normalization
- security and server guards (CORS, body limits, rate limits, size caps, clone handling)
- private repositories (the token never reaches URLs, logs, events or git config; private analyses never reach the cache; the tokenless flow is unchanged)
- several people at once (waiting line, shared runs of the same commit, shared thread pool, shared AI quota), plus a small run of the load harness

To see how the server copes with several people at once, run the load harness. It starts the real server with local fixture repositories, a fake embedding model and a mock Groq (no network or API key needed), simulates people starting analyses, using chat and search, and opening the same repository at the same time, then reports refusals, queue positions, latency, event-loop lag, duplicated work and thread/memory peaks:

```bash
cd server
python -m loadtest.harness          # --quick for a smoke run, --help for sizes
```

For the client, `npm run lint` runs ESLint and `npm run build` type-checks and bundles into `client/dist/`.

---

## Deployment

The [live demo](https://code-explorer-rouge.vercel.app) serves the client from Vercel, and its `VITE_API_URL` points at a separately deployed FastAPI backend. To deploy your own:

- **Client:** build `client/` with `npm run build` and serve `client/dist/` from any static host (e.g. Vercel with `client` as the root directory). Set `VITE_API_URL` to the backend URL at build time.
- **Server:** run `uvicorn app.main:app --host 0.0.0.0 --port 8000` with **a single worker**: sessions, vector indexes and rate limits live in process memory. The host needs `git` installed. Set:
  - `GROQ_API_KEY`
  - `CORS_ALLOWED_ORIGINS=<your client origin>`
  - `GITHUB_TOKEN`
  - `RATE_LIMIT_PROXY_HOPS=1` (or however many proxies sit in front) when behind a reverse proxy
  
  Point `ANALYSIS_CACHE_DIR` at persistent storage if you want the cache to survive restarts.

More detail: [SETUP.md → Production Deployment](SETUP.md#production-deployment) and [docs/TechSpecs.md §9](docs/TechSpecs.md#9-rate-limiting--abuse-protection).

---

## API overview

| Endpoint | Purpose |
|---|---|
| `GET /api/analyze/stream?repo=&session_id=[&reconnect=1]` | Start or reconnect to an analysis (SSE); `reconnect=1` only reconnects |
| `POST /api/analyze/start` | Start an analysis with a GitHub access token (private repositories); returns the session id to stream |
| `GET /api/analyze/{session_id}/status` | Pipeline and search-index status |
| `GET /api/callgraph/{session_id}/functions` · `/node` · `/neighbourhood` | Paged, searchable call-graph queries |
| `POST /api/chat` | Retrieval-augmented Q&A with sources |
| `POST /api/search` · `GET /api/search/status` | Hybrid code search and index status |
| `GET /api/health` | Health check |

Parameters and event payloads are in [docs/TechSpecs.md §6](docs/TechSpecs.md#6-api-endpoints).

---

## Project structure

```
CodeExplorer/
├── client/                     # Vite + React dashboard
│   ├── src/
│   │   ├── App.tsx             # Layout, progress bar, activity log
│   │   ├── components/         # Result tabs (CallGraph, RepoChat, AIReportSection, QuickStartGuide, …)
│   │   ├── hooks/useAnalysis.ts# SSE client and analysis state
│   │   ├── lib/                # GitHub URL helpers, path filters
│   │   └── context/            # Dark / light theme
│   └── .env.example            # VITE_API_URL
├── server/                     # FastAPI backend
│   ├── app/
│   │   ├── main.py             # App, CORS, body limit, routers
│   │   ├── api/                # analyze (SSE), callgraph, chat, search
│   │   ├── core/               # config, rate limiting, CORS, body limit
│   │   └── services/
│   │       ├── streaming_pipeline.py   # clone → scan → analysis → AI report, SSE events
│   │       ├── analysis_queue.py       # shared admission queue for fresh analyses
│   │       ├── source_parser.py        # tree-sitter symbols, imports, call sites
│   │       ├── code_analyzer.py        # static analysis orchestration, call graph
│   │       ├── import_resolver.py      # import → file resolution per language
│   │       ├── project_manifests.py    # dependencies + Quick Start commands
│   │       ├── architecture_service.py # layered architecture diagram
│   │       ├── path_classifier.py      # primary / test / example / docs / generated
│   │       ├── analysis_cache.py       # SQLite cache by owner/repo@commit
│   │       ├── call_graph_query.py     # call-graph query endpoints
│   │       ├── code_chunker.py, doc_files.py, vector_index.py, semantic_search.py
│   │       ├── rag_retriever.py, chat_service.py         # RAG chat
│   │       └── ai_analyzer.py, report_grounding.py       # AI architecture report
│   ├── tests/                  # pytest suite
│   ├── loadtest/               # concurrent-load harness and local fixtures
│   ├── .env.example            # every server setting, with defaults
│   ├── requirements.txt
│   └── requirements-dev.txt
├── docs/
│   ├── PRD.md                  # Product requirements
│   └── TechSpecs.md            # Technical specification
└── SETUP.md                    # Detailed setup, troubleshooting, deployment
```

---

## Limitations

- GitHub repositories only. Private ones need a personal access token pasted into the form (there is no "Sign in with GitHub"); no saved history
- Single server worker (in-memory sessions, indexes and rate limits); only the analysis cache persists
- Chat and the AI report see a bounded slice of retrieved code (`CHAT_CONTEXT_CHARS`, `AI_REPORT_CODE_CHARS`) to fit the Groq free tier, and share its quota
- Go, C#, Kotlin and the other regex-analyzed languages get less precise symbols and edges than the tree-sitter languages

Planned directions are listed in [docs/PRD.md §8](docs/PRD.md#8-future-scope).

---

## Documentation

- [SETUP.md](SETUP.md): detailed setup, troubleshooting and production notes
- [docs/PRD.md](docs/PRD.md): product requirements
- [docs/TechSpecs.md](docs/TechSpecs.md): architecture, API, analysis capabilities, limits
- [client/README.md](client/README.md): frontend details
