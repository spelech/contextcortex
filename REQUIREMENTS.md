# Software Requirements Specification: ContextCortex (v2.29.1) <!-- x-release-please-version -->

> **Note:** This document is automatically generated and verified against the live test suite by `scripts/generate_requirements.py` and `tests/backend/test_requirements_sync.py`.

**Test Verification Baseline:** **1452 Automated Tests** (1088 Pytest Backend + 314 Vitest Frontend + 50 Playwright E2E).

---

## 1. System Vision & Architecture Scope

ContextCortex provides high-precision, syntax-aware semantic and lexical retrieval over source code repositories, markdown notes, architecture documents, API route graphs, and system documentation. It features a modular, sub-500 LOC architecture, dual MCP transports, bounded pagination and modular MCP resource templates, pluggable vector store backends (pgvector, Qdrant & ChromaDB), background auto-sync pollers, multi-provider webhooks, ADR tracking, managed local storage file uploads, unified ingestion catalog exploration, and an interactive visual topology explorer in a React 19 administrative dashboard.

```
┌────────────────────────────────────────────────────────────────────────────────┐
│                          Clients & Consumers Layer                             │
│  ┌─────────────────────────────────────────┐  ┌─────────────────────────────┐  │
│  │   AI Coding Assistants (MCP Clients)    │  │     Human Administrators    │  │
│  │ Cursor • Antigravity • Claude • VS Code │  │   React 19 Admin Dashboard  │  │
│  └────────────────────┬────────────────────┘  └──────────────┬──────────────┘  │
└───────────────────────┼──────────────────────────────────────┼─────────────────┘
                        │ JSON-RPC (SSE / HTTP)                │ REST API
┌───────────────────────▼──────────────────────────────────────▼─────────────────┐
│                     FastAPI Application Gateway & Web Server                   │
│  ┌─────────────────────────────────────────┐  ┌─────────────────────────────┐  │
│  │    FastMCP 2.0.0+ Server Engine         │  │   FastAPI Admin REST Router │  │
│  │    • SSE Transport (/sse, /messages/)   │  │   • app/api/routers/        │  │
│  │    • Streamable HTTP (/mcp)             │  │   • repos, storage, catalog │  │
│  │    • 19 Bounded Tools & Repo Resources  │  │   • webhooks, search, logs  │  │
│  └────────────────────┬────────────────────┘  └──────────────┬──────────────┘  │
└───────────────────────┼──────────────────────────────────────┼─────────────────┘
                        │                                      │
┌───────────────────────▼──────────────────────────────────────▼─────────────────┐
│                          Core Modular Services Layer                           │
│  ┌────────────────────┐ ┌────────────────────┐ ┌────────────────────────────┐  │
│  │ app.services.      │ │ app.services.      │ │ app.services.              │  │
│  │ git_manager        │ │ chunking.*         │ │ embeddings & search        │  │
│  │ GitHub, GitLab,    │ │ Multi-Lang + COBOL │ │ Dense (BGE-Small / API)    │  │
│  │ Gitea, Bitbucket   │ │ Routes & Calls     │ │ Sparse (BM25) + RRF        │  │
│  └──────────┬─────────┘ └──────────┬─────────┘ └──────────────┬─────────────┘  │
│  ┌──────────▼─────────┐ ┌──────────▼─────────┐ ┌──────────────▼─────────────┐  │
│  │ app.services.      │ │ app.services.      │ │ app.services.              │  │
│  │ indexing.*         │ │ topology.*         │ │ local_storage, poller, adr │  │
│  │ git/local syncers  │ │ graph & details    │ │ incremental index & storage│  │
│  └──────────┬─────────┘ └──────────┬─────────┘ └──────────────┬─────────────┘  │
└─────────────┼──────────────────────┼──────────────────────────┼────────────────┘
              │                      │                          │
┌─────────────▼──────────────────────▼──────────────────────────▼────────────────┐
│                            Storage & Vector Layer                              │
│  ┌─────────────────────────────────────────┐  ┌─────────────────────────────┐  │
│  │ Relational DB (PostgreSQL / SQLite WAL) │  │ Pluggable Vector Store      │  │
│  │ • Repositories, Vault, Local Storage    │  │ (app.services.vector_store) │  │
│  │ • AST Symbols, Routes, Relationships    │  │ • pgvector, Qdrant, ChromaDB│  │
│  │ • Architecture ADRs & Sync Configs      │  │ • DATA_DIR/storage tree     │  │
│  └─────────────────────────────────────────┘  └─────────────────────────────┘  │
└────────────────────────────────────────────────────────────────────────────────┘
```

---

## 2. Mermaid Data Models & Entity Relationship Diagrams (ERD)

### 2.1 SQLite Relational Data Model (ERD)

The persistent cache database (`index_cache.db`) runs SQLite in WAL mode with auto-migrations and indexing support.

```mermaid
erDiagram
    GIT_REPOSITORIES {
        int id PK "Primary Key (Auto-Increment)"
        string name UK "Unique repository alias"
        string url "Git clone URL (HTTP / HTTPS)"
        string branch "Branch to track (e.g. main, master)"
        string provider "github | gitlab | gitea | bitbucket | generic"
        string auth_user "Optional auth username (e.g. oauth2)"
        string auth_token "Optional repo-specific override token"
        string commit_sha "Latest indexed commit SHA"
        string status "pending | syncing | synced | error"
        string last_error "Error message if sync failed"
        string last_synced "ISO-8601 Timestamp of last sync"
        int enabled "1 = Active, 0 = Disabled"
        int auto_sync_enabled "1 = Periodic auto-sync active, 0 = Disabled"
        int auto_sync_interval "Auto-sync polling interval in minutes"
        string webhook_secret "Optional HMAC secret token for webhook triggers"
        datetime added_at "Creation timestamp"
    }

    GIT_HOST_CREDENTIALS {
        int id PK "Primary Key (Auto-Increment)"
        string host UK "Host domain or IP:Port"
        string provider "gitlab | gitea | github | bitbucket | generic"
        string auth_user "Optional default user (e.g. oauth2)"
        string auth_token "Access token / password"
        datetime added_at "Creation timestamp"
    }

    INDEXED_PATHS {
        int id PK "Primary Key (Auto-Increment)"
        string path UK "Absolute local filesystem path"
        string type "directory | file"
        int recursive "1 = Recursive scan, 0 = Top-level"
        int enabled "1 = Active, 0 = Disabled"
        string category "architecture | guides | notes | general"
        string repo "Assigned repository alias"
        datetime added_at "Creation timestamp"
    }

    INDEXED_FILES {
        string filepath PK "File path (relative to repo or absolute)"
        string repo "Repository or vault alias"
        string doc_type "code | doc"
        string language "python | typescript | c_sharp | cobol | markdown | etc."
        string commit_sha "Commit SHA when indexed"
        real mtime "Filesystem last modified timestamp"
        string hash "Content SHA-256 hash"
    }

    AST_SYMBOLS {
        int id PK "Primary Key (Auto-Increment)"
        string repo "Repository alias"
        string filepath "Relative file path"
        string kind "class | function | method | record | program_definition | paragraph"
        string name "Symbol identifier name"
        string full_symbol "Qualified symbol path"
        string signature "Function / Method parameter signature"
        int start_line "1-indexed start line"
        int end_line "1-indexed end line"
        string language "Language grammar identifier"
    }

    AST_RELATIONSHIPS {
        int id PK "Primary Key (Auto-Increment)"
        string repo "Repository alias"
        int source_symbol_id "Parent symbol ID"
        string source_filepath "Source relative file path"
        string source_symbol "Source symbol name"
        string target_symbol "Target referenced symbol"
        string relationship_type "CALLS | IMPORTS | EXTENDS | IMPLEMENTS"
        int line_number "Line number of relation"
    }

    API_ROUTES {
        int id PK "Primary Key (Auto-Increment)"
        string repo "Repository alias"
        string filepath "File path where route is defined"
        string framework "FastAPI | Express | Flask | Gin | Axum | ASP.NET"
        string http_method "GET | POST | PUT | DELETE | PATCH | *"
        string path_pattern "Normalized URL path template (e.g. /api/users/{id})"
        string handler_symbol "Handler function/method name"
        int start_line "1-indexed start line"
        int end_line "1-indexed end line"
    }

    API_CLIENT_CALLS {
        int id PK "Primary Key (Auto-Increment)"
        string repo "Repository alias"
        string filepath "File path containing client invocation"
        string http_method "Inferred HTTP method or *"
        string url_pattern "Invoked URL path or pattern"
        string caller_symbol "Enclosing function / method"
        int line_number "Line number of invocation"
    }

    ARCHITECTURE_ADRS {
        int id PK "Primary Key (Auto-Increment)"
        string repo "Repository alias"
        string adr_number "Sequential identifier (e.g. 0001, ADR-002)"
        string title "ADR Title"
        string status "proposed | accepted | rejected | deprecated | superseded"
        string date "ISO date string or extracted record date"
        string filepath "Relative file path"
        string context "Background and context statement"
        string decision "Architectural decision statement"
        string consequences "Positive/negative consequence notes"
        string raw_content "Full raw markdown content"
    }

    FILE_SUMMARIES {
        string filepath PK "Relative file path"
        string repo "Repository alias"
        string title "Extracted title or basename"
        string folder "Parent directory name"
        string category "Documentation category"
        string tags "JSON array of tags"
        string headings "JSON array of headings"
        string keywords "JSON array of extracted keywords"
        real mtime "Modification timestamp"
    }

    SYSTEM_METADATA {
        string key PK "github_token | gitlab_token | gitea_token | vector_backend | auto_sync_interval | auto_sync_secret"
        string value "String configuration value"
    }

    GIT_REPOSITORIES ||--o{ INDEXED_FILES : "contains"
    GIT_REPOSITORIES ||--o{ AST_SYMBOLS : "declares"
    GIT_REPOSITORIES ||--o{ AST_RELATIONSHIPS : "traces"
    GIT_REPOSITORIES ||--o{ API_ROUTES : "exposes"
    GIT_REPOSITORIES ||--o{ API_CLIENT_CALLS : "invokes"
    GIT_REPOSITORIES ||--o{ ARCHITECTURE_ADRS : "documents"
    GIT_REPOSITORIES ||--o{ FILE_SUMMARIES : "summarizes"
    INDEXED_PATHS ||--o{ INDEXED_FILES : "contains"
    INDEXED_FILES ||--o{ AST_SYMBOLS : "defines"
    INDEXED_FILES ||--o| FILE_SUMMARIES : "has metadata"
```

---

### 2.2 Pluggable Vector Store Data Model (pgvector, Qdrant & ChromaDB)

```mermaid
classDiagram
    class VectorStore {
        <<abstract>>
        +ensure_collection() bool
        +upsert_documents(documents) bool
        +search_dense(query_vector, limit, filter_repo, filter_doc_type) List~VectorSearchResult~
        +search_hybrid(query_text, query_dense, query_sparse, limit, filter_repo, filter_doc_type) List~VectorSearchResult~
        +delete_by_path(filepath, repo) bool
        +delete_by_repo(repo) bool
        +get_stats() Dict
    }

    class QdrantVectorStore {
        +QdrantClient client
        +String collection_name
        +DenseVectorParams (384d, Cosine)
        +SparseVectorParams (BM25)
        +upsert_documents()
        +search_hybrid()
    }

    class ChromaVectorStore {
        +ClientAPI client
        +Collection collection
        +upsert_documents()
        +search_dense()
        +search_hybrid()
    }

    class VectorDocument {
        +String id "UUID5(namespace, repo:filepath#index)"
        +String text
        +List~Float~ dense_vector [384 floats]
        +Map~Int,Float~ sparse_vector [BM25 indices and weights]
        +Map~String,Any~ metadata
    }

    VectorStore <|-- QdrantVectorStore
    VectorStore <|-- ChromaVectorStore
    VectorStore ..> VectorDocument : operates on
```

---

## 3. Comprehensive Functional Requirements (FR)

### FR-1: Model Context Protocol (FastMCP 2.0.0+) Architecture
- **FR-1.1 (Dual Transports)**: The server MUST support dual MCP transports simultaneously: Server-Sent Events (SSE) mounted at `/sse` with POST message routing at `/messages/`, and Streamable HTTP bidirectional JSON-RPC transport endpoint at `/mcp`.
- **FR-1.2 (Lifespan & Session Registry)**: The server MUST maintain an active session registry to dispatch list change notifications (`send_tool_list_changed`, `send_resource_list_changed`, `send_prompt_list_changed`) to connected clients when indexing updates occur.
- **FR-1.3 (JSON-RPC Schema Compliance)**: All tool definitions, parameter schemas, resource templates, and prompt descriptions MUST adhere strictly to the Model Context Protocol 2024-11-05 / 2025 specification.

### FR-2: FastMCP Consolidated 10-Tool Agent Surface (+ Gated `manage`)
- **FR-2.1 (`search`)**: MUST execute calibrated hybrid (Dense + BM25) searches across code (`scope='code'`), documentation (`scope='docs'`), or both (`scope='all'`) with configurable `dense_weight`, `mode`, `limit` (`1..25`), `offset`, and `max_snippet_chars`, returning bounded chunks, line ranges, decomposed scores, AST symbol signatures, and clickable Git permalinks.
- **FR-2.2 (`find_symbol`)**: MUST perform sub-50ms exact and prefix symbol lookups against SQLite/PostgreSQL `ast_symbols` with `limit`/`offset` pagination without vector search overhead.
- **FR-2.3 (`read_file`)**: MUST support reading bounded 1-based line ranges (`has_more`, `next_start_line`) from disk or reconstructed vector chunks, and returning deduplicated structural AST outlines (`outline_only=True`, classes, methods, COBOL paragraphs/sections, signatures, start/end lines) with `limit`/`offset` pagination.
- **FR-2.4 (`list_repositories`)**: MUST return registered Git repositories (with provider tags, commit SHAs, and sync status), monitored local paths, and local storage inventory, optionally including paginated file paths (`include_files=True`, `limit`/`offset`) or vector store health/models/counts (`include_status=True`).
- **FR-2.5 (`get_architecture`)**: MUST synthesize high-level codebase architecture including detected entry points, primary language distributions, core directories, framework components, hub symbols, and active architectural decision records.
- **FR-2.6 (`find_routes`)**: MUST return backend HTTP endpoint routes (`kind='handlers'`), outbound HTTP client invocations (`kind='callers'`), or both (`kind='both'`) parsed across frameworks (FastAPI, Express, Flask, Gin, Axum, ASP.NET, React `fetch`/Axios, C# `HttpClient`) with specificity matching and `limit`/`offset` pagination.
- **FR-2.7 (`trace_path`)**: MUST trace AST symbol calls, JSX usages, DI interface-to-implementation edges, COBOL `PERFORM`/`CALL`/`COPY` chains, imports, inheritance, and cross-repo API client-to-route connections using bounded BFS graph traversal.
- **FR-2.8 (`grep_code`)**: MUST perform deterministic literal and regular expression pattern matching across one or all indexed repositories (with an in-process ripgrep fast path when all target repos exist on disk), supporting path glob filtering, context lines, per-line truncation caps, and enclosing AST symbol coordinates.
- **FR-2.9 (`diagnose_issue`)**: MUST perform forensic triage of Python, C#/.NET, TS/JS/React, and COBOL/CICS stack traces, error logs, and bug descriptions by resolving stack frames to AST symbols, matching routes and error literals, and retrieving semantic code candidates.
- **FR-2.10 (`execute_script`)**: MUST execute sandboxed Code Mode async JavaScript bodies calling ContextCortex tools (`await tools.<tool>(args)`) in one round trip within configured timeout, call count, and memory bounds.
- **FR-2.11 (`manage`, gated by `MCP_ENABLE_WRITE_TOOLS=true`)**: When `MCP_ENABLE_WRITE_TOOLS=true` (disabled by default so the default tool surface remains 10 tools), MUST support background repository synchronization (`action='sync_repo'`) and local storage CRUD/preview (`upload`, `replace`, `delete`, `read`, `preview`) with editor/viewer RBAC enforcement.

### FR-3: Dynamic Resources & Paginated Resource Templates
- **FR-3.1 (Dynamic Catalog Resource & Repo Templates)**: MUST expose compact `knowledge://catalog/summary` plus modular repository resource templates (`knowledge://repo/{repo}/summary`, `architecture`, `files/{page}`, `routes/{page}`, `adrs`) and `contextcortex://code-mode/sdk.d.ts`.
- **FR-3.2 (Prompt: `search_infrastructure_docs`)**: MUST provide a prompt template guiding agents to run `search(scope='docs')`, inspect `knowledge://repo/{repo}/adrs`, and read files.
- **FR-3.3 (Prompt: `find_implementation_symbol`)**: MUST provide a prompt template assisting agents in locating symbol declarations, outlines (`read_file(..., outline_only=True)`), and call paths across repositories.

### FR-4: Universal Multi-Provider Git Ingestion Engine
- **FR-4.1 (Multi-Provider Detection & Support)**: MUST detect and support repositories from GitHub, GitLab (Cloud & Self-Hosted), Gitea/Forgejo, Bitbucket, and Generic Git HTTP/HTTPS with custom ports.
- **FR-4.2 (Ephemeral Shallow Cloning & Zero Disk Bloat)**: MUST clone via `--depth 1 --branch <branch> --single-branch` into temporary directories and delete the cloned files immediately after AST extraction and vector upserts unless persistent shallow clone is configured.
- **FR-4.3 (Remote SHA Change Tracking)**: MUST query remote commit SHAs via `git ls-remote` and skip redundant cloning when the remote SHA matches the local SQLite database (unless `force=True`).
- **FR-4.4 (Provider-Exact Permalinks)**: MUST construct valid deep links to specific lines of code across all providers (GitHub, GitLab, Gitea, Bitbucket).
- **FR-4.5 (Credential Masking & URL Sanitization)**: MUST redact all access tokens and passwords from log files, console output, and API responses (e.g. `https://***github.com/...`).

### FR-5: Multi-Tier Authentication & Credential Vault Hierarchy
- **FR-5.1 (Resolution Hierarchy)**: Ingestion MUST resolve credentials in strict priority order: 1. Repo Override → 2. Host Vault → 3. Global DB Tokens → 4. Environment Variables.
- **FR-5.2 (Host Credential Vault CRUD)**: MUST provide REST APIs (`GET/POST/DELETE /admin/api/settings/hosts`) to manage self-hosted domain credentials with provider types, auth users, and masked tokens.

### FR-6: Multi-Language Tree-sitter & COBOL AST Syntax Chunking
- **FR-6.1 (11+ Language AST Parsing)**: MUST parse code across Python, TypeScript/TSX/JavaScript, C#, COBOL (`.cbl`, `.cob`, `.cpy`), Go, Rust, C/C++, Java, Ruby, and PHP along structural node boundaries while excluding compiled/minified asset bundles.
- **FR-6.2 (1-Indexed Line Ranges & Exact Signatures)**: Chunks MUST preserve exact 1-indexed start and end line ranges, signatures, and parent scope identifiers.
- **FR-6.3 (Relationship & Route Extraction)**: MUST extract symbol relationships (`CALLS`, `IMPORTS`, `INHERITS`, `IMPLEMENTS`) and REST API route definitions / HTTP client calls into SQLite relational tables.

### FR-7: Contextual Markdown & Fallback Chunking
- **FR-7.1 (Hierarchical Markdown Breadcrumbs)**: Markdown chunks MUST preserve heading hierarchies (`# Title > ## Section > ### Subsection`) in chunk payloads to maintain semantic context during vector retrieval.
- **FR-7.2 (Frontmatter Extraction)**: MUST extract YAML frontmatter metadata (title, category, tags) and index them in `file_summaries` and vector payloads.
- **FR-7.3 (Line-Based Fallback)**: Plain text, configuration, or unsupported file formats MUST be chunked using sliding line windows with configurable overlap.

### FR-8: Pluggable Multi-Backend Vector Retrieval Engine
- **FR-8.1 (Supported Vector Backends)**: MUST support PostgreSQL 16 (pgvector), Qdrant (Embedded and Remote) and ChromaDB (Embedded persistent and Remote client) as interchangeable storage engines.
- **FR-8.2 (Calibrated Hybrid Fusion & RRF)**: Hybrid search queries MUST fuse dense semantic vectors and sparse lexical search rankings using calibrated linear weights (`dense_weight`, default `0.5`) and RRF (`k = 60`).
- **FR-8.3 (Deterministic UUID5 Point Identification)**: MUST generate deterministic chunk UUIDs from `{repo}:{filepath}#{index}` for atomic, idempotent upserts and updates.
- **FR-8.4 (Runtime Provider Switching)**: MUST support dynamic vector backend switching via `POST /admin/api/settings/vector-store/switch` with health checking and live schema verification.

### FR-9: Codebase & Dependency Topology Graph Engine
- **FR-9.1 (Graph Topology API)**: `GET /admin/api/graph/topology` MUST return bounded graph nodes and edges (`IMPORTS`, `CALLS`, `DEFINES`, `HANDLES`, `ROUTES_TO`) with compiled-bundle filtering, depth, limit, view type, and root node BFS filtering.
- **FR-9.2 (Node Details API)**: `GET /admin/api/graph/node-details` MUST return detailed symbol signatures, code snippets, incoming/outgoing neighbor connections, and Git permalinks.

### FR-10: Architecture Decision Records (ADR) & High-Level Architecture
- **FR-10.1 (ADR Parsing & Storage)**: MUST parse ADR markdown files conforming to MADR or Nygard templates and index them in `architecture_adrs` with status lifecycle tracking (`draft`, `accepted`, `rejected`, `superseded`).
- **FR-10.2 (Architecture Synthesis)**: MUST analyze repository entry points, language distributions, directory summaries, and route inventories to construct high-level architecture overviews.

### FR-11: Background Poller Daemon & Multi-Provider Webhook Ingestion
- **FR-11.1 (Background Poller Daemon)**: Ingestion daemon MUST poll enabled repositories at configurable intervals, check remote commit SHAs via `git ls-remote`, and trigger background indexing only on SHA updates.
- **FR-11.2 (Multi-Provider Webhook Ingestion)**: `POST /api/webhooks/{provider}` MUST authenticate incoming webhook payloads from GitHub (`X-Hub-Signature-256`), GitLab (`X-Gitlab-Token`), Gitea (`X-Gitea-Signature`), and Bitbucket with HMAC verification, triggering instantaneous repository syncs upon push events.

### FR-12: REST Administration APIs & Subrouter Hierarchy
- **FR-12.1 (Modular Subrouters)**: REST APIs MUST be organized into dedicated FastAPI subrouters under `app/api/routers/` (`repositories.py`, `settings.py`, `ai_settings.py`, `graph.py`, `auth.py`, `storage.py`, `ingestion.py`) and top-level modules (`webhooks.py`, `routes.py`).
- **FR-12.2 (Complete CRUD & Search Endpoints)**: Full repository management, local path indexing, local storage file management, ingestion catalog querying, directory browsing, vector/embedding settings switching, diagnostic logs, and live search tester endpoints.

### FR-13: React 19 Single Page Administrative Dashboard
- **FR-13.1 (Tab Navigation & Responsive Layout)**: Single page dashboard supporting desktop and mobile drawer navigation across Overview, Topology, Navigator, Git Repositories, Local Paths, Local Storage, Ingestion Catalog, Search & Inspector, Settings, and Diagnostics & Logs.
- **FR-13.2 (Modular Component Architecture)**: Dedicated modular component tree under `frontend/src/components/` with multi-language badges/grammars and all production source files strictly `<= 500` lines.

### FR-14: Interactive Visual Topology Explorer
- **FR-14.1 (Interactive Force Canvas)**: Interactive SVG/Canvas graph visualization with zoom, pan, drag physics, minimap, view type toggling (`FILES`, `SYMBOLS`, `ROUTES`, `FULL`), and depth selection.
- **FR-14.2 (Slide-Over Inspector Drawer)**: Interactive drawer displaying symbol signatures, line ranges, incoming/outgoing relationship trees, and Git permalinks.

### FR-15: Diagnostics & Live In-Memory Log Buffers
- **FR-15.1 (Ring Buffer Logging)**: In-memory 500-event log buffer with level filtering (ALL, INFO, WARNING, ERROR, DEBUG), keyword search, and exception traceback viewer drawer.

### FR-16: Managed Local Storage Option & Real-Time Incremental Indexing
- **FR-16.1 (Safe Path Resolution & Traversal Defense)**: MUST strictly sanitize relative file paths using canonical directory containment checks (`os.path.commonpath([resolved, root]) == root`), rejecting `..`, absolute paths, leading slashes, and null bytes (`\x00`).
- **FR-16.2 (Real-Time AST & Vector Indexing on Upload/Replace)**: File uploads/replacements MUST immediately trigger semantic boundary chunking, Tree-sitter AST extraction, dense/sparse embeddings, vector store upsert (`upsert_points`), and relational records upsert in `indexed_files`, `file_summaries`, and `ast_symbols`.
- **FR-16.3 (Clean File Deletion & Purging)**: File deletions MUST remove the physical file from disk, delete all associated chunk vectors from the active vector store, and remove metadata from relational tables.
- **FR-16.4 (Directory Tree Hierarchy)**: MUST expose hierarchical directory tree inspection (`GET /admin/api/storage/tree`) returning directory structures, file sizes, modification timestamps, and total counts.

### FR-17: Unified Ingestion Catalog (`list_repositories` & `/admin/api/ingestion/catalog`)
- **FR-17.1 (Multi-Source Unified Inventory)**: MUST aggregate all ingested data sources across Git repositories, monitored local directories, and managed local storage files.
- **FR-17.2 (Granular Multi-Dimensional Filtering)**: MUST support filtering by `source_type` (`all`, `git`, `monitored_path`, `local_storage`), `repo`, `path_prefix`, `file_extension`, `include_files`, `include_status`, `limit`, and `offset`.
- **FR-17.3 (MCP & REST API Parity)**: MUST provide identical catalog inspection capabilities via FastMCP tool (`list_repositories`) and REST endpoint (`GET /admin/api/ingestion/catalog`) protected by `Role.VIEWER`.

### FR-18: Enterprise Private-CA Gateways & Restricted-Network Deployment
- **FR-18.1 (Versioned Gateway URLs & Custom Request Headers)**: MUST preserve custom OpenAI-compatible gateway URL paths (such as `/api/v3`) across model discovery, embeddings, file summarization, and PDF vision OCR, and MUST inject CR/LF-validated JSON headers (`LLM_EXTRA_HEADERS`) without allowing custom headers to override resolved `Authorization` bearer credentials.
- **FR-18.2 (Dual-Phase Private CA Bootstrap)**: MUST install custom PEM CA certificates (`certs/*.crt` / `EXTRA_CA_CERTS_DIR`) into the container trust store at both build time (`Dockerfile`, `Dockerfile.overlay`) and runtime (`docker-entrypoint.sh`) with stale-certificate cleanup and fail-closed verification.
- **FR-18.3 (Private Mirror & Image-Overlay Builds)**: MUST support parameterized internal Debian/apt (`APT_MIRROR`), npm (`NPM_REGISTRY`), and PyPI (`PIP_INDEX_URL`, `PIP_EXTRA_INDEX_URL`, `PIP_TRUSTED_HOST`) mirrors as well as verified local image overlays (`docker-compose.enterprise.yml`).

---

## 4. Non-Functional Requirements (NFR)

- **NFR-1 (Performance & Latency Budgets)**: AST symbol lookup response latency `< 50 ms`; Hybrid vector search query latency `< 150 ms` on CPU.
- **NFR-2 (Zero Disk Bloat & Memory Efficiency)**: Ephemeral shallow cloning MUST leave 0 MB residual cloned files on disk; FastEmbed model memory ≤ 1.2 GB RAM.
- **NFR-3 (Security & Credential Sanitization)**: Personal access tokens, OAuth tokens, and passwords MUST NEVER appear in cleartext in logs, console output, URLs, or client API payloads.
- **NFR-4 (Reliability & Concurrency)**: SQLite database MUST operate in WAL mode; Vector store schemas MUST automatically auto-heal/upgrade on startup.
- **NFR-5 (Failure Isolation)**: Failure to sync an individual repository MUST NOT abort other repositories or crash the server.
- **NFR-6 (Codebase Modularity & File Size Floor)**: All individual Python (`app/`, `scripts/`) and non-test TypeScript/React (`frontend/src/`) source code files and classes MUST remain at or under 500 lines of code (`≤ 500 LOC`) with semantic role-based naming.
- **NFR-7 (Test Quality & Coverage Floor)**: Backend statement coverage `≥ 85%`; Frontend line coverage `≥ 85%`; 100% Playwright E2E pass rate.

---

## 5. Requirement-to-Test Traceability Matrix

| Requirement ID | Requirement Description | Implementation Files | Backend Pytest Modules | Frontend Vitest & E2E Suites |
| :--- | :--- | :--- | :--- | :--- |
| **FR-1** | FastMCP 2.0 Dual Transport Architecture | `app/mcp/mcp_server.py`, `app/mcp/tools.py` | `test_mcp_v2.py`, `test_mcp_ping.py`, `test_indexer_sync.py` | E2E Spec 1 |
| **FR-2** | FastMCP 10-Tool Agent Surface (+ Gated `manage`) | `app/mcp/tools.py`, `app/mcp/handlers/*` | `test_mcp_pagination_and_resources.py`, `test_db_and_tools.py`, `test_trace_path.py`, `test_mcp_storage_tools.py`, `test_grep_code.py`, `test_diagnostics_and_services_multilang.py` | E2E Specs 1, 8 |
| **FR-3** | Dynamic Resources, Repo Templates & Prompts | `app/mcp/handlers/resource_handlers.py`, `app/mcp/tools.py` | `test_mcp_pagination_and_resources.py`, `test_mcp_v2.py` | E2E Spec 1 |
| **FR-4** | Universal Multi-Git Provider Ingestion | `app/services/git_manager.py`, `app/services/indexing/*` | `test_multi_git_providers.py`, `test_git_manager.py`, `test_indexer_edge_cases.py` | `GitRepoManager.test.tsx`, E2E Specs 2, 3, 4, 5, 16, 18 |
| **FR-5** | Multi-Tier Credential Vault & Hierarchy | `app/services/database/credentials.py`, `app/services/git_manager.py` | `test_multi_git_providers.py`, `test_db_and_tools.py` | `Settings.test.tsx`, E2E Specs 10, 11 |
| **FR-6** | Multi-Language + COBOL AST Syntax & Routes | `app/services/chunking/*` | `test_cobol_ast_and_linking.py`, `test_multilanguage_cs_ts_py.py`, `test_chunker_languages.py`, `test_api_route_discovery.py` | `MultiLanguageAndRebuildFlow.test.tsx`, E2E Spec 8 |
| **FR-7** | Markdown Breadcrumbs & Fallbacks | `app/services/chunking/text_chunker.py` | `test_chunker.py`, `test_chunker_languages.py` | `SearchInspector.test.tsx`, E2E Spec 8 |
| **FR-8** | Pluggable Multi-Backend Vector Retrieval | `app/services/vector_store/*`, `app/services/search.py` | `test_vector_store_qdrant.py`, `test_vector_store_chroma.py`, `test_pgvector_store.py`, `test_diagnostics_and_services_multilang.py` | `Settings.test.tsx`, `SearchInspector.test.tsx`, E2E Specs 8, 9 |
| **FR-9** | Codebase & Dependency Topology Graph | `app/services/topology/*`, `app/api/routers/graph.py` | `test_topology_graph.py`, `test_admin_ui_api_consistency.py`, `test_trace_path.py` | `TopologyExplorer.test.tsx`, E2E Specs 25, 26 |
| **FR-10** | Architecture ADRs & System Synthesis | `app/services/adr.py`, `app/services/architecture.py`, `app/services/database/adrs.py` | `test_architecture_adr.py` | `SearchInspector.test.tsx` |
| **FR-11** | Auto-Sync Poller Daemon & Webhooks | `app/services/poller.py`, `app/api/webhooks.py`, `app/services/database/sync_config.py` | `test_poller.py`, `test_webhooks.py`, `test_auto_sync_api.py`, `test_auto_sync_db.py` | `GitRepoManager.test.tsx`, `Settings.test.tsx`, E2E Specs 22, 23, 24 |
| **FR-12** | Administrative REST APIs & Subrouters | `app/api/routes.py`, `app/api/routers/*`, `app/services/litellm_service.py`, `app/services/llm_client.py` | `test_admin_ui_api_consistency.py`, `test_api_routes.py`, `test_storage_api_routes.py`, `test_litellm_service.py` | `Overview.test.tsx`, `DiagnosticsViewer.test.tsx`, E2E Specs 1-26 |
| **FR-13** | React 19 Single Page Admin Dashboard | `frontend/src/*`, `frontend/src/components/*` | `test_admin_ui_api_consistency.py` | `App.test.tsx`, `MultiLanguageAndRebuildFlow.test.tsx`, `Settings.test.tsx`, E2E Specs 1-26 |
| **FR-14** | Interactive Visual Topology Explorer UI | `frontend/src/TopologyExplorer.tsx`, `frontend/src/components/topology/*` | `test_admin_ui_api_consistency.py` | `TopologyExplorer.test.tsx`, E2E Specs 25, 26 |
| **FR-15** | Diagnostics & Live In-Memory Log Viewer | `app/services/logger.py`, `frontend/src/DiagnosticsViewer.tsx` | `test_diagnostic_logger.py`, `test_diagnostics_and_services_multilang.py` | `DiagnosticsViewer.test.tsx`, E2E Specs 13, 21 |
| **FR-16** | Managed Local Storage & Incremental Indexing | `app/services/local_storage.py`, `app/api/routers/storage.py` | `test_local_storage_service.py`, `test_local_storage_indexing.py`, `test_mcp_storage_tools.py`, `test_storage_api_routes.py` | `LocalStorageManager.test.tsx` |
| **FR-17** | Unified Ingestion Catalog Explorer | `app/api/routers/ingestion.py`, `app/mcp/handlers/repo_handlers.py` | `test_mcp_pagination_and_resources.py`, `test_mcp_storage_tools.py`, `test_storage_api_routes.py` | `IngestionCatalogViewer.test.tsx` |
| **FR-18** | Enterprise Private-CA Gateways & Mirror Builds | `app/services/llm_client.py`, `app/services/litellm_service.py`, `docker-entrypoint.sh`, `Dockerfile`, `Dockerfile.overlay`, `docker-compose.enterprise.yml` | `test_llm_client.py`, `test_litellm_service.py`, `test_docker_entrypoint.py`, `test_docker_orchestration.py` | `Settings.test.tsx` |
| **NFR-1** | Performance & Latency Budgets | `app/services/database/connection.py`, `app/services/search.py` | `test_db_and_tools.py`, `test_search.py` | E2E Specs 8, 9 |
| **NFR-2** | Zero Disk Bloat & Memory Efficiency | `app/services/git_manager.py`, `app/services/embeddings.py` | `test_git_manager.py`, `test_indexer_and_embeddings.py` | E2E Specs 2, 3 |
| **NFR-3** | Credential Sanitization in Logs/APIs | `app/services/git_manager.py`, `app/api/routers/*` | `test_multi_git_providers.py`, `test_api_routes.py` | `Settings.test.tsx`, E2E Specs 10, 11 |
| **NFR-4** | SQLite WAL & Vector Store Auto-Healing | `app/services/database/*`, `app/services/vector_store/*`, `docker-entrypoint.sh` | `test_db_and_tools.py`, `test_vector_store_manager.py`, `test_docker_orchestration.py`, `test_docker_entrypoint.py` | E2E Spec 1 |
| **NFR-5** | Sync Failure Isolation | `app/services/indexing/*` | `test_indexer_edge_cases.py`, `test_indexer_sync.py` | `GitRepoManager.test.tsx`, E2E Spec 5 |
| **NFR-6** | Codebase Modularity & File Size Floor (`≤ 500 LOC`) | `app/`, `scripts/`, `frontend/src/` | `test_engineering_style_guardrails.py` | Sub-500 LOC & Semantic Naming Guardrail |
| **NFR-7** | Test Quality & Coverage Floors | Entire Test Suite | `pytest` (700+ tests, 88%+ cov) | `vitest` (334 tests, 87%+ cov), `playwright` (26 tests) |

---

## 6. Parsed Test Suite Inventory

### 6.1 Backend Python Tests

#### `tests/backend/test_ai_gateway_settings.py` (2 tests)
- `test_ai_gateway_settings_lifecycle` - _Verify OpenAI-compatible AI Gateway configuration lifecycle and masking._
- `test_openai_api_env_var_defaults` - _Verify OPENAI_API_URL and OPENAI_API_KEY take precedence as initial defaults._

#### `tests/backend/test_api_route_discovery.py` (6 tests)
- `test_path_normalization_and_matching`
- `test_fastapi_route_parsing`
- `test_express_route_parsing_with_middleware`
- `test_csharp_controller_routes`
- `test_client_call_detection`
- `test_multi_repo_contract_linking_and_mcp_tools`

#### `tests/backend/test_api_routes.py` (19 tests)
- `test_api_get_stats_with_keywords`
- `test_api_get_stats_error`
- `test_api_stats_field_names`
- `test_api_repos_crud`
- `test_api_repos_error_handlers`
- `test_api_paths_crud`
- `test_api_paths_error_handlers`
- `test_api_settings_token`
- `test_api_settings_token_error`
- `test_api_search_test`
- `test_api_search_test_error`
- `test_api_reindex`
- `test_api_reindex_force_passes_force_to_full_indexing`
- `test_api_browse_dir`
- `test_api_browse_dir_error`
- `test_api_logs_endpoints`
- `test_api_logs_error_handlers`
- `test_api_embedding_settings`
- `test_api_embedding_settings_errors`

#### `tests/backend/test_api_vector_store.py` (16 tests)
- `test_api_get_vector_store_success` - _Test retrieving active vector store configuration and stats._
- `test_api_get_vector_store_error` - _Test GET /admin/api/vector-store error handling._
- `test_api_test_vector_store_valid_embedded` - _Test dry-run validation with valid embedded Qdrant configuration._
- `test_api_test_vector_store_valid_chroma` - _Test dry-run validation with valid embedded Chroma configuration._
- `test_api_test_vector_store_invalid_provider` - _Test dry-run validation with unsupported provider._
- `test_api_test_vector_store_remote_missing_url` - _Test dry-run validation with remote mode but missing URL._
- `test_api_test_vector_store_unreachable_remote_qdrant` - _Test POST /admin/api/vector-store/test fails for unreachable remote Qdrant._
- `test_api_test_vector_store_unreachable_remote_chroma` - _Test POST /admin/api/vector-store/test fails for unreachable remote Chroma._
- `test_api_test_vector_store_exception` - _Test dry-run validation when unexpected exception occurs._
- `test_api_switch_vector_store_success` - _Test switching vector store backend and triggering re-indexing._
- `test_api_switch_vector_store_invalid_provider` - _Test switching to an unsupported provider returns 400._
- `test_api_switch_vector_store_exception` - _Test handling of unexpected exception during switch._
- `test_api_get_stats_uses_vector_store` - _Test that GET /admin/api/stats queries the vector store adapter._
- `test_api_delete_repo_uses_vector_store` - _Test that DELETE /admin/api/repos/{id} calls delete_by_repo on the vector store._
- `test_mcp_handle_index_status_details` - _Test that handle_list_repositories(include_status=True) includes provider, mode, location, collection, and counts._
- `test_mcp_handle_index_status_chroma` - _Test handle_list_repositories(include_status=True) after switching to Chroma._

#### `tests/backend/test_application_logging_setup.py` (5 tests)
- `test_indexer_info_reaches_stdout_and_diagnostic_buffer`
- `test_configure_application_logging_is_idempotent`
- `test_third_party_info_is_not_printed`
- `test_log_level_env_controls_application_level`
- `test_resolve_log_level`

#### `tests/backend/test_architecture_adr.py` (6 tests)
- `test_entry_point_detection_heuristics`
- `test_language_distribution_and_token_limit`
- `test_madr_nygard_markdown_ingestion`
- `test_adr_state_transitions`
- `test_mcp_get_architecture_tool`
- `test_mcp_adrs_resource_and_tool_surface`

#### `tests/backend/test_ast_relationships.py` (4 tests)
- `test_python_relationship_extraction`
- `test_ts_js_relationship_extraction`
- `test_go_rust_csharp_relationship_extraction`
- `test_deletion_and_foreign_key_cascades`

#### `tests/backend/test_chunker_languages.py` (18 tests)
- `test_language_detection`
- `test_get_tree_sitter_parser_caching_and_fallbacks`
- `test_extract_symbols_unsupported_language`
- `test_extract_symbols_parser_parse_exception`
- `test_go_ast_extraction`
- `test_rust_ast_extraction`
- `test_typescript_and_tsx_ast_extraction`
- `test_java_ast_extraction`
- `test_csharp_ast_extraction`
- `test_cpp_and_c_ast_extraction`
- `test_ruby_and_php_ast_extraction`
- `test_large_function_subchunking`
- `test_code_without_ast_symbols`
- `test_get_file_outline_helper`
- `test_markdown_chunking_with_subchunks`
- `test_markdown_chunking_with_nested_headings_and_empty`
- `test_call_extraction_constructors_and_generics`
- `test_toplevel_call_source_symbol_preservation`

#### `tests/backend/test_db_and_tools.py` (14 tests)
- `test_db_path_and_init`
- `test_db_init_seeding_vault`
- `test_db_init_seeding_errors`
- `test_db_metadata_errors`
- `test_db_init_and_metadata`
- `test_token_sources`
- `test_handle_search_code_and_docs_real_integration` - _Real un-mocked verification of handle_search_code and handle_search_docs MCP tools._
- `test_handle_find_symbol`
- `test_handle_get_file_outline`
- `test_handle_list_repositories`
- `test_handle_sync_repository`
- `test_handle_sync_repository_forces_local_path_repo`
- `test_catalog_summary`
- `test_custom_prompt_handlers`

#### `tests/backend/test_diagnostic_logger.py` (4 tests)
- `test_ring_buffer_logging`
- `test_ring_buffer_exception_traceback`
- `test_ring_buffer_emit_exception_handling`
- `test_logs_api_routes`

#### `tests/backend/test_diagnostics.py` (12 tests)
- `test_parse_stack_frames_python`
- `test_parse_stack_frames_typescript_node`
- `test_parse_stack_frames_csharp`
- `test_parse_stack_frames_java`
- `test_parse_stack_frames_go_rust`
- `test_extract_diagnostic_signals`
- `test_resolve_stack_frames_with_db` - _Verifies stack frame resolution against a real SQLite database and real file on disk, prioritizing production callers and file-scoped callees._
- `test_match_routes_and_callers` - _Verifies route and caller matching against a real SQLite database while excluding test routes._
- `test_match_symbols_and_exceptions` - _Verifies exception and symbol matching against a real SQLite database._
- `test_diagnose_issue_natural_language` - _Verifies diagnose_issue functions on natural-language user reports with symbol extraction and hybrid search._
- `test_handle_diagnose_issue_mcp`
- `test_diagnose_issue_registered_on_mcp_server`

#### `tests/backend/test_git_commits_history.py` (4 tests)
- `test_extract_recent_commits_unit`
- `test_format_git_commit_url`
- `test_sync_single_git_repo_commits_and_pruning`
- `test_rest_api_patch_retain_commits`

#### `tests/backend/test_git_manager.py` (38 tests)
- `TestGitManager::test_get_env_token`
- `TestGitManager::test_normalize_git_url`
- `TestGitManager::test_build_authenticated_url`
- `TestGitManager::test_sanitize_url_for_logging`
- `TestGitManager::test_mask_token`
- `TestGitManager::test_format_git_permalink`
- `TestGitManager::test_get_remote_head_sha_success`
- `TestGitManager::test_get_remote_head_sha_fallback_head`
- `TestGitManager::test_get_remote_head_sha_failure`
- `TestGitManager::test_get_remote_head_sha_exception`
- `TestGitManager::test_shallow_clone_repo_success`
- `TestGitManager::test_shallow_clone_repo_failure`
- `TestGitManager::test_shallow_clone_repo_exception`
- `TestGitManager::test_cleanup_repo_dir_exception`
- `TestGitManager::test_cleanup_repo_dir_removes_readonly_files`
- `TestGitManager::test_shallow_clone_incremental_fetch_failure_recovers_with_fresh_clone`
- `TestGitManager::test_check_github_rate_limit_success`
- `TestGitManager::test_check_github_rate_limit_non_200`
- `TestGitManager::test_check_github_rate_limit_exception`
- `test_get_env_token`
- `test_normalize_git_url`
- `test_build_authenticated_url`
- `test_sanitize_url_for_logging`
- `test_mask_token`
- `test_format_git_permalink`
- `test_get_remote_head_sha_success`
- `test_get_remote_head_sha_fallback_head`
- `test_get_remote_head_sha_failure`
- `test_get_remote_head_sha_exception`
- `test_shallow_clone_repo_success`
- `test_shallow_clone_repo_failure`
- `test_shallow_clone_repo_exception`
- `test_cleanup_repo_dir_exception`
- `test_cleanup_repo_dir_removes_readonly_files`
- `test_shallow_clone_incremental_fetch_failure_recovers_with_fresh_clone`
- `test_check_github_rate_limit_success`
- `test_check_github_rate_limit_non_200`
- `test_check_github_rate_limit_exception`

#### `tests/backend/test_git_progress.py` (10 tests)
- `test_job_dataclass_defaults_and_to_dict`
- `test_tracker_singleton`
- `test_tracker_job_lifecycle`
- `test_tracker_finish_job_with_error`
- `test_tracker_log_ring_buffer_limit`
- `test_tracker_job_reset`
- `test_tracker_cancellation`
- `test_tracker_snapshots`
- `test_tracker_nonexistent_repo_safe_handling`
- `test_tracker_subscription_and_broadcast`

#### `tests/backend/test_git_sync_api.py` (8 tests)
- `test_get_sync_status_single_repo_found`
- `test_get_sync_status_single_repo_not_found`
- `test_get_sync_status_all_repos`
- `test_cancel_sync_endpoint_success`
- `test_cancel_sync_endpoint_not_syncing_or_invalid`
- `test_sse_stream_initial_snapshot_and_headers`
- `test_sse_stream_live_events_and_unsubscription`
- `test_sse_stream_keep_alive_ping`

#### `tests/backend/test_git_syncer_progress.py` (7 tests)
- `test_git_syncer_reports_stages_up_to_date`
- `test_git_syncer_clone_failure`
- `test_git_syncer_full_5_stage_sync`
- `test_git_syncer_cancellation_during_stage_4`
- `test_git_syncer_nonexistent_repo`
- `test_git_progress_tracker_pending_cancellation`
- `test_git_syncer_failure_stops_producer_keeps_error_status_and_only_counts_persisted_files` - _Issues #179 & #180: Verifies that when batch 2 fails in the persist stage:
1. The producer stops before reading all remaining files and logs no 'No such file or directory' after temp_dir cleanup.
2. Only batch 1 files (actually saved to DB) are counted in processed_files and logged as 'Ingested'.
3. sync-status remains 'error' matching the repository table record._

#### `tests/backend/test_health_check_status.py` (12 tests)
- `test_api_stats_reports_healthy_when_store_is_healthy`
- `test_api_stats_reports_unhealthy_when_store_fails`
- `test_api_stats_reports_healthy_with_real_embedded_store` - _Verify /admin/api/stats health check against a real embedded Qdrant vector store without mocks._
- `test_api_stats_healthy_empty_db_returns_zeros` - _Verify that a healthy, empty database returns status 200 with legitimate zero counts._
- `test_api_stats_missing_table_returns_error` - _Verify that missing table in relational database produces 500 error rather than success-shaped zero counts._
- `test_api_stats_postgres_reproduction_surfaces_metadata_failure` - _Reproduce #45 PostgreSQL scenario: metadata failure surfaces 500 error instead of 200 zero counts._
- `test_main_app_favicon_and_root_redirect` - _Verify root app redirect, favicon routes, and static asset handling._
- `test_health_endpoints_cheap_liveness` - _Verify GET /health and /healthz return cheap liveness HTTP 200 responses._
- `test_readiness_endpoint_success` - _Verify GET /ready and aliases return HTTP 200 when database schema is initialized._
- `test_readiness_endpoint_missing_schema` - _Verify GET /ready returns HTTP 503 when required schema tables are missing._
- `test_readiness_split_database_failure` - _Verify split-database scenario (#45) where direct connection targets empty DB and fails readiness._
- `test_readiness_sanitized_public_response` - _Verify public readiness response never leaks credentials, host details, or raw stack traces._

#### `tests/backend/test_indexer_and_embeddings.py` (26 tests)
- `test_embeddings_generation`
- `test_empty_embeddings_batches`
- `test_api_embeddings_mode`
- `test_sparse_embeddings_failures`
- `test_init_embeddings_fallbacks`
- `test_offline_missing_assets_no_unexpected_outbound_requests` - _Asserts that when local assets are missing and fallback is disabled, no outbound requests occur and RuntimeError is raised on embedding attempts._
- `test_chunk_uuid_consistency`
- `test_extract_keywords`
- `test_ensure_collection`
- `test_ensure_collection_failure`
- `test_dynamic_catalog_description`
- `test_dynamic_catalog_description_error`
- `test_process_file_content_doc`
- `test_process_file_content_doc_corrupt_frontmatter`
- `test_process_file_content_code`
- `test_sync_local_paths`
- `test_sync_local_paths_default_vault_fallback`
- `test_sync_local_paths_exceptions`
- `test_run_full_indexing`
- `test_run_full_indexing_concurrency`
- `test_notify_list_changed_empty`
- `test_notify_list_changed_session_error`
- `test_trigger_list_changed_notification`
- `test_detect_system_resources_and_cgroups`
- `test_embedding_db_config_get_set`
- `test_update_embedding_config`

#### `tests/backend/test_indexer_edge_cases.py` (11 tests)
- `test_sync_single_git_repo_not_found`
- `test_sync_single_git_repo_unchanged_sha`
- `test_sync_single_git_repo_clone_error`
- `test_sync_single_git_repo_full_success`
- `test_sync_single_git_repo_file_parse_error`
- `test_sync_single_git_repo_qdrant_purge_error`
- `test_sync_single_git_repo_unexpected_exception`
- `test_notify_list_changed`
- `test_ensure_collection_delegation`
- `test_catalog_summary_truncation`
- `test_get_prompt_unknown_error`

#### `tests/backend/test_indexing_status_flag.py` (6 tests)
- `test_is_indexing_is_a_function_backed_by_the_lock`
- `test_stats_reports_is_indexing_true_during_full_run`
- `test_is_indexing_false_again_when_run_completes`
- `test_sync_and_reindex_return_409_while_indexing`
- `test_sync_dispatches_when_idle`
- `test_poller_defers_while_full_run_holds_lock`

#### `tests/backend/test_mcp_tool_routing.py` (4 tests)
- `test_server_publishes_routing_instructions`
- `test_instructions_name_every_default_tool`
- `test_routing_list_starts_with_diagnose_issue_for_bug_reports`
- `test_lookup_tool_descriptions_point_to_diagnose_issue`

#### `tests/backend/test_mcp_v2.py` (9 tests)
- `test_fastmcp_tools_registered`
- `test_fastmcp_resources_and_prompts`
- `test_fastmcp_tool_execution`
- `test_fastmcp_resource_read`
- `test_fastmcp_prompt_get`
- `test_fastmcp_streamable_http_transport`
- `test_search_code_with_dense_weight_and_score_breakdown`
- `test_search_code_empty_and_missing_ast_boundaries`
- `test_search_docs_with_dense_weight_and_score_breakdown`

#### `tests/backend/test_multi_git_providers.py` (10 tests)
- `test_detect_git_provider`
- `test_build_authenticated_url_multi_provider`
- `test_sanitize_url_for_logging_multi_scheme`
- `test_git_host_credentials_vault_crud`
- `test_effective_git_token_hierarchy`
- `test_host_credentials_api_endpoints`
- `test_host_credentials_api_query_failure_and_empty_success`
- `test_multi_token_settings_api`
- `test_process_file_content_with_custom_provider`
- `test_sync_single_git_repo_triggers_notification`

#### `tests/backend/test_navigator_router.py` (10 tests)
- `test_db`
- `test_api_get_navigator_tree_all`
- `test_api_get_navigator_tree_specific_repo`
- `test_api_get_navigator_tree_not_found`
- `test_api_get_file_outline_success`
- `test_api_get_file_outline_empty`
- `test_api_get_symbol_impact_success`
- `test_api_get_symbol_impact_not_found`
- `test_api_get_omni_search_symbols_and_files`
- `test_navigator_tree_has_no_empty_folder_root` - _Verify get_navigator_tree sanitizes URI schemes and never produces empty name root folders._

#### `tests/backend/test_navigator_service.py` (12 tests)
- `test_db`
- `test_navigator_tree_construction`
- `test_navigator_tree_all_repos`
- `test_navigator_tree_nonexistent_repo`
- `test_navigator_tree_empty_existing_repo`
- `test_file_outline_retrieval`
- `test_file_outline_with_route_mapping_and_cleaning`
- `test_symbol_impact_retrieval`
- `test_symbol_impact_not_found`
- `test_no_outgoing_calls_in_callers`
- `test_class_symbol_impact_aggregation`
- `test_real_codebase_symbol_extraction_and_navigation`

#### `tests/backend/test_schemas.py` (4 tests)
- `test_code_symbol_creation`
- `test_search_request_defaults`
- `test_search_request_dense_weight_boundaries`
- `test_search_request_search_mode_boundaries`

#### `tests/backend/test_search.py` (2 tests)
- `test_execute_hybrid_search_empty_query`
- `test_execute_hybrid_search_end_to_end_real` - _Validates REAL hybrid retrieval and AST symbol enrichment without mocking
get_vector_store, get_db_connection, or execute_hybrid_search.
Asserts both Markdown and PDF docs are matched under doc_type='doc', and
code results are enriched with signature/kind/ast_symbol_id from SQLite._

#### `tests/backend/test_topology_graph.py` (13 tests)
- `test_topology_graph_files_view` - _Test topology graph construction for files view._
- `test_topology_graph_symbols_view` - _Test topology graph construction for symbols view._
- `test_topology_graph_routes_view` - _Test topology graph construction for routes view._
- `test_topology_graph_full_view` - _Test topology graph construction for full view._
- `test_topology_cross_repo_all` - _Test cross-repo topology with repo='__all__' including cross-repo client routes._
- `test_topology_root_node_bfs` - _Test BFS traversal focused on a root node with depth limit._
- `test_topology_invalid_repo_404` - _Test 404 response when querying a non-existent repository._
- `test_topology_api_endpoint` - _Test REST API GET /admin/api/graph/topology endpoint._
- `test_node_details_symbol` - _Test GET /admin/api/graph/node-details for symbol node._
- `test_node_details_file` - _Test GET /admin/api/graph/node-details for file node._
- `test_node_details_route` - _Test GET /admin/api/graph/node-details for route node._
- `test_node_details_not_found` - _Test 404 response for invalid node id._
- `test_topology_performance_benchmark` - _Test performance benchmark ensuring graph construction of 500+ items executes quickly._

#### `tests/backend/test_trace_path.py` (6 tests)
- `test_direct_and_mutual_recursion_termination`
- `test_depth_clamping_and_limit_truncation`
- `test_database_query_performance`
- `test_trace_path_mcp_tool_execution`
- `test_cross_repo_boundary_resolution` - _Unit tests verifying cross-repo boundary resolution:
- Tracing a backend handler symbol in repo_b includes external_callers from repo_a via api_routes <-> api_client_calls matching.
- Tracing a client symbol in repo_a includes external_handlers in repo_b, while keeping AST BFS expansion scoped to repo_a._
- `test_trace_path_over_http_transport`

#### `tests/backend/test_vector_store_base.py` (7 tests)
- `test_cannot_instantiate_abstract_vector_store` - _Verify VectorStore is an ABC and cannot be instantiated directly._
- `test_incomplete_subclass_cannot_be_instantiated` - _Verify a subclass missing abstract methods cannot be instantiated._
- `test_concrete_subclass_can_be_instantiated` - _Verify concrete subclass implementing all methods works properly._
- `test_vector_document_creation_defaults` - _Verify VectorDocument creation with defaults._
- `test_vector_document_full_fields` - _Verify VectorDocument with all explicit fields._
- `test_vector_document_validation` - _Verify required field validation in VectorDocument._
- `test_vector_search_result_creation_and_payload` - _Verify VectorSearchResult creation and payload access._

#### `tests/backend/test_vector_store_chroma.py` (38 tests)
- `TestChromaVectorStoreInit::test_init_in_memory`
- `TestChromaVectorStoreInit::test_init_persistent_disk`
- `TestChromaVectorStoreInit::test_init_remote_success`
- `TestChromaVectorStoreInit::test_init_remote_unreachable_raises_error`
- `TestChromaVectorStoreInit::test_init_remote_fallback_to_persistent_on_error`
- `TestChromaVectorStoreInit::test_custom_injected_client`
- `TestChromaVectorStoreOperations::test_ensure_collection`
- `TestChromaVectorStoreOperations::test_upsert_vector_documents`
- `TestChromaVectorStoreOperations::test_upsert_chunked_batching`
- `TestChromaVectorStoreOperations::test_upsert_failure_handling_and_logging`
- `TestChromaVectorStoreOperations::test_upsert_dict_documents_auto_computes_vectors`
- `TestChromaVectorStoreOperations::test_upsert_dict_without_id_generates_uuid`
- `TestChromaVectorStoreOperations::test_upsert_handles_complex_metadata`
- `TestChromaVectorStoreOperations::test_search_dense`
- `TestChromaVectorStoreOperations::test_search_metadata_filtering`
- `TestChromaVectorStoreOperations::test_delete_by_path`
- `TestChromaVectorStoreOperations::test_delete_by_repo`
- `TestChromaVectorStoreOperations::test_get_capabilities_and_search_mode_validation`
- `TestChromaVectorStoreOperations::test_get_stats_and_health_check`
- `test_init_in_memory`
- `test_init_persistent_disk`
- `test_init_remote_success`
- `test_init_remote_unreachable_raises_error`
- `test_init_remote_fallback_to_persistent_on_error`
- `test_custom_injected_client`
- `test_ensure_collection`
- `test_upsert_vector_documents`
- `test_upsert_chunked_batching`
- `test_upsert_failure_handling_and_logging`
- `test_upsert_dict_documents_auto_computes_vectors`
- `test_upsert_dict_without_id_generates_uuid`
- `test_upsert_handles_complex_metadata`
- `test_search_dense`
- `test_search_metadata_filtering`
- `test_delete_by_path`
- `test_delete_by_repo`
- `test_get_capabilities_and_search_mode_validation`
- `test_get_stats_and_health_check`

#### `tests/backend/test_vector_store_manager.py` (38 tests)
- `TestDBVectorStoreSeeding::test_seed_defaults_when_env_empty`
- `TestDBVectorStoreSeeding::test_seed_from_environment_variables`
- `TestDBVectorStoreSeeding::test_seed_with_alt_env_vars`
- `TestDBVectorStoreSeeding::test_init_db_does_not_overwrite_existing_db_metadata`
- `TestDBVectorStoreSeeding::test_get_default_vector_storage_path_env_override`
- `TestVectorStoreManagerRetrieval::test_get_vector_store_qdrant_embedded`
- `TestVectorStoreManagerRetrieval::test_get_vector_store_chroma_embedded`
- `TestVectorStoreManagerRetrieval::test_get_vector_store_qdrant_remote`
- `TestVectorStoreManagerRetrieval::test_get_vector_store_chroma_remote`
- `TestVectorStoreManagerRetrieval::test_get_vector_store_force_reload`
- `TestVectorStoreManagerSwitching::test_switch_from_qdrant_to_chroma`
- `TestVectorStoreManagerSwitching::test_switch_validation_invalid_provider`
- `TestVectorStoreManagerSwitching::test_switch_validation_invalid_mode`
- `TestVectorStoreManagerSwitching::test_switch_validation_remote_without_url`
- `TestVectorStoreManagerSwitching::test_switch_failure_when_ensure_collection_fails`
- `TestVectorStoreManagerConfigAndHealth::test_get_vector_store_config`
- `TestVectorStoreManagerConfigAndHealth::test_get_vector_store_config_on_error`
- `TestVectorStoreManagerConfigAndHealth::test_test_connection_active_embedded` - _Verify test_connection succeeds on active embedded Qdrant store without file lock conflict._
- `TestVectorStoreManagerConfigAndHealth::test_switch_same_embedded_directory` - _Verify switch_vector_store succeeds when switching collection on the same embedded Qdrant directory._
- `test_seed_defaults_when_env_empty`
- `test_seed_from_environment_variables`
- `test_seed_with_alt_env_vars`
- `test_init_db_does_not_overwrite_existing_db_metadata`
- `test_get_default_vector_storage_path_env_override`
- `test_get_vector_store_qdrant_embedded`
- `test_get_vector_store_chroma_embedded`
- `test_get_vector_store_qdrant_remote`
- `test_get_vector_store_chroma_remote`
- `test_get_vector_store_force_reload`
- `test_switch_from_qdrant_to_chroma`
- `test_switch_validation_invalid_provider`
- `test_switch_validation_invalid_mode`
- `test_switch_validation_remote_without_url`
- `test_switch_failure_when_ensure_collection_fails`
- `test_get_vector_store_config`
- `test_get_vector_store_config_on_error`
- `test_test_connection_active_embedded` - _Verify test_connection succeeds on active embedded Qdrant store without file lock conflict._
- `test_switch_same_embedded_directory` - _Verify switch_vector_store succeeds when switching collection on the same embedded Qdrant directory._

#### `tests/backend/test_vector_store_qdrant.py` (42 tests)
- `TestQdrantVectorStoreInit::test_init_in_memory_or_embedded`
- `TestQdrantVectorStoreInit::test_init_remote_success`
- `TestQdrantVectorStoreInit::test_init_remote_unreachable_raises_error`
- `TestQdrantVectorStoreInit::test_init_remote_fallback_to_embedded_on_connection_error`
- `TestQdrantVectorStoreInit::test_custom_injected_client`
- `TestQdrantVectorStoreOperations::test_ensure_collection_recreates_on_schema_mismatch`
- `TestQdrantVectorStoreOperations::test_upsert_vector_documents`
- `TestQdrantVectorStoreOperations::test_upsert_chunked_batching`
- `TestQdrantVectorStoreOperations::test_upsert_failure_handling_and_logging`
- `TestQdrantVectorStoreOperations::test_upsert_dict_documents_auto_computes_vectors`
- `TestQdrantVectorStoreOperations::test_search_dense_and_hybrid_rrf`
- `TestQdrantVectorStoreOperations::test_search_weighted_score_fusion_range_and_boost`
- `TestQdrantVectorStoreOperations::test_search_weighted_score_fusion_alpha_weighting`
- `TestQdrantVectorStoreOperations::test_search_explicit_dense_weight_and_score_decomposition`
- `TestQdrantVectorStoreOperations::test_search_modes_case_insensitivity_and_whitespace`
- `TestQdrantVectorStoreOperations::test_search_modes_semantic_and_lexical`
- `TestQdrantVectorStoreOperations::test_search_mode_lexical_empty_sparse_no_dense_fallback`
- `TestQdrantVectorStoreOperations::test_search_dense_fallback_without_sparse`
- `TestQdrantVectorStoreOperations::test_delete_by_path`
- `TestQdrantVectorStoreOperations::test_delete_by_repo`
- `TestQdrantVectorStoreOperations::test_get_stats_and_health_check`
- `test_init_in_memory_or_embedded`
- `test_init_remote_success`
- `test_init_remote_unreachable_raises_error`
- `test_init_remote_fallback_to_embedded_on_connection_error`
- `test_custom_injected_client`
- `test_ensure_collection_recreates_on_schema_mismatch`
- `test_upsert_vector_documents`
- `test_upsert_chunked_batching`
- `test_upsert_failure_handling_and_logging`
- `test_upsert_dict_documents_auto_computes_vectors`
- `test_search_dense_and_hybrid_rrf`
- `test_search_weighted_score_fusion_range_and_boost`
- `test_search_weighted_score_fusion_alpha_weighting`
- `test_search_explicit_dense_weight_and_score_decomposition`
- `test_search_modes_case_insensitivity_and_whitespace`
- `test_search_modes_semantic_and_lexical`
- `test_search_mode_lexical_empty_sparse_no_dense_fallback`
- `test_search_dense_fallback_without_sparse`
- `test_delete_by_path`
- `test_delete_by_repo`
- `test_get_stats_and_health_check`

#### `tests/test_admin_ui_api_consistency.py` (5 tests)
- `test_overview_stats_and_catalog_multi_language_consistency` - _Overview stats and Ingestion Catalog return UI-aligned schemas and multi-language files._
- `test_navigator_and_file_endpoints_for_cobol_and_csharp` - _Code Navigator tree, outline, symbol-impact, omni-search, file read, and grep work across COBOL & C#._
- `test_topology_excludes_compiled_bundles_and_classifies_cobol_csharp` - _Topology graph strips www/assets, wwwroot/_framework, and .min.js bundles and enforces caps._
- `test_storage_repos_paths_and_settings_rebuild_confirmation_lifecycle` - _Verifies storage CRUD, repo/path CRUD, AI/file/auto-sync settings, and embedding rebuild confirmation._
- `test_rbac_enforcement_across_ui_and_admin_endpoints` - _When AUTH_ENABLED=true, Anonymous gets 401, Viewer gets 200 read / 403 write, Admin gets 200._

#### `tests/test_api_client_calls.py` (5 tests)
- `test_get_json_helper_with_encoded_template_parameter_matches_the_route`
- `test_helper_name_and_method_option_set_the_http_method`
- `test_navigation_logging_and_non_http_calls_are_not_client_calls`
- `test_helper_rule_applies_only_to_javascript_and_typescript`
- `test_fetch_and_axios_calls_still_extracted`

#### `tests/test_auth_endpoints.py` (9 tests)
- `test_oauth_protected_resource_metadata` - _Verify GET /.well-known/oauth-protected-resource returns valid RFC 9728 JSON._
- `test_local_dev_bypass_allows_unauthenticated_requests` - _When AUTH_ENABLED=false, endpoints allow access without authorization header._
- `test_protected_endpoints_challenge_401_when_auth_enabled` - _When AUTH_ENABLED=true, unauthenticated requests receive 401 with WWW-Authenticate header._
- `test_auth_me_endpoint` - _Verify /admin/api/auth/me returns current auth info for bypass, unauth, and auth states._
- `test_api_key_lifecycle_endpoints` - _Test POST, GET, and DELETE /admin/api/auth/keys endpoints._
- `test_api_key_management_requires_admin_role` - _Test that viewer and editor roles cannot access /admin/api/auth/keys._
- `test_mcp_tools_rbac_viewer_vs_editor_vs_admin` - _Test RBAC role enforcement across MCP tools:
- Viewer: allowed search_code, search_docs, find_symbol, list_repositories, read ADRs
- Viewer: denied sync_repository, create/update/supersede ADRs
- Editor: allowed sync_repository, create/update/supersede ADRs
- Admin: allowed full access_
- `test_fastmcp_streamable_transport_auth_enforced` - _Test FastMCP /mcp endpoint requires authentication when AUTH_ENABLED=true._
- `test_api_key_delete_nonexistent` - _Test DELETE /admin/api/auth/keys/{id} with nonexistent ID returns 404._

#### `tests/test_auth_service.py` (12 tests)
- `test_role_enum_values_and_hierarchy`
- `test_role_from_str`
- `test_auth_context_and_user_alias`
- `test_api_key_create_and_out_models`
- `test_auth_context_has_scope_admin_override`
- `test_auth_service_bypass_when_disabled`
- `test_auth_service_routes_api_key`
- `test_auth_service_routes_jwt`
- `test_auth_service_rejects_missing_token_when_enabled`
- `test_auth_service_rbac_permissions`
- `test_auth_service_proxies_key_management`
- `test_auth_service_singleton_getter`

#### `tests/test_auth_tokens_and_sessions.py` (12 tests)
- `test_api_key_issue_and_validate`
- `test_api_key_validate_invalid_and_tampered_key`
- `test_api_key_expiration`
- `test_api_key_revocation_and_deletion`
- `test_api_key_list_multiple`
- `test_api_key_get_nonexistent`
- `test_jwt_validator_with_valid_token`
- `test_jwt_validator_role_extraction_sources`
- `test_jwt_validator_expired_and_invalid_signature`
- `test_jwt_validator_issuer_and_audience_mismatch`
- `test_jwt_validator_oidc_discovery_resolution`
- `test_jwt_validator_stale_cache_refresh`

#### `tests/test_auto_sync_api.py` (7 tests)
- `test_repo_auto_sync_toggle_and_settings_endpoints`
- `test_repo_auto_sync_toggle_not_found`
- `test_settings_auto_sync_empty_secret`
- `test_get_repos_includes_auto_sync_and_webhook`
- `test_add_repo_with_auto_sync_and_webhook_secret`
- `test_settings_auto_sync_omitted_secret`
- `test_api_error_handling`

#### `tests/test_auto_sync_db.py` (3 tests)
- `test_db_migration_and_auto_sync_helpers`
- `test_repo_auto_sync_and_list`
- `test_auto_sync_interval_edge_cases`

#### `tests/test_benchmarks_harness.py` (6 tests)
- `test_benchmark_tasks_and_examples_valid`
- `test_micro_benchmark_cases_valid`
- `test_opencode_templates_render_without_secrets`
- `test_benchmarks_directory_contains_no_hardcoded_api_keys`
- `test_parse_opencode_events_and_scoring`
- `test_baseline_snapshots_consistent`

#### `tests/test_client_url_resolution.py` (6 tests)
- `test_constants_are_collected_and_expanded`
- `test_js_url_variable_is_resolved_and_ignores_content_types`
- `test_ts_service_call_through_a_url_variable_and_an_imported_base`
- `test_fetch_with_a_url_variable_and_a_base_parameter`
- `test_csharp_wrapper_with_http_method_and_a_const_base`
- `test_base_relative_matching`

#### `tests/test_cobol_ast_and_linking.py` (5 tests)
- `test_cobol_language_registration_and_parser`
- `test_fixed_format_cobol_symbols_lines_and_relationships`
- `test_free_format_cobol_and_copybook_line_preservation`
- `test_cobol_end_to_end_indexing_architecture_and_trace_path`
- `test_local_storage_cobol_persists_language_and_relationships` - _Uploading COBOL programs via LocalStorageService persists language='cobol' and ast_relationships for trace_path & diagnose_issue._

#### `tests/test_cobol_extensionless_and_db2.py` (5 tests)
- `test_language_overrides_and_content_checks`
- `test_delta_scanner_respects_overrides_and_no_change_without_overrides`
- `test_cobol_embedded_sql_db2_table_links_and_dclgen`
- `test_db2_table_trace_path_and_extensionless_diagnostics`
- `test_large_padded_cobol_file_and_db_migration`

#### `tests/test_code_mode_result_types.py` (2 tests)
- `test_result_types_agree_with_real_tool_results`
- `test_sdk_declares_the_result_types_of_the_main_tools`

#### `tests/test_compact_grep_and_read_output.py` (8 tests)
- `test_matches_group_by_file_with_merged_context_and_block_separators`
- `test_contiguous_blocks_have_no_separator_and_a_match_line_wins_over_context`
- `test_files_from_different_repos_keep_their_repo`
- `test_number_lines_prefixes_each_line`
- `test_grep_code_output_gives_each_path_once`
- `test_grep_code_pagination_fields_appear_only_when_needed`
- `test_read_file_returns_numbered_text_and_minimal_metadata`
- `test_code_mode_sdk_types_grep_code_and_read_file_results`

#### `tests/test_csharp_client_calls.py` (4 tests)
- `test_url_variable_with_conditional_gives_both_routes`
- `test_interpolated_literal_and_custom_client_name`
- `test_variables_without_a_url_are_ignored`
- `test_csharp_rules_do_not_apply_to_other_languages`

#### `tests/test_csharp_typed_call_targets.py` (3 tests)
- `test_receiver_types_come_from_fields_parameters_locals_and_properties`
- `test_callers_of_same_named_methods_with_concrete_injection`
- `test_callees_follow_the_field_type`

#### `tests/test_database_engine.py` (11 tests)
- `test_schema_metadata_contains_all_tables`
- `test_schema_api_keys_columns`
- `test_sqlite_engine_initialization_and_crud`
- `test_sqlite_engine_seeds_default_prompts_and_configs`
- `test_ast_relationship_foreign_key_and_cascade`
- `test_api_keys_unique_hash_constraint`
- `test_connection_helpers_with_engine`
- `test_get_db_url_normalization`
- `test_is_postgres_detection`
- `test_wait_for_db_retries_and_success`
- `test_wait_for_db_exhausts_retries`

#### `tests/test_db_write_channel_and_custom_routes.py` (5 tests)
- `test_database_write_channel_serializes_concurrent_sqlite_writers` - _Verifies DatabaseWriteChannel queues concurrent producers through a single writer thread without SQLite lock errors or interleaving._
- `test_general_csharp_custom_route_and_verb_attributes` - _Verifies custom C# route and HTTP verb attributes are resolved generically from class declarations and inheritance chains._
- `test_typescript_class_field_arrow_methods_and_axios_api_prefix_matching` - _Verifies TS class field arrow functions are extracted as Class.method symbols and their relative axios calls match /api/v{n} routes._
- `test_permalinks_are_opt_in_and_direct_tool_aliases_work` - _Verifies find_routes and search omit permalinks by default (until include_permalinks=True) and direct tool calls accept common parameter aliases._
- `test_code_mode_disabled_omits_execute_script_and_sse_post_routes_to_mcp` - _Verifies CODE_MODE_ENABLED=false omits execute_script from get_tool_definitions() and McpPingMiddleware routes POST /sse to /mcp._

#### `tests/test_delete_local_path.py` (4 tests)
- `test_delete_local_path_cleans_all_relational_tables_and_vectors` - _Verify DELETE /admin/api/paths/{id} removes rows from all 6 file-scoped tables and the vector store._
- `test_delete_local_path_with_shared_repo_only_purges_deleted_path_prefix` - _Verify deleting one local path that shares a repo name ('local') removes only its own files and vectors._
- `test_delete_git_repo_cleans_file_summaries_and_api_client_calls` - _Verify DELETE /admin/api/repos/{id} deletes file_summaries, api_client_calls, and all repo-scoped tables._
- `test_pgvector_upsert_batches_missing_embeddings_and_deletes_by_folder_prefix` - _Verify PgVectorStore.upsert_documents batches missing dense vectors and delete_by_path supports prefixes._

#### `tests/test_diagnose_evidence_chain.py` (8 tests)
- `test_chain_follows_the_call_path_to_the_query_that_drops_the_transaction`
- `test_chain_skips_loggers_interfaces_with_many_implementations_and_test_doubles`
- `test_compact_by_default_and_detail_adds_method_bodies`
- `test_route_candidates_are_left_out_when_the_chain_covers_the_route`
- `test_handler_returns_compact_json_with_the_call_chain`
- `test_no_entry_point_gives_an_empty_chain`
- `test_error_terms_expand_common_error_words`
- `test_line_term_hits_match_identifier_parts`

#### `tests/test_diagnose_repo_filter_route_candidates.py` (8 tests)
- `test_external_callers_respect_repo`
- `test_external_callers_cross_repo_without_filter`
- `test_stack_frame_does_not_fall_back_to_other_repo`
- `test_route_candidates_ranked_first_without_a_call_chain`
- `test_call_chain_replaces_route_candidates_and_keeps_the_language_filter`
- `test_semantic_hits_without_route_still_filter_repo`
- `test_language_family`
- `test_keep_semantic_hit_rules`

#### `tests/test_diagnose_working_path.py` (5 tests)
- `test_sibling_route_is_aligned_and_the_first_divergence_shows_the_dropped_transaction`
- `test_sibling_class_by_name_when_no_route_matches`
- `test_no_working_statement_gives_no_comparison`
- `test_working_path_without_a_sibling_is_reported_as_not_found`
- `test_working_statements`

#### `tests/test_diagnostics_and_services_multilang.py` (7 tests)
- `test_parse_csharp_posix_and_windows_frames`
- `test_parse_ts_react_vite_and_bundler_frames`
- `test_parse_all_four_cobol_diagnostic_and_abend_formats`
- `test_diagnose_issue_multilang_end_to_end`
- `test_file_reader_and_local_storage_extensions_resolution_and_security`
- `test_vector_stores_special_character_hardening`
- `test_module_reexports_and_line_count_guardrail`

#### `tests/test_doc_links.py` (5 tests)
- `test_extract_markdown_doc_links`
- `test_extract_markdown_doc_links_edge_cases`
- `test_process_file_content_doc_links`
- `test_graph_builder_doc_links_topology`
- `test_graph_builder_wikilink_hyphen_space_matching`

#### `tests/test_docker_entrypoint.py` (2 tests)
- `test_runtime_ca_update_controls_application_start` - _Verifies that runtime CA bundle updates copy certificates and fail closed when update-ca-certificates errors._
- `test_runtime_ca_empty_or_missing_dir_skips_update_and_starts` - _Verifies that an empty or missing EXTRA_CA_CERTS_DIR skips CA trust updates and launches the command cleanly._

#### `tests/test_docker_orchestration.py` (42 tests)
- `TestDockerComposeConfig::test_compose_version_and_services`
- `TestDockerComposeConfig::test_postgres_service_config`
- `TestDockerComposeConfig::test_contextcortex_service_config`
- `TestDockerComposeConfig::test_volumes_declared`
- `TestDockerComposeConfig::test_enterprise_compose_override_and_overlay_dockerfile` - _Verifies enterprise Compose override and overlay Dockerfile exist and enforce explicit configuration._
- `TestEnvExampleDocumentation::test_contains_database_vars`
- `TestEnvExampleDocumentation::test_contains_auth_vars`
- `TestEnvExampleDocumentation::test_contains_vector_store_vars`
- `TestAdminKeyBootstrap::test_bootstrap_empty_does_nothing`
- `TestAdminKeyBootstrap::test_bootstrap_auto_generates_admin_key`
- `TestAdminKeyBootstrap::test_bootstrap_auto_is_idempotent`
- `TestAdminKeyBootstrap::test_bootstrap_custom_secret_key`
- `TestAdminKeyBootstrap::test_bootstrap_custom_secret_key_without_prefix`
- `TestAdminKeyBootstrap::test_bootstrap_custom_secret_key_idempotent`
- `TestAdminKeyBootstrap::test_auth_service_bootstrap_delegation`
- `TestStartupDatabaseInitialization::test_init_application_database_without_env`
- `TestStartupDatabaseInitialization::test_init_application_database_with_admin_key_env`
- `TestStartupDatabaseInitialization::test_wait_for_db_retry_success` - _Ensures wait_for_db returns True upon successful database connectivity._
- `TestPythonConstraintsBaseline::test_constraints_file_exists_and_contains_metadata`
- `TestPythonConstraintsBaseline::test_constraints_covers_all_requirements_with_exact_pins`
- `TestPythonConstraintsBaseline::test_pip_check_clean_dependency_tree`
- `test_compose_version_and_services`
- `test_postgres_service_config`
- `test_contextcortex_service_config`
- `test_volumes_declared`
- `test_enterprise_compose_override_and_overlay_dockerfile` - _Verifies enterprise Compose override and overlay Dockerfile exist and enforce explicit configuration._
- `test_contains_database_vars`
- `test_contains_auth_vars`
- `test_contains_vector_store_vars`
- `test_bootstrap_empty_does_nothing`
- `test_bootstrap_auto_generates_admin_key`
- `test_bootstrap_auto_is_idempotent`
- `test_bootstrap_custom_secret_key`
- `test_bootstrap_custom_secret_key_without_prefix`
- `test_bootstrap_custom_secret_key_idempotent`
- `test_auth_service_bootstrap_delegation`
- `test_init_application_database_without_env`
- `test_init_application_database_with_admin_key_env`
- `test_wait_for_db_retry_success` - _Ensures wait_for_db returns True upon successful database connectivity._
- `test_constraints_file_exists_and_contains_metadata`
- `test_constraints_covers_all_requirements_with_exact_pins`
- `test_pip_check_clean_dependency_tree`

#### `tests/test_embedding_cache.py` (4 tests)
- `test_embedding_cache_set_and_get`
- `test_embedding_cache_model_isolation`
- `test_embedding_cache_invalidation`
- `test_embedding_cache_empty_inputs`

#### `tests/test_embedding_input_limits_and_pipeline_recovery.py` (7 tests)
- `test_per_input_token_limit_truncates_oversized_chunk_before_batching` - _Issue #178: Verifies oversized inputs exceeding max_tokens_per_input are truncated before batching and configurable via EMBEDDING_MAX_TOKENS_PER_INPUT._
- `test_http_400_oversized_input_splits_batch_skips_bad_chunk_and_continues_sync` - _Issue #178: Verifies that on an HTTP 400 error for a batch, the batcher splits and retries halves, skips only the bad input, logs its file path, and completes the repo sync._
- `test_pipeline_producer_stops_when_persist_stage_raises` - _Issue #179: Verifies that when the persist stage raises, the producer stops before reading all remaining files and threads are joined before executor shutdown._
- `test_partial_embedding_settings_update_preserves_provider_and_rolls_back_on_failure` - _Issue #183: Verifies partial update with only api_concurrency preserves provider=api, and a failed update rolls back without mutating saved settings or active client._
- `test_cancel_during_clone_stops_subprocess_updates_repo_status_and_sync_returns_409_when_locked` - _Issue #184: Verifies cancelling during clone terminates the git subprocess, sets DB repo status to error, and POST /sync returns 409 while lock is held._
- `test_minified_css_dense_truncation_and_single_input_400_halving_retry` - _Issue #185: Verifies minified CSS uses dense token truncation and single-input HTTP 400 errors truncate in half and retry until accepted instead of skipping._
- `test_pipeline_maintains_api_concurrency_overlap_without_clamping_to_1` - _Issue #186: Verifies ChannelIngestionPipeline runs up to api_concurrency=4 overlapping embedding requests in parallel and reports active_concurrency=4._

#### `tests/test_embedding_model_transition.py` (6 tests)
- `test_update_embedding_config_rejection_when_index_has_content` - _Verifies that changing dense model/dimension without rebuild_index=True raises ValueError if index has content._
- `test_api_save_embedding_settings_rejection_returns_400` - _Verifies POST /admin/api/settings/embedding returns HTTP 400 when change is rejected._
- `test_update_embedding_config_success_with_rebuild` - _Verifies that update_embedding_config succeeds when rebuild_index=True and triggers metadata reset._
- `test_dimension_mismatch_during_search_raises_explicit_error` - _Verifies that vector search with mismatched query vector dimension raises ValueError and returns HTTP 400._
- `test_restart_clears_relational_metadata_on_collection_recreate` - _Verifies that on app restart, if ensure_collection detects a dimension mismatch and recreates the collection, relational metadata is cleared._
- `test_rollback_and_complete_rebuild` - _Tests model transition, rollback, and complete rebuild across local paths._

#### `tests/test_embedding_parallel_batch.py` (8 tests)
- `test_parallel_slices_execution_and_deterministic_ordering` - _Verifies get_dense_embeddings_batch dispatches slices in parallel across EMBEDDING_API_CONCURRENCY threads and reassembles results in exact input order._
- `test_token_limit_slicing_respects_max_tokens_per_request` - _Verifies partition_texts_into_slices splits batches when estimated tokens exceed EMBEDDING_MAX_TOKENS_PER_REQUEST even if item count is below batch_size._
- `test_http_429_retry_after_aimd_and_telemetry` - _Verifies HTTP 429 rate-limit responses parse Retry-After headers, log a warning, multiplicatively reduce concurrency, and record rate_limit_wait_seconds in telemetry and progress_tracker._
- `test_cross_file_batch_embedding_in_git_and_local_syncer` - _Verifies git_syncer and local_syncer collect chunks across multiple files and call get_hybrid_embeddings_batch once per multi-file batch instead of once per file._
- `test_atomic_openai_client_swap_during_concurrent_embeddings` - _Verifies init_embeddings replaces _openai_client atomically without ever setting it to None while concurrent embedding calls are active._
- `test_env_embedding_batch_size_takes_effect_across_restarts` - _Verifies init_db does not freeze embedding_batch_size or embedding_num_threads in system_metadata, allowing .env changes to take effect on restart._
- `test_bounded_channel_pipeline_producer_consumer_backpressure` - _Verifies BoundedChannel and ChannelIngestionPipeline stream parsed files through coalescing, parallel API embedding slices, and persistence._
- `test_class_and_methods_do_not_double_chunk` - _Verifies extract_symbols_and_chunks does not duplicate method bodies inside parent class chunks and keeps method chunk hashes stable when sibling methods change._

#### `tests/test_engineering_style_guardrails.py` (4 tests)
- `test_repository_root_structure_hygiene` - _Verify repository root contains required living docs, no stray test_*.py files, and no committed UI build._
- `test_all_python_files_and_classes_under_500_loc` - _Verify every Python file and class across main.py, app/, scripts/, and tests/ stays <= 500 LOC._
- `test_all_frontend_and_script_files_under_500_loc` - _Verify every TypeScript, TSX, CSS, shell, and PowerShell file in source/tests/scripts stays <= 500 LOC._
- `test_semantic_naming_bans_junk_drawer_modules_and_classes` - _Verify case-insensitively that no new *Manager, *Helper, *Util, *Utils, or *Data modules/classes exist._

#### `tests/test_execute_script.py` (17 tests)
- `test_script_calls_tools_and_returns_a_small_result`
- `test_gateway_form_and_call_tool_work`
- `test_tool_errors_throw_and_can_be_caught`
- `test_script_errors_report_script_line_numbers`
- `test_no_return_gives_null`
- `test_limits_stop_loops_memory_and_tool_fan_out`
- `test_host_is_not_reachable_from_the_script`
- `test_dispatch_checks_tool_names_and_arguments`
- `test_execute_script_runs_real_tools_end_to_end`
- `test_execute_script_reports_failures_with_logs`
- `test_execute_script_rejects_empty_input`
- `test_limits_come_from_the_environment`
- `test_sdk_declarations_from_tool_schemas`
- `test_code_mode_points_bug_reports_to_diagnose_issue_first`
- `test_help_is_answered_in_the_isolate_and_is_not_a_tool_call`
- `test_execute_script_help_shows_real_arguments_and_result_types`
- `test_field_errors_get_a_hint_and_other_errors_do_not`

#### `tests/test_field_workup_regressions.py` (9 tests)
- `test_finding_1_git_env_strips_ambient_git_vars`
- `test_finding_1_shallow_clone_stages_fresh_clone_on_fetch_failure`
- `test_finding_2_list_repositories_serializes_postgres_datetime`
- `test_finding_3_diagnose_issue_no_untyped_null_params`
- `test_finding_4_csharp_call_graph_extraction_and_trace_path`
- `test_findings_5_6_7_file_outline_permalinks_and_path_normalization`
- `test_findings_8_and_9_search_mode_aliases_and_or_tsquery`
- `test_finding_10_get_architecture_hub_symbols_excludes_boilerplate`
- `test_findings_11_12_13_version_sparse_model_and_readme_tools`

#### `tests/test_file_mcp_and_api.py` (4 tests)
- `test_env`
- `test_mcp_handle_read_file`
- `test_api_read_file`
- `test_api_summarize_file`

#### `tests/test_file_reader.py` (8 tests)
- `test_safe_path_resolution_local_storage`
- `test_safe_path_resolution_indexed_paths`
- `test_path_traversal_and_invalid_paths_rejected`
- `test_read_text_file_full_and_line_slicing`
- `test_read_file_capping_max_lines_and_truncation`
- `test_binary_file_detection_and_rejection`
- `test_read_nonexistent_file_raises_not_found`
- `test_get_file_reader_service_singleton`

#### `tests/test_file_settings.py` (4 tests)
- `test_file_summaries_table_has_summary_text_column`
- `test_file_settings_defaults`
- `test_set_file_settings_persists`
- `test_file_settings_api_endpoints`

#### `tests/test_find_symbol_symbol_parameter.py` (6 tests)
- `test_find_symbol_accepts_symbol_and_the_name_alias`
- `test_mcp_call_accepts_the_name_alias_without_a_validation_error`
- `test_find_symbol_without_a_symbol_gives_a_clear_error`
- `test_schema_requires_symbol_and_lists_name_as_optional_deprecated_alias`
- `test_sdk_typings_show_symbol_required_and_name_optional`
- `test_code_mode_calls_accept_symbol_and_name`

#### `tests/test_git_incremental.py` (6 tests)
- `test_compute_git_repo_delta`
- `test_compute_git_repo_delta_custom_extensions`
- `test_sync_single_git_repo_noop_on_empty_delta`
- `test_sync_single_git_repo_incremental_delta`
- `test_sync_single_git_repo_batching_over_25`
- `test_sync_single_git_repo_clone_error`

#### `tests/test_grep_code.py` (8 tests)
- `test_file_reader_reconstruction_overlapping_chunks_qdrant` - _Verifies FileReaderService._read_from_vector_store reconstructs overlapping chunks with exact line numbers on QdrantStore._
- `test_file_reader_reconstruction_overlapping_chunks_pgvector` - _Verifies FileReaderService._read_from_vector_store reconstructs overlapping chunks with exact line numbers on PgVectorStore._
- `test_grep_code_literal_and_case_sensitivity`
- `test_grep_code_regex_and_syntax_error`
- `test_grep_code_repo_and_glob_filters`
- `test_grep_code_vector_store_fallback_and_deduplication` - _Verifies grep_code works for ephemeral/vector-backed files and deduplicates overlapping chunks._
- `test_mcp_grep_code_registration_and_execution`
- `test_api_search_grep_endpoint`

#### `tests/test_grep_code_context_lines.py` (7 tests)
- `test_indexed_path_regex_context_lines_are_consecutive`
- `test_chunk_path_context_lines_have_file_line_numbers`
- `test_chunk_path_without_file_chunks_gives_consecutive_numbers`
- `test_chunk_context_continues_past_the_chunk_edge`
- `test_sanitizer_renumbers_context_lines_that_share_one_number`
- `test_sanitizer_keeps_correct_context_lines`
- `test_frontmatter_line_offset`

#### `tests/test_grep_code_filters.py` (6 tests)
- `test_path_filter`
- `test_looks_like_regex`
- `test_path_alias_limits_the_search_to_a_folder`
- `test_path_glob_wins_over_path`
- `test_alternation_without_is_regex_runs_as_regex`
- `test_literal_text_with_regex_characters_stays_literal_when_it_matches`

#### `tests/test_hybrid_search_ranking_188.py` (8 tests)
- `test_pgvector_hybrid_ranks_semantic_code_above_lexical_only_fixture_and_css` - _Dense-only relevant code must outrank weak lexical-only hits, fixture summaries, CSS, and minified files._
- `test_qdrant_hybrid_ranks_semantic_code_above_lexical_only_fixture_and_css` - _Qdrant hybrid fusion must dampen lexical-only hits and demote fixture/CSS/summary noise._
- `test_execute_hybrid_search_uses_expanded_candidate_pool_before_fusion` - _execute_hybrid_search must fetch a >=5x candidate pool from Track A and Track B before fusing down to limit._
- `test_explicit_css_query_does_not_demote_css_files` - _Demotion of CSS/fixture assets must back off when the query explicitly asks for CSS or fixtures._
- `test_early_return_skipped_for_low_signal_track_a_hits` - _should_early_return_lexical must not short-circuit Track B when the top Track A hit is a fixture or CSS file._
- `test_diagnose_issue_plain_language_uses_lexical_expanded_pool_and_filters_noise` - _Plain-language bug reports (even with part numbers/UI labels) must use lexical mode, expand limit, and drop CSS/fixtures/summaries._
- `test_diagnose_issue_with_matched_code_symbol_keeps_balanced_hybrid_weight` - _When concrete indexed symbols or exceptions are present, diagnose_issue keeps default balanced hybrid weight._
- `test_keep_semantic_hit_drops_css_fixtures_minified_and_summaries_but_keeps_extensionless`

#### `tests/test_incremental_pipeline.py` (1 tests)
- `test_full_incremental_sync_pipeline` - _End-to-End integration test for the full ingestion & incremental sync pipeline:
1. Initial full repo ingestion (code + markdown with wikilinks & standard links).
2. Subsequent sync with 0 changes: verifies no re-indexing occurs.
3. Subsequent sync with a multi-file commit (1 file modified, 1 file added, 1 file deleted, 1 file unchanged):
   - Verifies only modified and added files are parsed and embedded.
   - Verifies unchanged file embeddings are retained.
   - Verifies deleted file's vectors and SQLite entries are purged.
   - Verifies embedding_cache is populated and reused.
   - Verifies doc links (DOC_LINKS_TO) appear in the topology graph and search works across all indexed files._

#### `tests/test_incremental_rename_and_delete.py` (2 tests)
- `test_incremental_pipeline_batching_and_large_commit` - _Verifies that incremental sync handles batches exceeding the 25-file batch threshold,
persisting all records and vector points correctly across multiple flushes._
- `test_incremental_pipeline_clone_error_resilience` - _Verifies that a failure during shallow clone records an error in git_repositories
and leaves the prior indexed state intact without data loss._

#### `tests/test_jcl_extractor.py` (2 tests)
- `test_jcl_extractor_symbols_relationships_and_step_chunks`
- `test_jcl_trace_path_through_procedure_and_datasets`

#### `tests/test_listen_sockets.py` (8 tests)
- `test_localhost_expands_to_both_loopback_addresses`
- `test_explicit_host_values_keep_a_single_address`
- `test_open_listen_sockets_binds_ipv4_and_ipv6_loopback_on_same_port`
- `test_open_listen_sockets_skips_unavailable_ipv6_with_warning`
- `test_open_listen_sockets_fails_when_ipv4_loopback_cannot_bind`
- `test_run_server_uses_plain_uvicorn_run_for_explicit_host`
- `test_run_server_passes_both_loopback_sockets_to_uvicorn_for_localhost`
- `test_portable_defaults_use_localhost_for_dual_loopback`

#### `tests/test_litellm_service.py` (9 tests)
- `test_discover_models_success`
- `test_discover_models_timeout`
- `test_discover_models_connect_error`
- `test_discover_models_http_401_unauthorized`
- `test_discover_models_http_500_error`
- `test_discover_models_url_normalization`
- `test_discover_models_sends_extra_headers` - _Verifies that model discovery merges LLM_EXTRA_HEADERS while preserving the Bearer Authorization token._
- `test_discover_models_default_resolution`
- `test_discover_models_ssrf_rejection`

#### `tests/test_llm_client.py` (9 tests)
- `test_extra_headers_unset` - _Verifies that an unset LLM_EXTRA_HEADERS variable returns an empty dictionary._
- `test_extra_headers_empty` - _Verifies that a whitespace-only LLM_EXTRA_HEADERS variable returns an empty dictionary._
- `test_extra_headers_valid_json` - _Verifies that valid JSON header objects are normalized to string key-value pairs._
- `test_extra_headers_invalid_json_logs_warning` - _Verifies that malformed JSON in LLM_EXTRA_HEADERS logs a warning and returns an empty dict._
- `test_extra_headers_non_object_logs_warning` - _Verifies that non-object JSON values in LLM_EXTRA_HEADERS log a warning and return an empty dict._
- `test_extra_headers_skip_null_and_blank_names` - _Verifies that null header values, blank keys, and CR/LF header injection values are omitted._
- `test_vision_ocr_client_uses_saved_settings_and_extra_headers` - _Verifies that PDF vision OCR reads persisted SQLite gateway settings and attaches extra headers._
- `test_summarizer_client_sends_extra_headers` - _Verifies that SummarizerService builds its real OpenAI client from SQLite settings and refreshes on rotation._
- `test_embeddings_api_client_sends_extra_headers` - _Verifies that API embedding initialization configures OpenAI with persisted settings and extra headers._

#### `tests/test_local_source_relative_paths.py` (10 tests)
- `test_relative_maps_stored_paths`
- `test_nested_roots_use_the_longest_root_and_file_roots_use_the_file_name`
- `test_clean_stored_path_keeps_the_git_form`
- `test_find_symbol_returns_relative_paths`
- `test_get_file_outline_returns_the_relative_path`
- `test_find_routes_and_api_callers_return_relative_paths`
- `test_trace_path_returns_relative_paths`
- `test_diagnose_issue_parts_return_relative_paths`
- `test_resolved_stack_frames_return_relative_paths`
- `test_diagnose_candidates_return_relative_paths`

#### `tests/test_local_storage_indexing.py` (4 tests)
- `test_incremental_indexing_on_save`
- `test_incremental_indexing_code_file`
- `test_index_file_not_found`
- `test_incremental_deletion`

#### `tests/test_local_storage_service.py` (7 tests)
- `test_resolve_safe_path_valid`
- `test_resolve_safe_path_traversal_rejected`
- `test_save_and_read_file`
- `test_save_bytes_and_read_nonexistent`
- `test_delete_file_and_directory`
- `test_get_file_tree`
- `test_get_local_storage_service_singleton`

#### `tests/test_mcp_pagination_and_resources.py` (4 tests)
- `test_all_10_default_mcp_tools_have_rich_schemas_and_write_tool_gating` - _Verifies the 10 default MCP tools (11 with MCP_ENABLE_WRITE_TOOLS=true) expose rich descriptions and Field docs._
- `test_symbol_outline_trace_and_route_pagination` - _Verifies limit clamping and offset pagination across find_symbol, read_file(outline_only=True), trace_path, and find_routes._
- `test_grep_search_list_repositories_and_read_file_bounds` - _Verifies line/snippet truncation and pagination for grep_code, search, list_repositories, and read_file._
- `test_granular_mcp_resources_and_paginated_templates` - _Verifies compact catalog summary and all 5 per-repository MCP resource templates end-to-end._

#### `tests/test_mcp_pdf_tools.py` (5 tests)
- `test_mcp_manage_local_file_preview_pdf`
- `test_mcp_manage_local_file_read_pdf`
- `test_mcp_manage_local_file_preview_markdown`
- `test_mcp_manage_local_file_preview_nonexistent`
- `test_mcp_manage_local_file_preview_missing_path`

#### `tests/test_mcp_ping.py` (5 tests)
- `test_mcp_post_ping_streamable_mcp` - _Verify POST /mcp with JSON-RPC ping returns immediate JSON without streaming._
- `test_mcp_post_ping_sse_endpoint` - _Verify POST /sse with JSON-RPC ping returns immediate JSON._
- `test_mcp_post_ping_messages_endpoint` - _Verify POST /messages with JSON-RPC ping returns immediate JSON._
- `test_mcp_post_ping_with_session_id_bypasses_middleware` - _Verify POST /messages/?session_id=... is not intercepted by McpPingMiddleware, allowing SSE dispatch._
- `test_health_endpoints_enhanced_metadata` - _Verify GET /health and /healthz return server metadata and protocol version._

#### `tests/test_mcp_real_e2e_workflows.py` (8 tests)
- `test_e2e_grep_code_survives_broken_venv_symlink_and_enriches_ast` - _Verifies `grep_code` does not crash on broken `.venv/lib64` symlinks and returns AST symbol metadata._
- `test_e2e_find_routes_excludes_test_files_and_links_api_callers` - _Verifies `find_routes` extracts real FastAPI routes, ignores `/etc/shadow` in `tests/test_security.py`, and links callers._
- `test_e2e_get_architecture_excludes_tests_and_anonymous_arrows` - _Verifies `get_architecture` excludes `tests`, `www/assets`, `setup_test_db`, and `anonymous` arrow functions._
- `test_e2e_get_file_outline_resolves_guessed_subpaths_and_deduplicates` - _Verifies `read_file(..., outline_only=True)` resolves `src/Platform.Core/Program.cs` to `Program.cs` and never returns duplicate symbols._
- `test_e2e_startup_deduplication_cleans_duplicate_ast_and_routes` - _Verifies `init_db()` automatically purges duplicate `ast_symbols`, `ast_relationships`, and `api_routes` rows._
- `test_e2e_trace_path_and_diagnose_issue_end_to_end` - _Verifies `trace_path` across C# classes and `diagnose_issue` on a real stack trace._
- `test_e2e_hybrid_search_and_mcp_resources_and_prompts` - _Verifies hybrid/lexical/keyword search, MCP resources, resource templates, and all 5 workflow prompts._
- `test_e2e_real_git_repo_clone_and_resync_without_mocks` - _Real end-to-end git repository sync using an actual local git repository (`git init` + commits),
`sync_single_git_repo` (un-mocked git clone + delta + AST + vector indexing), followed by a second
commit and re-sync, verifying zero duplicate symbols/routes/relationships and indexed git commit history._

#### `tests/test_mcp_storage_tools.py` (7 tests)
- `test_manage_local_file_upload_and_read`
- `test_manage_local_file_replace_and_delete`
- `test_manage_local_file_rbac_forbidden`
- `test_manage_local_file_input_validation`
- `test_list_repositories_summary_and_filters`
- `test_list_repositories_detailed_with_data`
- `test_tool_registration_default_and_write_gated`

#### `tests/test_memory_trim.py` (5 tests)
- `test_trim_memory_runs_safely` - _Verifies that trim_memory executes without exceptions on the host system._
- `test_trim_memory_non_linux_noop` - _Verifies that trim_memory gracefully no-ops on non-Linux platforms._
- `test_trim_memory_handles_libc_exception` - _Verifies that trim_memory catches and logs any C library or ctypes exceptions._
- `test_docker_entrypoint_sets_malloc_arena_max_default` - _Verifies that docker-entrypoint.sh sets MALLOC_ARENA_MAX=2 by default._
- `test_docker_entrypoint_preserves_custom_malloc_arena_max` - _Verifies that docker-entrypoint.sh preserves user-configured MALLOC_ARENA_MAX._

#### `tests/test_model_discovery_api.py` (2 tests)
- `test_api_discover_models_endpoint`
- `test_api_embedding_settings_get_and_post_with_models`

#### `tests/test_model_metadata_persistence.py` (4 tests)
- `test_embedding_db_config_defaults`
- `test_env_variable_fallbacks`
- `test_set_embedding_db_config_persists_to_system_metadata`
- `test_update_embedding_config_service`

#### `tests/test_multilanguage_cs_ts_py.py` (4 tests)
- `test_ts_js_mjs_cts_jsx_extensions_imports_generics_and_jsx_component_linking`
- `test_csharp_primary_ctors_records_mapgroup_routes_and_di_call_tracing`
- `test_python_apirouter_prefixes_generics_aliased_imports_and_cross_file_tracing`
- `test_multilang_tsx_ts_csharp_python_extraction_and_asset_filtering` - _Verify TSX arrow/memo/object methods, C# records/ctors, stacked FastAPI routes, and asset bundle filtering._

#### `tests/test_native_postgres_readiness.py` (2 tests)
- `test_native_postgres_readiness_accepts_initialized_schema`
- `test_native_postgres_missing_schema_is_sanitized`

#### `tests/test_non_code_only_embeddings.py` (4 tests)
- `test_pipeline_and_stores_skip_dense_embeddings_for_code`
- `test_qdrant_sparse_only_code_and_zero_query_embeddings_for_code_and_diagnose`
- `test_pgvector_dense_query_filters_null_embeddings`
- `test_review_edge_cases_doc_lexical_exact_hybrid_chroma_and_sqlite_fallback`

#### `tests/test_pdf_cache_backends.py` (2 tests)
- `test_pdf_upload_replacement_persists_cache_and_index`
- `test_pdf_read_populates_and_refreshes_existing_cache`

#### `tests/test_pdf_extractor.py` (14 tests)
- `test_extract_digital_pdf_text`
- `test_extract_scanned_pdf_triggers_vision_ocr`
- `test_extract_corrupted_pdf_raises_value_error`
- `test_extract_nonexistent_file_raises_file_not_found`
- `test_extract_real_pdf_asd_ste100`
- `test_call_vision_ocr_unit`
- `test_call_vision_ocr_raises_when_unconfigured`
- `test_extract_pdf_ocr_unconfigured_error`
- `test_extract_pdf_ocr_nonexistent_model_error`
- `test_extract_pdf_ocr_timeout_error`
- `test_extract_pdf_ocr_gateway_rejection_error`
- `test_extract_pdf_ocr_mixed_text_and_scanned_pages`
- `test_sanitize_ocr_error_credentials_and_urls`
- `test_extract_oversized_pdf_raises_value_error`

#### `tests/test_pdf_storage_api.py` (11 tests)
- `test_pdf_preview_endpoint`
- `test_pdf_preview_endpoint_surfaces_ocr_failures`
- `test_pdf_preview_validation_errors`
- `test_pdf_preview_oversized`
- `test_pdf_upload_and_indexing`
- `test_pdf_read_file_content`
- `test_malformed_pdf_upload_rollback` - _Requirement STORAGE-01: Verify rollback and scratch cleanup on rejected malformed PDF upload._
- `test_failed_pdf_replacement_preserves_original` - _Requirement STORAGE-01: Verify original file and DB index are preserved on failed replacement._
- `test_scanned_pdf_ocr_reuse_and_persistence`
- `test_scanned_pdf_cache_invalidation_on_replace_and_delete`
- `test_real_asd_ste100_pdf_preview_or_indexing`

#### `tests/test_pgvector_native.py` (5 tests)
- `test_native_initialization_and_collection_isolation`
- `test_native_migrates_null_legacy_collection`
- `test_native_initialization_error_is_explicit_and_atomic`
- `test_native_dimension_mismatch_preserves_populated_table`
- `test_native_dimension_change_after_explicit_clear`

#### `tests/test_pgvector_store.py` (20 tests)
- `TestPgVectorStoreRegistration::test_import_and_supported_providers`
- `TestPgVectorStoreRegistration::test_create_store_provider_aliases`
- `TestPgVectorStoreRegistration::test_invalid_search_mode_raises`
- `TestPgVectorStoreSchemaAndSearchContracts::test_ensure_collection_ddl_and_extension_permissions`
- `TestPgVectorStoreSchemaAndSearchContracts::test_migration_and_dimension_mismatch_guard`
- `TestPgVectorStoreSchemaAndSearchContracts::test_search_hybrid_and_lexical_fusion`
- `TestPgVectorCollectionIsolation::test_collection_isolation_reads_writes_deletes`
- `TestGitSshAndGlabSupport::test_is_ssh_git_url_and_build_authenticated_url_preserves_ssh`
- `TestGitSshAndGlabSupport::test_get_remote_head_sha_uses_ssh_url_when_no_token`
- `TestGitSshAndGlabSupport::test_glab_cli_token_fallback_for_gitlab`
- `test_import_and_supported_providers`
- `test_create_store_provider_aliases`
- `test_invalid_search_mode_raises`
- `test_ensure_collection_ddl_and_extension_permissions`
- `test_migration_and_dimension_mismatch_guard`
- `test_search_hybrid_and_lexical_fusion`
- `test_collection_isolation_reads_writes_deletes`
- `test_is_ssh_git_url_and_build_authenticated_url_preserves_ssh`
- `test_get_remote_head_sha_uses_ssh_url_when_no_token`
- `test_glab_cli_token_fallback_for_gitlab`

#### `tests/test_poller.py` (9 tests)
- `test_check_all_auto_sync_repos_triggers_sync`
- `test_check_all_auto_sync_repos_skips_up_to_date`
- `test_check_all_auto_sync_repos_deferred_when_indexing`
- `test_check_all_auto_sync_repos_no_repos`
- `test_check_all_auto_sync_repos_handles_error`
- `test_trigger_poller_check_now`
- `test_poller_daemon_lifecycle`
- `test_poller_worker_cycle`
- `test_poller_worker_disabled_interval`

#### `tests/test_portable_postgres.py` (6 tests)
- `test_find_free_port_returns_valid_port` - _Verifies that find_free_port returns an available TCP port on localhost._
- `test_portable_postgres_availability_detection` - _Verifies that PortablePostgresManager accurately detects when PostgreSQL binaries exist._
- `test_portable_postgres_initialize_cluster_writes_config` - _Verifies that initialize_cluster runs initdb and appends user-space tuning to postgresql.conf._
- `test_portable_postgres_start_and_stop_lifecycle` - _Verifies that start() launches pg_ctl, provisions database + vector extension, sets env vars, and stop() halts the cluster._
- `test_pg_ctl_start_does_not_capture_output_pipes` - _Verifies that pg_ctl start writes to a file instead of a pipe (an inherited pipe blocks start() forever on Windows)._
- `test_bootstrap_skips_when_database_url_already_set` - _Verifies that bootstrap_portable_postgres_if_needed respects an existing DATABASE_URL._

#### `tests/test_postgres_repo_add_248.py` (2 tests)
- `test_248_simulated_postgres_add_repo_and_path_without_pragma_abort` - _Reproduces issue #248 on a simulated PostgreSQL connection where PRAGMA aborts
the transaction, verifying POST /admin/api/repos, POST /admin/api/paths, and
PATCH language-overrides succeed with and without language_overrides._
- `test_248_native_postgres_add_repo_and_path` - _Integration test against real PostgreSQL when TEST_POSTGRES_URL is set._

#### `tests/test_postgres_unified_connection.py` (5 tests)
- `test_dict_row_compatibility` - _Verify DictRow supports dict lookup, index lookup, attribute access, and dict conversion._
- `test_convert_sql_placeholders` - _Verify placeholder conversion converts ? to :p1, :p2 and appends RETURNING id for inserts._
- `test_postgres_selection_never_creates_fallback_sqlite` - _Asserts that when PostgreSQL is selected, get_db_connection() returns the PostgreSQL adapter
and NEVER creates or queries the fallback SQLite index_cache.db file._
- `test_postgres_full_relational_crud_and_indexing` - _Tests full relational lifecycle (repositories, settings, credentials, indexing,
file summaries, AST symbols/routes/relationships, ADRs, search and deletion)
over the PostgresConnectionAdapter using an initialized test engine._
- `test_ensure_columns_postgres` - _Verify ensure_git_repositories_columns and ensure_file_summaries_columns run without error when on PostgreSQL._

#### `tests/test_processor_caching.py` (7 tests)
- `test_compute_text_hash`
- `test_process_file_content_populates_embedding_cache`
- `test_process_file_content_uses_cached_embeddings`
- `test_process_file_content_partial_cache_miss`
- `test_process_file_content_skips_embeddings_for_code`
- `test_process_file_content_doc_caching`
- `test_process_file_content_file_size_guard`

#### `tests/test_processor_summarization.py` (3 tests)
- `test_env`
- `test_large_file_auto_summarization`
- `test_large_file_disabled_summarization`

#### `tests/test_rag_pipeline.py` (14 tests)
- `TestKnowledgeRAG::test_tree_sitter_python_ast`
- `TestKnowledgeRAG::test_markdown_chunking`
- `TestKnowledgeRAG::test_hybrid_embeddings`
- `TestKnowledgeRAG::test_github_permalink`
- `TestKnowledgeRAG::test_ephemeral_clone_and_cleanup`
- `TestKnowledgeRAG::test_db_symbols_and_metadata`
- `test_api_routes_pydantic`
- `test_mcp_tools_pydantic`
- `test_tree_sitter_python_ast`
- `test_markdown_chunking`
- `test_hybrid_embeddings`
- `test_github_permalink`
- `test_ephemeral_clone_and_cleanup`
- `test_db_symbols_and_metadata`

#### `tests/test_reindex_on_format_change.py` (6 tests)
- `test_fingerprint_changes_with_chunk_settings_and_version`
- `test_full_indexing_reprocesses_local_files_once_after_format_change`
- `test_full_indexing_forces_stale_git_repos_and_stores_fingerprint_on_success`
- `test_forced_local_sync_ignores_mtime_cache_without_duplicates`
- `test_sync_local_repo_forces_only_that_repo`
- `test_sync_local_repo_skips_when_indexing_is_running`

#### `tests/test_rest_role_permissions.py` (4 tests)
- `test_anonymous_and_invalid_key_requests_denied` - _Anonymous or invalid/revoked requests receive 401 Unauthorized._
- `test_viewer_role_permissions` - _Viewer key can read resources but is denied content mutations & administrative settings (403)._
- `test_editor_role_permissions` - _Editor key can perform content mutations and syncs, but is denied administrative settings (403)._
- `test_admin_role_permissions` - _Admin key has full permissions across configuration, editor, and viewer endpoints._

#### `tests/test_ripgrep_and_query_router.py` (8 tests)
- `test_word_token_query_classification` - _Verify word-token query classification across lexical_exact, agent keyword-series lexical_keywords, and semantic_prose._
- `test_token_coverage_splits_camel_and_snake` - _Verify CamelCase and snake_case decomposition yields full word-token coverage across symbol, path, and code content._
- `test_ripgrep_grep_code_parity_pcre2_hidden_and_fallback` - _Verify default ripgrep scanning, broken symlink safety, PCRE2 lookarounds, hidden dotfiles, and Python fallback parity._
- `test_ripgrep_file_discovery_and_delta_scanner_parity` - _Verify ripgrep --files discovery matches Python os.walk delta scanning while ignoring dotfiles and node_modules._
- `test_parallel_early_return_beats_slow_embeddings_for_keyword_series` - _Verify exact queries make zero embedding calls and keyword-series queries return early from Track A without blocking on slow embeddings._
- `test_ast_chunking_preserves_whole_functions_up_to_4000_chars` - _Verify CODE_CHUNK_SIZE=4000 keeps complete functions and methods intact in a single AST chunk._
- `test_grep_code_skips_vector_store_when_all_targets_on_disk` - _Verify grep_code skips Qdrant store.grep_chunks() when all matching target repos exist locally on disk._
- `test_camelcase_exact_identifier_prioritized_over_subtokens` - _Verify exact CamelCase identifier tokens are preserved and ranked ahead of sub-token OR expansion._

#### `tests/test_route_specificity.py` (8 tests)
- `test_literal_segment_beats_parameter`
- `test_match_route_and_call_still_matches_the_general_route`
- `test_call_goes_to_most_specific_route`
- `test_method_and_repository_are_resolved_separately`
- `test_find_api_callers_general_route_skips_calls_of_specific_routes`
- `test_find_api_callers_specific_route_keeps_its_calls`
- `test_find_api_callers_without_known_route_keeps_every_match`
- `test_trace_path_external_callers_and_handlers_use_most_specific_route`

#### `tests/test_search_relative_paths.py` (3 tests)
- `test_store_hits_get_relative_paths_and_merge_with_track_a`
- `test_paths_outside_local_roots_keep_the_stored_path`
- `test_lexical_ast_hits_of_a_local_source_use_relative_paths` - _Track A (AST symbols, stored with the absolute disk path for a local source) runs for real here._

#### `tests/test_storage_api_routes.py` (4 tests)
- `test_storage_upload_and_get_file`
- `test_storage_upload_multipart_and_put`
- `test_storage_validation_and_errors`
- `test_ingestion_catalog_endpoint`

#### `tests/test_storage_vector_failures.py` (5 tests)
- `test_upsert_false_returns_500_rolls_back_disk_and_allows_retry`
- `test_delete_false_is_not_reported_as_success`
- `test_store_initialization_exception_rolls_back_upload`
- `test_failed_multichunk_upsert_removes_partial_vectors`
- `test_empty_replacement_succeeds_without_leaving_old_vectors`

#### `tests/test_summarizer.py` (12 tests)
- `test_db` - _Sets up an isolated SQLite database for summarizer testing._
- `test_generate_file_summary_success`
- `test_generate_file_summary_handles_litellm_exception`
- `test_get_or_create_summary_returns_cached_summary`
- `test_get_or_create_summary_cache_miss_reads_disk_and_persists`
- `test_get_or_create_summary_force_refresh_updates_existing_cache`
- `test_get_or_create_summary_litellm_failure_does_not_crash`
- `test_get_summarizer_service_uses_settings_model`
- `test_get_or_create_summary_nonexistent_file_raises_not_found`
- `test_get_or_create_summary_vector_store_failure_resilience`
- `test_get_or_create_summary_reads_via_file_reader`
- `test_generate_file_summary_truncates_huge_content`

#### `tests/test_text_decoding_and_nul_safety.py` (9 tests)
- `test_decode_source_bytes_returns_the_text_for_each_encoding`
- `test_decode_source_bytes_removes_stray_nul_from_utf8_text`
- `test_decode_source_bytes_keeps_very_short_input_as_utf8`
- `test_read_source_text_reads_a_powershell_style_utf16_file`
- `test_strip_nul_cleans_nested_structures_and_keeps_other_values`
- `test_upsert_removes_nul_from_content_payload_and_metadata`
- `test_upsert_skips_only_the_rejected_record_and_keeps_the_rest`
- `test_upsert_reports_failure_when_every_record_is_rejected`
- `test_rejected_record_warnings_do_not_log_the_chunk_text`

#### `tests/test_trace_callers_and_diagnose_198_193.py` (5 tests)
- `test_198_resolved_callers_rank_above_name_only_and_name_only_not_expanded`
- `test_198_time_budget_stops_traversal_and_sets_truncation_reason`
- `test_193_filler_words_excluded_from_error_terms_and_plain_query`
- `test_193_plain_language_low_score_candidates_dropped_with_search_hint`
- `test_193_server_instructions_and_tool_guidance_route_plain_descriptions_to_search`

#### `tests/test_trace_path_callee_noise.py` (7 tests)
- `test_private_members_are_visible_only_from_their_own_class`
- `test_callees_keep_production_symbols_and_group_library_calls`
- `test_include_unresolved_shows_every_call_as_a_node`
- `test_callers_skip_test_code_and_calls_that_cannot_reach_a_private_member`
- `test_a_test_target_still_shows_its_test_callees`
- `test_mcp_answer_is_smaller_by_default`
- `test_callee_nodes_show_the_call_site_and_where_the_callee_is_defined`

#### `tests/test_trace_path_case_insensitive.py` (2 tests)
- `test_lowercase_symbol_resolves_to_the_indexed_symbol`
- `test_graph_traversal_sql_has_no_sqlite_only_collation`

#### `tests/test_trace_path_compact.py` (3 tests)
- `test_trace_nodes_have_no_permalinks_by_default_but_the_target_keeps_one`
- `test_include_permalinks_returns_them_on_every_node`
- `test_compact_answer_drops_the_four_node_permalinks`

#### `tests/test_trace_path_di_callers.py` (2 tests)
- `test_same_named_methods_get_only_their_injected_callers`
- `test_undecidable_calls_are_kept`

#### `tests/test_trace_path_own_class_and_test_doubles.py` (4 tests)
- `test_test_projects_and_folders_count_as_test_code`
- `test_calls_without_a_receiver_get_the_own_class`
- `test_a_method_the_class_does_not_declare_stays_bare`
- `test_trace_reaches_the_repository_through_own_class_calls_and_the_real_implementation`

#### `tests/test_trace_path_unknown_class.py` (4 tests)
- `test_unknown_class_gives_candidates_and_no_merged_graph`
- `test_known_names_still_trace`
- `test_unknown_bare_name_has_no_candidates`
- `test_candidates_merge_copies_of_the_same_source` - _The same source indexed as many repos gives one candidate per symbol, file, and line, not one per copy._

#### `tests/test_usage_fix_237.py` (3 tests)
- `test_237_diagnose_keeps_hybrid_lexical_and_track_a_hits_at_dense_weight_08` - _At dense_weight=0.80, Track B lexical-only (0.09) and Track A solo (0.15) hits must not be dropped by a 0.20 floor._
- `test_237_spec_domain_folder_in_csharp_not_dropped_as_test_path` - _Production C#/Java/Python classes in Spec/ or Specs/ folders must not be misclassified as tests._
- `test_237_mcp_diagnose_issue_debug_flag_controls_query_debug_field` - _MCP handle_diagnose_issue omits query_debug by default and includes it when debug=True._

#### `tests/test_usage_fixes_191_195.py` (11 tests)
- `test_191_single_repo_sync_marks_fingerprint_so_startup_does_not_force_reindex`
- `test_191_deleting_repo_clears_index_format_fingerprint`
- `test_192_modified_file_keeps_old_chunks_and_symbols_until_batch_persists`
- `test_192_search_tools_include_index_status_while_repo_is_syncing`
- `test_193_plain_language_diagnose_matches_semantic_search_results`
- `test_193_error_terms_exclude_alphanumeric_data_values_but_keep_cobol_and_code`
- `test_194_read_file_nonexistent_path_in_ephemeral_repo_says_not_in_repo_with_suggestions`
- `test_194_mcp_handle_read_file_surfaces_not_in_repo_message`
- `test_195_default_timeout_is_60s_and_description_documents_budget`
- `test_195_timeout_returns_completed_partial_results_and_guidance`
- `test_195_handle_execute_script_includes_partial_results_on_timeout`

#### `tests/test_usage_fixes_201_205.py` (9 tests)
- `test_201_guessed_path_suggests_shorter_stem_and_omits_not_indexed`
- `test_202_pgvector_grep_applies_path_filter_before_sql_limit`
- `test_202_folder_filter_works_across_qdrant_and_chroma_chunk_scanners`
- `test_202_postgres_regex_word_boundary_translation_and_escaped_punct_fallback`
- `test_203_csharp_header_chunks_and_preserved_indent_roundtrip`
- `test_203_read_file_reports_missing_lines_when_header_chunks_absent`
- `test_204_tail_endregion_fragments_not_emitted_and_demoted_at_query_time`
- `test_204_search_total_and_returned_never_exceed_limit`
- `test_205_pgvector_uses_stored_fts_column_and_migrates_legacy_index`

#### `tests/test_usage_fixes_208_212.py` (10 tests)
- `test_208_pgvector_schema_migration_logs_and_builds_new_fts_before_drop`
- `test_208_ready_and_stats_return_migrating_without_blocking`
- `test_208_windows_uses_selector_event_loop_override`
- `test_209_batch_heartbeat_slow_warning_eta_and_summary`
- `test_209_is_indexing_and_stats_true_during_repo_sync`
- `test_210_pgvector_dense_query_enables_iterative_scan_and_falls_back_on_old_pgvector`
- `test_210_hybrid_dense_empty_logs_warning_and_sets_flag`
- `test_210_single_word_routing_and_dense_fill`
- `test_211_pgvector_file_chunks_uses_indexed_rel_path_first_and_batches`
- `test_212_multiline_line_anchors_across_pgvector_qdrant_and_chroma`

#### `tests/test_usage_fixes_215_218.py` (5 tests)
- `test_215_concurrent_index_ddl_runs_with_zero_open_transactions_and_rebuilds_invalid_index` - _Asserts active_tx == 0 during every CONCURRENTLY statement and INVALID indexes are rebuilt._
- `test_215_real_postgres_concurrent_index_migration_no_deadlock` - _Integration test against real Postgres: populated table + missing file-lookup index completes cleanly._
- `test_216_html_classified_as_doc_and_code_search_caps_per_file_in_all_modes`
- `test_217_concurrent_mcp_tool_calls_run_in_parallel_not_serialized` - _8 parallel handle_search calls sleeping 0.25s each must complete in ~0.3-0.8s, not ~2.0s._
- `test_218_read_file_resolves_unique_suffix_and_ranks_ambiguous_suffixes_first`

#### `tests/test_usage_fixes_219.py` (5 tests)
- `test_219_llm_report_expansion_caches_by_hash_and_falls_back_on_error`
- `test_219_heuristic_splits_clauses_and_prunes_low_df_and_test_only_tokens`
- `test_219_rrf_fusion_diversifies_files_and_folders_with_evidence`
- `test_219_diagnose_issue_expands_plain_language_and_skips_when_resolved`
- `test_219_mcp_search_expand_flag_returns_queries_and_areas`

#### `tests/test_usage_fixes_222_224.py` (6 tests)
- `test_222_llm_expansion_omits_temperature_and_retries_400_for_reasoning_models`
- `test_222_llm_failure_logs_once_per_model_and_reports_expansion_mode`
- `test_223_round2_grounds_in_round1_symbols_and_reaches_rule_file`
- `test_223_best_of_each_query_slot_preserves_strong_single_query_hit`
- `test_224_search_auto_expands_plain_language_reports_and_respects_expand_false`
- `test_224_instructions_and_tool_descriptions_align_on_search_expansion`

#### `tests/test_usage_fixes_227_228.py` (5 tests)
- `test_227_prose_slashes_are_not_routes_and_auto_expand_triggers`
- `test_227_real_http_routes_still_detected_and_skip_auto_expand`
- `test_228_transient_503_retries_once_and_round1_fallback_not_cached_under_llm_key`
- `test_228_round2_llm_failure_skips_noisy_symbol_fallback_and_reports_per_round_status`
- `test_228_llm_failure_counters_logged_and_exposed_in_admin_stats`

#### `tests/test_usage_fixes_231_232.py` (6 tests)
- `test_231_tiny_interface_demoted_in_all_scopes_and_blocks_lexical_early_return`
- `test_231_scope_all_keeps_top_scope_code_hit_in_top_5` - _A query whose top `scope=code` hit is the rule file must keep that hit in the top 5 for `scope=all`._
- `test_232_corpus_key_nouns_query_picks_rarest_symbol_backed_nouns`
- `test_232_expansion_cache_expires_after_ttl`
- `test_232_round2_second_ranked_file_keeps_per_query_slot_and_logs_debug` - _When a round-2 query ranks the rule file 2nd (at dense_weight=0.8), it must NOT be dropped from areas, and debug info must show before/after filter top 3._
- `test_232_evaluation_set_five_samples_per_report_survives_unlucky_llm_samples` - _Fixed evaluation set run 5 times per report with cache cleared (including 0-of-5 unlucky LLM samples) must consistently find every answer file._

#### `tests/test_utf16_file_reads.py` (4 tests)
- `test_text_samples_are_not_binary`
- `test_real_binary_sample_is_binary`
- `test_read_file_returns_the_text_of_a_utf16_file`
- `test_read_file_still_refuses_real_binary_files`

#### `tests/test_version_consistency.py` (2 tests)
- `test_backend_mcp_and_frontend_versions_match_the_release_manifest`
- `test_ui_source_has_no_hard_coded_version` - _The header badge reads __APP_VERSION__ (from frontend/package.json at build time), not a literal._

#### `tests/test_webhooks.py` (12 tests)
- `test_github_webhook_no_secret`
- `test_github_webhook_with_secret_valid_and_invalid`
- `test_gitlab_webhook_with_token`
- `test_gitea_webhook_with_signature`
- `test_bitbucket_webhook_payload`
- `test_unregistered_repo_ignored`
- `test_branch_mismatch_ignored`
- `test_auto_sync_disabled_ignored`
- `test_malformed_json_payload`
- `test_missing_repo_url_payload`
- `test_verify_hmac_sha256_helper`
- `test_parse_webhook_payload_helper`

### 6.2 Frontend Vitest Tests (`frontend/src/tests/`)

#### `AIGatewaySettings.test.tsx` (3 tests)
- renders masked api key and exposes change key input when clicked
- submits updated settings with new key
- discovers models and populates dropdown selections

#### `App.test.tsx` (6 tests)
- renders header, status indicators, and default Overview tab
- switches between tabs on navigation click
- renders Syncing... engine state badge when is_indexing is true
- toggles mobile navigation drawer and closes upon tab selection
- renders vector database health badge in header when vector_db_status is present
- renders PostgreSQL (pgvector) provider and unhealthy status badge in header

#### `AuthModal.test.tsx` (5 tests)
- manages localStorage token read/write/clear correctly
- renders AuthModal when isOpen is true
- shows warning alert when AUTH_ENABLED=true and isUnauthorized=true
- allows saving token and calling checkAuthStatus
- handles clearing token via Clear Token button

#### `CodeNavigator.test.tsx` (6 tests)
- renders toolbar, hero layout, and fetches initial tree data
- handles density mode switching and persists to localStorage
- loads file outline on file selection and symbol impact on symbol selection
- supports caller click-through navigation jumping to caller file and symbol
- handles repo switcher change and re-fetches tree
- handles external navigation and permits subsequent repo changes without loop

#### `DiagnosticsViewer.test.tsx` (10 tests)
- renders log records, badges, and controls
- filters logs by log level buttons
- filters logs by search input
- expands and collapses traceback details
- toggles auto-scroll option
- refreshes logs on refresh button click
- clears logs on button click after confirmation
- does not clear logs if confirmation is cancelled
- displays error toast when log fetching fails
- renders responsive layout elements for toolbar, search input, and log entry stream

#### `EmbeddingSettings.test.tsx` (9 tests)
- renders loading state when embedding configuration is not yet loaded
- renders active status with hardware metrics and API model parameters
- handles API endpoint URL updates in form fields
- handles changes to CPU threads and batch size
- renders model discovery controls and triggers onDiscoverModels when button clicked
- renders discovered model dropdowns and allows selecting models
- displays discovery error banner when LiteLLM is unreachable
- switches to manual input when Custom is selected from dropdown or link clicked
- disables discover button and shows spinner while isDiscovering is true

#### `FileSettings.test.tsx` (2 tests)
- renders settings fields and loads data from api
- submits updated settings when Save button is clicked

#### `GitRepoDrawerAndActions.test.tsx` (7 tests)
- opens webhook modal, displays URL & instructions, and copies URL
- closes webhook modal via close button and backdrop click
- triggers repo deletion, calls refreshStats, and removes repo optimistically
- handles errors when loading repos, adding repo, syncing repo, and deleting repo
- renders mobile cards for repositories with action buttons and auto-sync toggles
- opens and closes RepoSyncDrawer when Live Logs button is clicked
- displays loading state initially and then renders loaded repositories seamlessly

#### `GitRepoManager.test.tsx` (6 tests)
- renders repository list with status badges, auto-sync buttons, and details
- shows empty state when no repositories are registered
- opens modal, handles cancel, and submits new repository registration
- triggers repo sync, refreshes stats, and updates status optimistically
- toggles auto-sync state and sends PATCH request
- handles auto-sync toggle error with rollback and error toast

#### `IngestionCatalogViewer.test.tsx` (5 tests)
- renders summary catalog with git repos, monitored paths, and local storage stats
- switches source type filters (git, monitored_path, local_storage)
- toggles detail level to detailed and renders ingested files list
- applies search and extension filters
- renders 4 distinct aligned stat cards with formatted badges and no emojis

#### `LocalPathManager.test.tsx` (8 tests)
- renders configured paths correctly
- renders mobile cards for local search paths with delete button
- supports folder navigation drilling and parent directory climbing in browser
- selects a single file directly from browser and sets file path type
- customizes repo alias, category, and recursive options before saving and refreshes stats
- deletes path when delete button is confirmed and refreshes stats
- handles errors when loading paths, adding path, deleting path, and browsing
- renders loading state initially and transitions to empty state when no paths are configured

#### `LocalStorageManager.test.tsx` (6 tests)
- renders storage header, upload button, and tree view
- supports folder navigation drilling and climbing back
- opens upload modal, submits new file with custom category, and refreshes stats
- opens preview modal, displays file text, and closes modal
- replaces file content, updates vector store, and provides feedback
- deletes file upon confirmation and refreshes list and stats

#### `LocalStorageModals.test.tsx` (4 tests)
- renders PDF files with red PDF icon in files table
- intercepts .pdf upload, fetches preview data, opens PdfPreviewModal, and ingests on confirm
- displays PDF notice and hides text textarea when upload path is a PDF
- prevents direct text replacement of PDF files in replace modal

#### `MultiLanguageAndRebuildFlow.test.tsx` (4 tests)
- prompts confirmation and retries with rebuild_index=true when POST /admin/api/settings/embedding returns 400
- displays COBOL, C#, TSX, TypeScript, JavaScript, and Python badges in IngestionCatalogViewer detailed table
- classifies and formats COBOL and C# AST symbol kinds across NavigatorOutline, OmniSearch, Inspector, and CodeViewer
- filters compiled frontend/framework bundle artifacts from topology graph data

#### `NavigatorBreadcrumbs.test.tsx` (4 tests)
- renders repo badge and clickable path segments
- triggers back and forward history buttons
- disables history buttons when navigation history bounds are reached
- toggles sidebar on sidebar button click

#### `NavigatorCodeViewer.test.tsx` (6 tests)
- renders line numbers and code lines
- highlights target line range and calls scrollIntoView
- toggles callers and impact drawer
- copies full code to clipboard when clicking Copy Code button
- copies permalink to clipboard when clicking Copy Link button
- renders fallback when content is empty

#### `NavigatorInspector.test.tsx` (10 tests)
- renders empty placeholder when no symbol is selected
- renders doc reader when fileContent is provided without an impact symbol
- renders symbol metadata and metrics
- renders route details card
- renders signature code and docstring
- copies permalink to clipboard on button click
- calls onSelectCaller when a caller is clicked for click-through navigation
- renders outgoing callees and imports
- calls onSelectCallee when a clickable callee is clicked for cross-file navigation
- renders loading state when loading is true

#### `NavigatorOmniSearch.test.tsx` (10 tests)
- renders omni-search input with placeholder
- fetches matches when user types and displays floating overlay
- navigates with keyboard and selects on Enter
- closes dropdown on Escape key
- displays empty state when query returns no matches
- handles fetch error gracefully without crashing
- closes dropdown when clicking outside the container
- supports ArrowUp navigation within bounds
- renders container prefix and highlights query match in symbol and path
- focuses search input when pressing Ctrl+K

#### `NavigatorOutline.test.tsx` (9 tests)
- renders empty placeholder when outline is null or empty
- renders read document button and handles click when onReadDoc is provided
- renders file header with filepath and symbols
- renders route badges for route symbols
- filters symbols by category chips
- filters symbols using the search input
- calls onSelectSymbol when a symbol item is clicked
- highlights the selected symbol card
- renders loading skeleton when loading is true

#### `NavigatorTree.test.tsx` (9 tests)
- renders directory nodes and root files
- expands and collapses directory nodes on click
- displays symbol count and route count badges
- calls onSelectFile when a file node is clicked
- highlights the selected file
- filters nodes based on search input
- handles expand all and collapse all buttons
- supports keyboard navigation up/down/enter
- renders loading state when loading is true

#### `NeighborhoodView.test.tsx` (10 tests)
- renders breadcrumb trail, focal node, and incoming/outgoing columns
- clicking a breadcrumb calls onNavigateBreadcrumb with index
- clicking the Back button jumps to the previous breadcrumb
- clicking hop radius toggle calls setHopRadius
- clicking a neighbor node in the canvas calls onSelectFocalNode
- clicking Focus and Inspect quick action buttons in sidebar columns calls callbacks
- double clicking a neighbor node in canvas calls onSelectNodeDetails
- handles null and empty graphData gracefully
- filters neighbor nodes when typeFilters are provided
- renders direct focal node selector and allows picking any file/node

#### `Overview.test.tsx` (8 tests)
- renders loading state when stats is null
- renders metrics, specs, and top keywords accurately
- renders PostgreSQL (pgvector) vector store specs correctly
- renders repository count correctly using legacy git_repos fallback when repos_count is undefined
- triggers reindex and calls refreshStats on success
- handles reindex API error gracefully
- renders system specs with responsive word wrapping and badge elements
- renders live vector database status badge when vector_db_status is provided

#### `PdfPreviewModal.test.tsx` (7 tests)
- renders header, document metrics, and default page text tab
- navigates through pages using Next and Prev buttons
- allows jumping to a specific page via page select dropdown
- toggles to sample vector chunks tab and displays chunk cards
- calls onConfirm when clicking Confirm & Ingest to Vector DB
- shows loading state on confirm button when isIngesting is true
- calls onCancel when clicking Cancel or close button

#### `RepoListTable.test.tsx` (10 tests)
- renders loading state when isLoading is true and repos array is empty
- renders empty state when not loading and repos array is empty
- renders repos with standard statuses (synced, error, pending)
- renders multi-phase progress badge, progress bar, and active file caption when syncing
- clicking progress badge or progress bar container calls onOpenSyncDrawer with repo id
- renders Live Logs button in actions and triggers onOpenSyncDrawer on click
- handles onSync, onToggleAutoSync, onOpenWebhook, and onDelete callbacks
- renders fallback progress information when sync job is syncing but without active job state
- renders mobile card with progress bar, active file caption, and logs action button
- renders provider icons for GitLab, Gitea, Bitbucket, and Generic Git

#### `RepoSyncDrawer.test.tsx` (21 tests)
- does not render anything when isOpen is false
- renders drawer header with title, status badge, and elapsed timer
- renders close button and closes drawer when clicked or backdrop clicked
- renders 5-stage stepper with completed, active, and pending steps
- renders all 5 stages as completed when status is synced
- renders error state and last error message when status is error
- shows and calls onCancelSync button when status is syncing
- renders log messages with level styling and handles search filter
- shows empty state when no logs exist
- copies logs to clipboard when Copy Logs button is clicked
- toggles autoscroll checkbox in terminal toolbar
- connects to SSE endpoint and seeds initial snapshot via init event
- init
- updates job progress upon receiving progress event
- init
- progress
- appends log entries upon receiving log event
- init
- log
- cancels sync by calling /admin/api/repos/{id}/cancel-sync
- closes EventSource on unmount

#### `RetainCommitsControls.test.tsx` (2 tests)
- renders retain commits input on AddRepoModal and calls setRetainCommitsCount
- renders history retention badge on RepoListTable and prompts for edit

#### `SearchInspector.test.tsx` (11 tests)
- renders initial prompt and inputs
- switches search mode and updates UI controls
- adjusts hybrid split slider and presets
- performs search and renders matching hit cards with score breakdowns and signature
- invokes onOpenInNavigator when Open in Navigator button is clicked
- displays empty results message when no hits found
- handles search API failure with error display
- performs doc search with repo filter and renders documentation hits
- copies code snippet when Copy button is clicked
- renders hits with missing AST metadata and null scores without error
- handles network error during search gracefully

#### `Settings.test.tsx` (8 tests)
- renders vector database panel, auto-sync panel, multi-provider token boxes, rate limits, and host vault list
- handles empty stats or fallback provider auth structure and vector store load error
- switches vector store form fields between Qdrant and pgvector and changes default paths/urls
- tests vector store connection successfully and displays success feedback banner
- handles vector store connection test failure and network error
- executes vector store backend switch with user confirmation and refreshes stats
- cancels vector store backend switch when confirmation is dismissed
- handles vector store backend switch API failure

#### `SettingsProvidersAndModels.test.tsx` (10 tests)
- saves new tokens for GitHub, GitLab, and Gitea
- handles token save failures gracefully
- clears tokens with confirmation
- opens host modal, creates new credential, and handles cancel & duplicate error
- deletes host credential and handles cancellation / delete error
- handles loadHostCredentials network failure gracefully
- renders responsive mobile card list for host credentials and handles mobile deletion
- renders embedding engine settings panel with current CPU threads, batch size, and system hardware
- updates thread cap and batch size and saves embedding settings
- handles embedding save failure and load errors gracefully

#### `SettingsVectorAndSync.test.tsx` (11 tests)
- renders auto-sync settings panel with loaded interval, secret placeholder, and webhook endpoint URL
- changes polling interval and saves auto-sync settings
- enters new global webhook secret and saves settings successfully
- toggles webhook secret visibility between masked and unmasked
- clears global webhook secret with confirmation
- cancels clearing global webhook secret when confirmation is dismissed
- clears unsaved pending secret input without API call when no secret is stored
- copies webhook endpoint URL to clipboard
- handles clipboard copy failure gracefully
- handles auto-sync load and save API errors gracefully
- dynamically syncs vectorStore state when stats prop updates

#### `ThemeSettings.test.tsx` (7 tests)
- renders theme options with Deep Ocean as default when no storage exists
- switches theme to Lavender Haze on click and updates localStorage and documentElement
- switches theme to Amber Warmth on click and updates localStorage and documentElement
- loads saved theme from localStorage on initial render
- getSavedTheme and applyTheme utility functions handle storage correctly
- resolves legacy alias themes and falls back to default on invalid stored theme
- displays toast message upon switching theme

#### `ToastContext.test.tsx` (5 tests)
- throws error when useToast is called outside of ToastProvider
- displays success toast and auto-dismisses after timeout
- displays error, info, and warning toasts with appropriate CSS classes and icons
- supports showToast method with customizable toast types
- dismisses toast immediately when clicking dismiss button

#### `TopologyCanvas2D.test.tsx` (16 tests)
- renders canvas element with data-testid and built-in control buttons
- invokes canvas rendering pipeline with clearRect, transforms, edges, and nodes
- sets line dash for styled dashed edges like IMPORTS and ROUTES_TO
- clicking Zoom In, Zoom Out, and Reset View triggers viewport transformations
- clicking Fit to View calculates bounding box and adjusts zoom and pan
- clicking Export PNG generates data URL and triggers download
- spatial hit-testing clicks on a node and calls onSelectNode
- hovering over a node updates hover state without selecting
- supports background panning when dragging empty canvas space
- supports dragging nodes and triggers onNodePositionChange
- handles wheel events to zoom around mouse cursor
- renders empty state when node list is empty
- guards coordinates with isFinite to prevent NaN rendering errors
- returns empty array when nodes array is empty or undefined
- relaxes node positions and respects custom physicsConfig
- handles NaN or invalid parameters safely by falling back to defaults

#### `TopologyControls.test.tsx` (16 tests)
- exports ARCHITECTURE_PRESET_OPTIONS with 4 predefined presets
- renders all 4 architectural presets in the toolbar
- clicking a preset triggers onSelectPreset with the correct preset key
- renders filter chips with live node counts when nodeCounts is provided
- renders filter chips without count badges when nodeCounts is not provided
- toggles filter chips and triggers setTypeFilters updater
- renders Physics button and triggers onTogglePhysics when in canvas mode
- adds active class to Physics button when isPhysicsOpen is true
- renders canvas-specific controls in canvas mode (depth, nodeLimit, hideOrphans, autoFit)
- renders neighborhood-specific controls in neighborhood mode (hopRadius toggle)
- handles switching viewMode between neighborhood and canvas
- handles repository selection change
- renders root node indicator and allows clearing root focus
- handles search input, autocomplete list, and node focusing
- triggers SVG and JSON export callbacks
- falls back to legacy viewType buttons when onSelectPreset is not provided

#### `TopologyExplorer.test.tsx` (10 tests)
- renders toolbar, repository selector, view mode switcher, architectural presets, and default neighborhood view
- handles toggling between neighborhood view and global 2d canvas view
- handles breadcrumb navigation and focal node selection in neighborhood view
- opens slide-over inspector drawer on node inspect click and renders details
- filters search matches and focuses on matching node
- triggers SVG and JSON exports on button click
- handles error state when topology API fails
- renders TopologyMinimap with dynamic bounding box viewBox
- findInitialFocalNode prioritizes entrypoints and non-test hub files over test files
- computeInitialLayout scales layout bounds dynamically for generous spacing

#### `TopologyExplorerControls.test.tsx` (8 tests)
- handles switching architectural presets and queries topology with dynamic view_type
- displays live node counts next to filter chips
- toggles individual filter chips and updates activePreset accordingly
- opens and closes physics controls popover in 2d canvas mode and handles preset selection & localStorage persistence
- handles changing repository selection and depth in canvas mode
- handles changing node limit in canvas mode and queries topology with limit parameter
- toggles hide orphans to filter disconnected nodes in canvas mode
- findMatchingPreset identifies exact matching presets or returns null for custom configurations

#### `TopologyPhysicsControls.test.tsx` (15 tests)
- renders header, preset buttons, sliders, and action buttons when open
- renders nothing when isOpen is false
- renders when isOpen is undefined (defaults to open)
- renders close button when onClose is provided and triggers callback on click
- does not render close button when onClose is not provided
- exports PHYSICS_PRESET_ITEMS with 4 items
- marks the active preset with active class when config matches preset values
- calls onSelectPreset with the correct key when a preset button is clicked
- exports PHYSICS_SLIDER_DEFS with all 6 required force-directed parameters
- renders all 6 sliders with initial values, bounds, and step attributes
- displays formatted readout values for each slider (including px and decimal precision)
- triggers onChangeConfig when slider values change
- safely parses numeric values and ensures numbers rather than strings are emitted
- calls onReRelax when clicking Re-Relax Layout button
- calls onResetDefaults when clicking Reset Defaults button

#### `VectorStoreSettings.test.tsx` (10 tests)
- renders loading placeholder when isLoadingVs is true and vectorStore is null
- renders fallback when not loading and vectorStore is null
- renders active vector backend specifications correctly for Qdrant Embedded
- renders active vector backend specifications correctly for PostgreSQL (pgvector) with Unhealthy status
- handles provider and mode changes
- handles storage path and collection input updates in embedded mode
- handles remote url input update in remote mode
- renders feedback banners for success and error states
- triggers test connection and switch backend actions
- disables buttons and shows spinner during testing or switching

### 6.3 Playwright End-to-End User Journeys (`frontend/e2e/`)

- 10. saves GitHub personal access token and verifies rate limit update
- 11. clears GitHub token with confirmation dialog
- 18. [Mobile] Add Repository modal renders correctly on mobile viewport and registers repo
- 19. [Mobile] filesystem browser modal navigates and selects path on mobile viewport
- 23. opens Webhook setup modal, displays copyable endpoint, and shows provider setup guides
- 24. configures auto-sync polling schedule and manages global webhook secret in Settings
- 2. adds a new Git repository via modal and verifies table/card update + toast
- 3. triggers single-repo sync and verifies status feedback
- 4. deletes a repository with window.confirm dialog verification
- 5. renders repository error status with last_error diagnostic message
- 6. opens filesystem browser, navigates directories, and selects folder for local path
- 7. adds local path and deletes local path with confirmation
- 16. [Mobile] renders repositories as responsive cards with sync and delete actions
- 17. [Mobile] renders local paths as responsive cards with category badges and actions
- 22. toggles repository auto-sync ON/OFF with optimistic UI update and toast confirmation
- 1. navigates through all tabs including Diagnostics & Logs
- 8. executes hybrid search with target type toggle (code vs doc) and repo filter
- 9. handles empty search query and error response states
- 12. triggers Reindex All Sources on Overview tab
- 13. filters, searches, and clears logs in Diagnostics & Logs tab
- 14. [Mobile] hamburger menu button opens and closes navigation drawer
- 15. [Mobile] selecting a tab in drawer navigates to view and auto-closes drawer
- 20. [Mobile] performs search and renders responsive result item on mobile viewport
- 21. [Mobile] log viewer filter pills, search bar, and traceback toggle operate cleanly on mobile
- 1. renders multi-stage progress chip, percentage, and current file in table and mobile card
- 2. opens RepoSyncDrawer when clicking progress chip and renders 5-stage checklist and overall progress
- 3. opens RepoSyncDrawer via
- 4. dismisses RepoSyncDrawer via close button and backdrop click
- 5. displays error state in drawer with highlighted failing step and error details
- 6. displays completed synced state with all 5 stages marked complete and 100% progress
- 7. triggers sync action and handles cancel sync from drawer
- 8. validates responsive layout containment on desktop and mobile viewports
- 1. Overview Tab - Desktop Layout Audit (1080p)
- 2. Overview Tab - Samsung Galaxy S25+ Mobile Layout & Touch Ergonomics
- 3. Git Repositories Tab - Mobile Card Layout & Action Touch Targets
- 4. Local Paths Tab - Mobile Card Layout Stability
- 5. Settings Tab - Vector Store & Embedding Engine Layout Audit
- 6. Diagnostics & Logs Tab - Log Container & Filter Layout Stability
- 7. Add Repository Modal - Layout Shift & Center Alignment
- 8. Navigator Tab - Desktop 3-Pane Zero Element Collisions & Layout Fit
- 9. Navigator Tab - Mobile Responsive Stack & Layout Fit
- 3. Symbol Outline & Category Filtering: loads symbols, filters by category chips, and searches
- 8. Document Reader: opens markdown document, renders full content and switches between rendered and source view
- 9. Omni-Search & Synchronized Full-File Code Viewer: searches across symbols, opens full source, highlights target line with zero layout shift
- 1. Navigation and Initial Load: mounts CodeNavigator container, toolbar, and stats
- 2. File Tree Interaction: hierarchical structure, expand/collapse, and search filtering
- 4. Impact Inspector & Route Details: displays metrics, route card, signature, and copy permalink
- 5. Caller Click-Through Navigation: jumps from caller card in inspector to caller file and symbol
- 6. Density Mode Toggling: toggles Compact, Balanced, and Spacious layout modes
- 7. Responsive Layout Audit: zero overflow, zero element collisions, and stable layout across desktop and mobile
