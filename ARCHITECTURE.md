# Architecture: ContextCortex (v2.28.11) <!-- x-release-please-version -->

ContextCortex provides fast, local, syntax-aware semantic and hybrid search over codebases, git repositories, markdown notes, architecture documents, and system documentation. It is built natively on the **Model Context Protocol (MCP) SDK 2.0.0+** using `FastMCP`, with an integrated FastAPI web engine, real-time diagnostic logging, pluggable relational and vector store backends (PostgreSQL 16 with `pgvector`, Qdrant, and SQLite), automatic polling daemons, multi-provider webhooks, interactive dependency topology graph explorer, RFC 9728 OAuth 2.1 Protected Resource Server, 3-tier API key RBAC, and a React 19 administrative dashboard.

All backend services and frontend components are modularized into cohesive packages with a strict **sub-500 LOC per file** maintainability floor.

---

## 🏗️ High-Level System Architecture

```mermaid
flowchart TD
    subgraph Clients["MCP & Web Clients"]
        Claude["AI Coding Agents / MCP Clients<br/>(Cursor, Claude Desktop, Antigravity, Windsurf)"]
        Browser["Admin Dashboard<br/>(ContextCortex Dashboard - React 19)"]
    end

    subgraph Server["FastAPI Core & FastMCP 2.0 Application (main.py)"]
        FastAPI["FastAPI App (Lifespan Session Manager)"]
        AuthMiddleware["Auth & RBAC Layer (app/services/auth/)"]
        FastMCP["FastMCP Server (app/mcp/mcp_server.py)"]
        SSE["SSE Transport (/sse, /messages/)"]
        HTTP["Streamable HTTP Transport (/mcp)"]
        WellKnown["RFC 9728 Protected Resource<br/>(/.well-known/oauth-protected-resource)"]
        AdminAPI["Admin REST API Routers (app/api/routers/*)<br/>(repositories, settings, navigator, auth, storage, ingestion)"]
        Webhooks["Webhook Ingestion (app/api/webhooks.py)"]
        LogBuffer["Diagnostic Ring Buffer (app/services/logger.py)"]
    end

    subgraph ModularServices["Core Modular Services (app/services/)"]
        subgraph AuthPkg["app/services/auth/"]
            AuthSrv["service.py"]
            KeySrv["key_service.py"]
            JwtVal["jwt_validator.py"]
            AuthModels["models.py"]
        end

        subgraph DatabasePkg["app/services/database/"]
            SchemaCore["schema.py (SQLAlchemy Core)"]
            EngineMgr["engine.py (Connection Pool & Retries)"]
            DBConn["connection.py"]
            Creds["credentials.py"]
            SyncCfg["sync_config.py"]
            ADRDb["adrs.py"]
            EmbCacheDb["embedding_cache.py"]
        end

        subgraph VectorStorePkg["app/services/vector_store/"]
            VSBase["base.py"]
            VSManager["manager.py"]
            PgVectorStore["pgvector_store.py (HNSW Cosine)"]
            QdrantStore["qdrant_store.py (Dense + BM25)"]
        end

        subgraph ChunkingPkg["app/services/chunking/"]
            TSLoader["tree_sitter_loader.py"]
            TextChunk["text_chunker.py"]
            SymExtract["symbol_extractor.py"]
            CobolExtract["cobol_extractor.py"]
            RouteExtract["api_route_extractor.py"]
        end

        subgraph IndexingPkg["app/services/indexing/"]
            IdxState["state.py"]
            GitSync["git_syncer.py"]
            GitDelta["git_delta_scanner.py"]
            LocalSync["local_syncer.py"]
            ProcFile["processor.py"]
        end

        subgraph TopologyPkg["app/services/topology/"]
            GraphBuilder["graph_builder.py"]
            NodeDetails["node_details.py"]
            GraphFilters["graph_filters.py"]
            TopoHelpers["helpers.py"]
        end

        NavigatorSrv["Codebase Navigator Service (navigator.py)<br/>Hero Tree, AST Outline & Impact Engine"]
        OmniSearchSrv["Omni-Search Command Palette (omni_search.py)<br/>Fuzzy Repo, File & Symbol Ranking"]
        FileReaderSrv["Source & Doc Reader (file_reader.py)<br/>Full Code & Markdown Content Delivery"]
        LocalStorageSrv["Local Storage Service (local_storage.py)<br/>Path Traversal Defense & File Trees"]
        GitMgr["Universal Shallow Git Ingestion (git_manager.py)<br/>Ephemeral & Persistent Clones"]
        Embeddings["AI Gateway & Embedding Engine (embeddings.py, llm_client.py)<br/>OpenAI-Compatible Dense + Sparse BM25 + Extra Headers"]
        Search["Calibrated Hybrid Search (search.py)"]
        Poller["Auto-Sync Poller Daemon (poller.py)"]
        ADRService["ADR Parser & Lifecycle (adr.py)"]
    end

    subgraph PersistentStorage["Pluggable Persistent Storage"]
        subgraph RelationalDB["Relational Backend (SQLAlchemy 2.0)"]
        PostgresDB[("PostgreSQL 16 Engine<br/>(pgvector/pgvector:pg16)")]
        SQLiteDB[("SQLite WAL Engine<br/>(index_cache.db)")]
        end
        subgraph VectorEngines["Vector Search Backends"]
        PgV["pgvector (HNSW Cosine)"]
        Qdrant["Qdrant (Hybrid Dense+BM25)"]
        end
        LocalStorageDir[("Managed Local Storage<br/>(DATA_DIR/storage)")]
        PersistentRepoDir[("Persistent Shallow Clones<br/>(DATA_DIR/repos/{repo_name})")]
    end

    Claude -->|Authorization: Bearer cc_... or JWT| SSE
    Claude -->|Authorization: Bearer cc_... or JWT| HTTP
    Claude -->|OAuth Discovery| WellKnown

    SSE --> AuthMiddleware
    HTTP --> AuthMiddleware
    AuthMiddleware --> FastMCP

    Browser -->|REST API /admin/api/*| AdminAPI
    Browser -->|Webhooks /api/webhooks/*| Webhooks

    AdminAPI --> AuthPkg
    AdminAPI --> DatabasePkg
    AdminAPI --> IndexingPkg
    AdminAPI --> VectorStorePkg
    AdminAPI --> TopologyPkg
    AdminAPI --> NavigatorSrv
    AdminAPI --> Search
    AdminAPI --> LocalStorageSrv
    AdminAPI --> LogBuffer

    NavigatorSrv --> DatabasePkg

    FastMCP --> Search
    FastMCP --> SymExtract
    FastMCP --> DatabasePkg
    FastMCP --> IndexingPkg
    FastMCP --> TopologyPkg
    FastMCP --> ADRService
    FastMCP --> LocalStorageSrv

    LocalStorageSrv --> LocalStorageDir
    LocalStorageSrv --> IndexingPkg
    LocalStorageSrv --> VectorStorePkg
    LocalStorageSrv --> DatabasePkg

    IndexingPkg --> ChunkingPkg
    IndexingPkg --> Embeddings
    IndexingPkg --> GitMgr
    IndexingPkg --> VectorStorePkg
    IndexingPkg --> DatabasePkg
    IndexingPkg --> LogBuffer

    Poller --> GitMgr
    Poller --> IndexingPkg
    Webhooks --> IndexingPkg

    VectorStorePkg --> VectorEngines
    DatabasePkg --> RelationalDB

    Search --> Embeddings
    Search --> VectorStorePkg
```

---

## 🧩 Modular Architecture Packages

### 1. MCP 2026-07-28 OAuth 2.1 & RBAC Security Engine (`app/services/auth/` & `app/api/routers/auth.py`)
- **RFC 9728 Protected Resource Metadata (`/.well-known/oauth-protected-resource`)**:
  - Exposes resource URI indicator, supported authorization server issuers, token bearer methods (`header`), and available MCP scopes (`mcp:admin`, `mcp:editor`, `mcp:viewer`).
- **3-Tier Role Hierarchy & Permissions**:
  - `admin` (Level 30 / `mcp:admin`): Full administrative control over server settings, API key lifecycle, credentials vault, repository syncs, and MCP tools.
  - `editor` (Level 20 / `mcp:editor`): Mutation operations including repository triggering, ADR authoring/updating, and read-only searches.
  - `viewer` (Level 10 / `mcp:viewer`): Read-only retrieval across code search, documentation search, AST symbols, outlines, and architecture summaries.
- **JWT & OIDC Validation (`jwt_validator.py`)**:
  - Validates RS256/ES256 signed JWTs against OpenID Connect discovery endpoints (`/.well-known/openid-configuration`) and JWKS key sets with in-memory caching and automatic stale key refresh.
  - Verifies token claims: `iss` (issuer), `aud` or `resource` (resource indicator matching RFC 8707 / RFC 9728), `exp` (expiration with clock skew tolerance), and extracts roles from `roles`, `groups`, or `scope` claims.
- **Database-Backed API Keys (`key_service.py`)**:
  - Generates secure random keys prefixed with `cc_` (e.g. `cc_live_...`).
  - Stores SHA-256 hashes (`key_hash`) and 16-character public prefixes (`key_prefix`) in relational storage.
  - Tracks `last_used_at` timestamps, expiration policies, and active revocation flags.
- **Tool Authorization Guards (`enforce_tool_permission`)**:
  - ContextVar-based per-request security context propagation (`AuthContext`).
  - Guards MCP tool executions with clear `ForbiddenError` (403) or `AuthenticationError` (401) responses when permissions are insufficient.
- **Local Development Bypass & Auto-Bootstrap**:
  - Default bypass mode when `AUTH_ENABLED=false` grants full `admin` rights for zero-friction local development.
  - Automatically bootstraps admin keys from `ADMIN_INITIAL_KEY` environment variable during container startup.

---

### 2. Relational Database & Connection Management (`app/services/database/`)
- **Canonical Schema Single Source of Truth (`schema.py`)**:
  - Declares all relational tables using SQLAlchemy 2.0 Core (`MetaData`, `Table`, `Column`, `Index`, `ForeignKey`).
  - Maintains structural parity between SQLite and PostgreSQL 16.
- **Engine Factory & Connection Pool (`engine.py`)**:
  - Dynamic URL normalization for `postgresql+psycopg://` driver connection strings and `sqlite:///` paths.
  - Connection pooling with `pool_pre_ping=True`, configurable `pool_size` (default 10) and `max_overflow` (default 20) for PostgreSQL.
  - WAL mode, busy timeout (15000ms), and foreign keys enabled automatically on SQLite connections.
  - Cold-boot retry loop (`wait_for_db`) with exponential backoff for resilient container orchestration.
  - Idempotent table creation (`metadata.create_all`) and automatic default seeding (system metadata, default prompts, vault paths).
- **Embedding Cache (`embedding_cache.py`)**:
  - Fast chunk-hash deduplication cache storing dense and sparse embedding representations across reindexing runs.
- **Custom Git Host Vault & ADR Storage (`credentials.py`, `adrs.py`, `sync_config.py`)**:
  - Multi-tier credential hierarchy resolution and Architectural Decision Record lifecycle state machine.

---

### 3. Pluggable Multi-Backend Vector Layer (`app/services/vector_store/`)
- **Abstract Vector Interface (`base.py`)**:
  - Standardized `VectorStore` contract with `upsert_documents`, `search`, `delete_by_path`, `delete_by_repo`, `get_stats`, and `health_check`.
- **PostgreSQL 16 + pgvector Backend (`pgvector_store.py`)**:
  - Native `vector(384)` column storage with HNSW cosine distance index (`vector_cosine_ops`).
  - Cosine similarity ranking (`1 - (embedding <=> query_vec)`).
  - Native `JSONB` payload and tag filtering (`tags @> '["tag"]'`).
  - Parameterized chunked batch upserts with `ON CONFLICT (id) DO UPDATE`.
- **Qdrant Backend (`qdrant_store.py`)**:
  - Embedded disk and remote server support with dense + sparse BM25 multi-vectors and Reciprocal Rank Fusion (RRF).
- **Vector Store Manager (`manager.py`)**:
  - Singleton provider supporting dynamic runtime backend switching across `pgvector` and `qdrant`.

---

### 4. FastMCP 2.0 Server & Handlers (`app/mcp/`)
- **FastMCP Core (`app/mcp/mcp_server.py`)**: Manages MCP lifespan and session registration.
- **Dual Transports**:
  - **Server-Sent Events (SSE)**: Streaming events at `/sse` and message exchanges at `/messages/`.
  - **Streamable HTTP**: Bidirectional JSON-RPC at `/mcp`.
- **Extended Agent Tools (`app/mcp/tools.py` & `app/mcp/handlers/`)**:
  - `search_handlers.py`: `search_code`, `search_docs` calibrated hybrid search with `dense_weight`, `mode`, score decomposition, and AST signature enrichment.
  - `symbol_handlers.py`: `find_symbol`, `get_file_outline`, `trace_path` sub-50ms AST lookups, BFS call graph traversal, and cross-repo HTTP route/caller resolution (`external_callers`, `external_handlers`).
  - `repo_handlers.py`: `list_repositories`, `get_recent_changes` (commit history inspection filtered by file or symbol), `sync_repository`, `index_status`.
  - `route_handlers.py`: `find_routes`, `find_api_callers` cross-repo API route and caller discovery.
  - `architecture_handlers.py`: `get_architecture`, `manage_adr` ADR tracking.
  - `storage_handlers.py`: `manage_local_file` (upload, replace, delete, read), `what_is_ingested` (unified multi-source catalog filter).
  - `file_handlers.py`: `read_file` (bounded line-range file reader with vector chunk reconstruction) and `summarize_file` (LLM executive file summarizer).
  - `grep_handlers.py`: `grep_code` (deterministic literal and regex pattern matching across repositories with bounded line lengths and pagination).
  - `diagnostic_handlers.py`: `diagnose_issue` (multi-language Python, C#, TS/JS, and COBOL/CICS stack trace resolution, route/literal matching, and semantic code candidate retrieval).
  - `resource_handlers.py`: Compact catalog and per-repository paginated resource handlers.
- **Dynamic Resource Providers & Paginated Templates**:
  - `knowledge://catalog/summary`: Compact catalog of repositories, document types, symbol totals, and sub-resource templates.
  - `knowledge://repo/{repo}/summary`, `knowledge://repo/{repo}/architecture`, `knowledge://repo/{repo}/files/{page}`, `knowledge://repo/{repo}/routes/{page}`, and `knowledge://repo/{repo}/adrs`.
- **Agent Prompts**:
  - `search_infrastructure_docs`, `find_implementation_symbol`.

---

### 5. Multi-Language Tree-sitter & COBOL AST Chunking (`app/services/chunking/`)
- `tree_sitter_loader.py`: Lazy loader for 11+ Tree-sitter grammars including Python, TypeScript/TSX/JavaScript, C#, COBOL (`.cbl`, `.cob`, `.cpy`), Go, Rust, C/C++, Java, Ruby, and PHP.
- `text_chunker.py`: Hierarchical markdown breadcrumbs (`# > ## > ###`), Tree-sitter relationship extraction (`CALLS`, `IMPORTS`, `INHERITS`, `IMPLEMENTS`, JSX usages), and sliding window text chunking.
- `symbol_extractor.py`: AST symbol declaration extraction (classes, methods, C# records/constructors, TS/React callable arrow functions and object methods) with 1-indexed line numbers and signatures.
- `cobol_extractor.py`: Fixed- and free-format COBOL AST & structural extractor (`PROGRAM-ID`, standalone `.cpy` copybooks, `01` records, sections, paragraphs, `PERFORM`, static/dynamic `CALL`, `EXEC CICS LINK/XCTL`, `COPY`, `EXEC SQL INCLUDE`).
- `api_route_extractor.py`: REST route definitions and client invocations across FastAPI, Flask, ASP.NET Minimal APIs (`MapGroup`) & Controllers, Express, Gin, Axum, and `fetch`/Axios/typed API wrappers.

---

### 6. Incremental Ingestion & Syncing (`app/services/indexing/`)
- `state.py`: Global indexing lock, active session notifications (`send_tool_list_changed`), configuration constants.
- `git_syncer.py`: Ephemeral shallow git cloning, remote commit SHA tracking, AST symbol ingestion, vector upserts.
- `git_delta_scanner.py`: Incremental tree hashing, compiled/minified bundle filtering, and forced re-sync delta calculation.
- `local_syncer.py`: Local filesystem directories and Obsidian markdown vault indexing with mtime caching and bundle exclusion.
- `processor.py`: Unified file parsing, YAML frontmatter extraction, and AST chunk generation.

---

### 7. Topology & Dependency Graph (`app/services/topology/`)
- `graph_builder.py`: Builds multi-repo dependency graphs combining files, classes, functions, COBOL programs/paragraphs, and API routes with depth-bounded BFS filtering.
- `node_details.py`: Formats deep inspection data (code previews, line ranges, neighbor relations, permalinks).
- `graph_filters.py`: Compiled asset bundle exclusion, multi-language AST node classification, and node/edge cardinality caps (`MAX_TOPOLOGY_NODES`, `MAX_TOPOLOGY_EDGES`).
- `helpers.py`: Cross-repo node ID generation, URL link normalization, and graph pruning.

---

### 8. Universal Git Management (`app/services/git_manager.py`)
- **Universal Provider Ingestion**: GitHub, GitLab (Cloud & Self-Hosted), Gitea/Forgejo, Bitbucket, and Generic Git HTTP/HTTPS.
- **Zero Disk Bloat**: Shallow ephemeral clones cleaned immediately after processing.
- **Provider-Exact Permalinks**: Deep code permalinks across all supported Git hosts.
- **Credential Sanitization**: URL sanitization masking tokens in logs and client responses.

---

### 9. Background Poller & Multi-Provider Webhooks
- `app/services/poller.py`: Background daemon checking remote commit SHAs at configured intervals.
- `app/api/webhooks.py`: Authenticated push event ingestion for GitHub, GitLab, Gitea, and Bitbucket.

---

### 10. Managed Local Storage Architecture & Security (`app/services/local_storage.py`)
- **Configurable Storage Directory**: Managed directory tree located at `DATA_DIR/storage` or configured via `LOCAL_STORAGE_PATH`.
- **Path Sanitization & Traversal Defense**:
  - Validates relative paths using `os.path.abspath(os.path.join(root, rel_path))`.
  - Canonical containment verification via `os.path.commonpath([resolved_path, root_dir]) == root_dir`.
  - Rejects `..`, absolute paths, leading slashes, and null bytes (`\x00`) with 400 Bad Request / error strings.
- **Directory Hierarchy & Tree Inspection**:
  - `get_file_tree(subfolder)` generates nested directories, file metadata (sizes, mtimes), and aggregate file counts for UI and catalog consumers.
- **Role-Based Access Enforcement**:
  - Mutation actions (`upload`, `replace`, `delete`) require `Role.EDITOR`.
  - Read actions (`read`, `tree`, `catalog`) require `Role.VIEWER`.

---

### 11. Real-Time Incremental Ingestion Pipeline Dataflow

The incremental ingestion engine allows documents, notes, and code files uploaded to Local Storage to be parsed, chunked, and vector-indexed with sub-second latency:

```mermaid
flowchart TD
    Client["Client / Agent Request<br/>(Upload / Replace / Delete)"]
    AuthCheck{"RBAC Guard<br/>(Role.EDITOR)"}
    PathGuard{"Path Sanitization<br/>(commonpath == root)"}
    
    subgraph StorageOps["Local Storage Operations"]
        DiskWrite["Save File to Disk<br/>(LOCAL_STORAGE_PATH / rel_path)"]
        DiskDelete["Remove File from Disk"]
    end
    
    subgraph IncrementalIndexing["Real-Time Indexing Pipeline (processor.py)"]
        AST["Tree-sitter AST Parsing<br/>(symbols, relationships, routes)"]
        Chunk["Semantic Boundary Chunking<br/>(Markdown headers / code blocks)"]
        Embed["Embedding Generation<br/>(Dense 384d + Sparse BM25)"]
        Cache["Chunk-Hash Deduplication<br/>(embedding_cache)"]
    end
    
    subgraph StoragePersistence["Persistent Store Upserts / Purges"]
        RelUpsert["Relational Upserts<br/>(indexed_files, file_summaries,<br/>ast_symbols, ast_relationships,<br/>api_routes, api_calls)"]
        VecUpsert["Vector Store Upsert<br/>(upsert_points deterministic UUID5)"]
        RelDelete["Relational Purge<br/>(DELETE WHERE filepath = ?)"]
        VecDelete["Vector Store Purge<br/>(delete_by_path)"]
    end
    
    Notify["List Changed Notification<br/>(trigger_list_changed_notification)"]

    Client --> AuthCheck
    AuthCheck -->|Authorized| PathGuard
    
    %% Upload / Replace Flow
    PathGuard -->|Upload / Replace| DiskWrite
    DiskWrite --> AST
    AST --> Chunk
    Chunk --> Cache
    Cache --> Embed
    Embed --> VecUpsert
    AST --> RelUpsert
    VecUpsert --> Notify
    RelUpsert --> Notify
    
    %% Delete Flow
    PathGuard -->|Delete| DiskDelete
    DiskDelete --> RelDelete
    DiskDelete --> VecDelete
    RelDelete --> Notify
    VecDelete --> Notify
```

---

### 12. Unified Ingestion Catalog (`what_is_ingested` & `/admin/api/ingestion/catalog`)
- **Multi-Source Aggregation**: Single consolidated inventory querying across:
  1. **Git Repositories** (`git_repositories` table, branches, commit SHAs, URLs, sync status).
  2. **Monitored Local Paths** (`indexed_paths` table, categories, recursive scan settings).
  3. **Managed Local Storage** (`local_storage` namespace files in `indexed_files` and filesystem tree).
- **Multi-Dimensional Query Filtering**:
  - `source_type`: Filter by `all`, `git`, `monitored_path`, or `local_storage`.
  - `repo_name`: Exact match repository or namespace alias.
  - `path_prefix`: Filter files matching directory / prefix path.
  - `file_extension`: Filter by extension (e.g. `.md`, `.py`, `.ts`).
  - `detail_level`: `summary` for high-level repository stats, file counts, and symbol totals; `detailed` for comprehensive file-by-file inventories with doc types and languages.
- **MCP Tool & REST Parity**: Exposes identical catalog querying functionality via FastMCP tool (`what_is_ingested`) and FastAPI endpoint (`GET /admin/api/ingestion/catalog`) guarded by `Role.VIEWER`.

---

### 13. High-Performance Codebase Navigator & Omni-Search (`app/services/navigator.py`, `app/services/omni_search.py`, `app/services/file_reader.py`)
- **Architectural Motivation**: Provides an ultra-fast, IDE-grade codebase comprehension and exploration system with split hero layout, instant command palette search, syntax-highlighted code viewing, and deep AST symbol intelligence.
- **Hero Split-View Layout Topology**:
  - **Left Sidebar: Dual-Tab Directory Tree & Symbol Outline**:
    - **Files Tab (`NavigatorTree.tsx`)**: Queries `GET /admin/api/navigator/tree?repo=...`. Recursively structures `indexed_files` into hierarchical trees with aggregate symbol counts and API routes. Features instant search filtering, Expand All / Collapse All controls, active file highlighting, and per-repository directory expansion persistence via `sessionStorage`.
    - **Symbols Tab (`NavigatorOutline.tsx`)**: Queries `GET /admin/api/navigator/file-outline?filepath=...&repo=...`. Displays AST symbol declarations from `ast_symbols` and REST routes from `api_routes` with category filtering (`All`, `Functions`, `Classes`, `Routes`), signature previews, and search.
  - **Center Hero Viewport: Code Viewer, Doc Reader & Intelligence**:
    - **Syntax-Aware Source Code Viewer (`NavigatorCodeViewer.tsx`)**: Queries `GET /admin/api/navigator/file-content?filepath=...&repo=...` through `file_reader.py`. Features Prism-powered syntax highlighting across 8+ languages (C#, Python, JavaScript/TypeScript, C++, Go, Rust, SQL, COBOL, JSON, YAML, etc.), line numbering, target line range highlights (`targetStartLine`-`targetEndLine`), permalink copying, and collapsible caller impact drawer.
    - **Documentation & Markdown Reader (`NavigatorDocReader.tsx`)**: Renders markdown files with GitHub Flavored Markdown (GFM), automatic table normalization (bridging blank lines and auto-inserting missing separator rows), and interactive Mermaid diagram rendering (`flowchart`, `sequenceDiagram`, `classDiagram`, `erDiagram`, etc.).
    - **Code Intelligence & Impact Inspector (`NavigatorInspector.tsx`)**: Queries `GET /admin/api/navigator/symbol-impact?symbol_id=...`. Immediately accessible and clickable upon file selection without requiring manual outline navigation. Aggregates caller/callee counts, API route mappings, method signatures, docstrings, and cross-file jump navigation.
  - **Omni-Search Command Palette (`NavigatorOmniSearch.tsx` / `Ctrl+K`)**:
    - Queries `GET /admin/api/navigator/omni-search?query=...&repo=...`.
    - Real-time fuzzy ranked matching across repository aliases, file paths, and AST symbols with hotkey triggers, badge indicators, and instant keyboard selection.
- **Multi-Density Layout Engine & Persistent UX**:
  - `Balanced`: Default balanced layout optimized for standard desktop viewports.
  - `Compact`: High-density IDE layout reducing font sizes and padding for large file trees and complex outlines.
  - `Spacious`: Card-based layout with expanded line heights and spacious typography.
  - Layout density and last selected repository are persisted in `localStorage`.
- **Zero Horizontal Overflow & Responsive Adaptability**:
  - Flexbox and grid CSS architecture with `min-width: 0`, `overflow-wrap: anywhere`, and nested vertical scroll containers ensuring zero horizontal viewport overflow across desktop (1080p), tablet, and mobile displays.

---

### 14. Enterprise Private-CA Gateways & Restricted-Network Deployment (`app/services/llm_client.py`, `docker-entrypoint.sh`, `Dockerfile`, `Dockerfile.overlay`)
- **Unified Gateway Client & Header Hardening (`app/services/llm_client.py`)**:
  - Centralizes OpenAI-compatible client construction (`create_async_openai_client`, `resolve_llm_config`, `build_models_url`, `get_llm_extra_headers`) across embeddings (`embeddings.py`, `litellm_service.py`), large-file executive summarization (`summarizer.py`), PDF vision OCR (`pdf_extractor.py`), and model discovery.
  - Preserves versioned gateway base URLs (e.g., `https://gateway.internal/api/v3` → `/api/v3/models`) while appending `/v1/models` when no path segment is present.
  - Parses `LLM_EXTRA_HEADERS` JSON maps and rejects CR/LF characters (`\r`, `\n`) in header keys or values to prevent HTTP header injection, while preserving database-resolved `Authorization` precedence.
  - Dynamically refreshes cached `AsyncOpenAI` instances in `SummarizerService` whenever database settings or `LLM_EXTRA_HEADERS` change at runtime.
- **Dual-Phase Private CA Trust Bootstrap (`Dockerfile`, `Dockerfile.overlay`, `docker-entrypoint.sh`)**:
  - **Build-Time Trust**: Appends any PEM certificates in `certs/*.crt` into `/etc/ssl/certs/ca-certificates.crt` (`SSL_CERT_FILE`, `REQUESTS_CA_BUNDLE`, `GIT_SSL_CAINFO`, `NODE_EXTRA_CA_CERTS`) before executing `apt-get`, `npm ci`, or `pip install`.
  - **Runtime Trust**: On container startup, `docker-entrypoint.sh` purges stale runtime certificates in `$RUNTIME_CA_CERTS_DIR` (`/usr/local/share/ca-certificates/contextcortex`), copies mounted certificates from `$EXTRA_CA_CERTS_DIR` (`/certs/*.crt`), and executes `update-ca-certificates` fail-closed before `exec "$@"` launches the FastAPI application.
- **Restricted-Network Build & Image Overlay Workflows (`docker-compose.enterprise.yml`)**:
  - Supports full source builds against internal Debian/apt (`APT_MIRROR`), npm (`NPM_REGISTRY`), and PyPI (`PIP_INDEX_URL`, `PIP_EXTRA_INDEX_URL`, `PIP_TRUSTED_HOST`) mirrors with quarantine-compliant dependency floors (`>=`), as well as fast image-overlay builds (`Dockerfile.overlay`) on pre-built `ghcr.io/spelech/contextcortex` images.

---

## 🗄️ Relational Data Models (ERD)

```mermaid
erDiagram
    GIT_REPOSITORIES {
        int id PK
        string name UK
        string url
        string branch
        string provider
        string auth_user
        string auth_token
        string commit_sha
        string status
        string last_error
        datetime last_synced
        int enabled
        int auto_sync
        int keep_shallow "0 = Ephemeral (delete on sync), 1 = Retain shallow clone on disk"
        string webhook_secret
        datetime added_at
    }

    GIT_HOST_CREDENTIALS {
        int id PK
        string host UK
        string provider
        string auth_user
        string auth_token
        datetime added_at
    }

    INDEXED_PATHS {
        int id PK
        string path UK
        string type
        int recursive
        int enabled
        string category
        string repo
        datetime added_at
    }

    INDEXED_FILES {
        string filepath PK
        string repo
        string doc_type
        string language
        string commit_sha
        real mtime
        string hash
    }

    AST_SYMBOLS {
        int id PK
        string repo
        string filepath
        string kind
        string name
        string full_symbol
        string signature
        int start_line
        int end_line
        string language
    }

    AST_RELATIONSHIPS {
        int id PK
        string repo
        int source_symbol_id FK
        string source_filepath
        string source_symbol
        string target_symbol
        string relationship_type
        int line_number
    }

    API_ROUTES {
        int id PK
        string repo
        string filepath
        string framework
        string http_method
        string path_pattern
        string handler_symbol
        int start_line
        int end_line
        datetime created_at
    }

    API_CLIENT_CALLS {
        int id PK
        string repo
        string filepath
        string http_method
        string url_pattern
        string caller_symbol
        int line_number
        datetime created_at
    }

    ARCHITECTURE_DECISION_RECORDS {
        string id PK
        string repo
        string title
        string status
        string context
        string decision
        string consequences
        string superseded_by
        datetime created_at
        datetime updated_at
    }

    FILE_SUMMARIES {
        string filepath PK
        string repo
        string title
        string folder
        string category
        string tags
        string headings
        string keywords
        real mtime
    }

    EMBEDDING_CACHE {
        string chunk_hash PK
        string model_name PK
        string dense_vector
        string sparse_indices
        string sparse_values
        datetime created_at
    }

    CUSTOM_PROMPTS {
        int id PK
        string name UK
        string description
        string arguments_json
        string template
        datetime added_at
    }

    API_KEYS {
        int id PK
        string name
        string key_prefix
        string key_hash UK
        string role
        string group_name
        datetime expires_at
        datetime created_at
        datetime last_used_at
        boolean is_active
    }

    SYSTEM_METADATA {
        string key PK
        string value
    }

    GIT_REPOSITORIES ||--o{ INDEXED_FILES : "contains"
    GIT_REPOSITORIES ||--o{ AST_SYMBOLS : "declares"
    GIT_REPOSITORIES ||--o{ AST_RELATIONSHIPS : "traces"
    GIT_REPOSITORIES ||--o{ API_ROUTES : "exposes"
    GIT_REPOSITORIES ||--o{ API_CLIENT_CALLS : "invokes"
    GIT_REPOSITORIES ||--o{ ARCHITECTURE_DECISION_RECORDS : "documents"
    GIT_REPOSITORIES ||--o{ FILE_SUMMARIES : "summarizes"
    INDEXED_PATHS ||--o{ INDEXED_FILES : "contains"
    INDEXED_FILES ||--o{ AST_SYMBOLS : "defines"
    INDEXED_FILES ||--o| FILE_SUMMARIES : "has metadata"
    AST_SYMBOLS ||--o{ AST_RELATIONSHIPS : "source"
```

---

## 📚 Documentation Reference

Interactive system design diagrams, sequence flows, and component layouts are available on the [VitePress Documentation Site](https://spelech.github.io/contextcortex/architecture/).
