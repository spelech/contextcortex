import os
import uuid
import json
import re
import hashlib
import logging
from collections import Counter
from typing import Tuple, List, Dict, Any, Optional
import frontmatter
from app.services.memory_utils import trim_memory
from app.services.database import *
from app.services.chunking import *
from app.services.embeddings import *
from app.services.git_manager import *
from app.services.vector_store import (
    VectorStore, VectorDocument, VectorSearchResult,
    VectorStoreManager, get_vector_store
)
from app.services.indexing.state import (
    VAULT_PATH, CHUNK_SIZE, CODE_CHUNK_SIZE, CHUNK_OVERLAP, QDRANT_URL, COLLECTION_NAME,
    trigger_list_changed_notification, ensure_collection
)

logger = logging.getLogger('contextcortex.indexer')
import sys

def _get_indexer_attr(name, default):
    mod = sys.modules.get("app.services.indexer")
    return getattr(mod, name, default) if mod else default


MAX_FILE_SIZE_BYTES = 500 * 1024  # 500 KB limit for binary/minified files
from app.services.pdf_extractor import MAX_PDF_SIZE_BYTES


def frontmatter_line_offset(text: str, body: str) -> int:
    """
    Number of file lines before `body`, the text that frontmatter.loads keeps. It removes the frontmatter and the
    blank lines around the body, so chunk line numbers that count from the body must move down by this number.
    """
    body_lines = [line.rstrip() for line in body.splitlines()[:5]]
    if not body_lines:
        return 0
    file_lines = [line.rstrip() for line in text.splitlines()]
    for offset in range(len(file_lines) - len(body_lines) + 1):
        if file_lines[offset:offset + len(body_lines)] == body_lines:
            return offset
    return 0


def compute_text_hash(text: str) -> str:
    """Computes SHA256 hash of utf-8 text."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def get_chunk_uuid(repo: str, rel_path: str, index: int) -> str:
    namespace = uuid.uuid5(uuid.NAMESPACE_DNS, "contextcortex.lan")
    return str(uuid.uuid5(namespace, f"{repo}:{rel_path}#{index}"))

STOPWORDS = {
    "a", "about", "above", "after", "again", "against", "all", "am", "an", "and", "any", "are", "aren't",
    "as", "at", "be", "because", "been", "before", "being", "below", "between", "both", "but", "by",
    "can", "can't", "cannot", "could", "couldn't", "did", "didn't", "do", "does", "doesn't", "doing",
    "don't", "down", "during", "each", "few", "for", "from", "further", "had", "hadn't", "has", "hasn't",
    "have", "haven't", "having", "he", "he'd", "he'll", "he's", "her", "here", "here's", "hers", "herself",
    "him", "himself", "his", "how", "how's", "i", "i'd", "i'll", "i'm", "i've", "if", "in", "into", "is",
    "isn't", "it", "it's", "its", "itself", "let's", "me", "more", "most", "mustn't", "my", "myself",
    "no", "nor", "not", "of", "off", "on", "once", "only", "or", "other", "ought", "our", "ours",
    "ourselves", "out", "over", "own", "same", "shan't", "she", "she'd", "she'll", "she's", "should",
    "shouldn't", "so", "some", "such", "than", "that", "that's", "the", "their", "theirs", "them",
    "themselves", "then", "there", "there's", "these", "they", "they'd", "they'll", "they're",
    "they've", "this", "those", "through", "to", "too", "under", "until", "up", "very", "was", "wasn't",
    "we", "we'd", "we'll", "we're", "we've", "were", "weren't", "what", "what's", "when", "when's",
    "where", "where's", "which", "while", "who", "who's", "whom", "why", "why's", "with", "won't",
    "would", "wouldn't", "you", "you'd", "you'll", "you're", "you've", "your", "yours", "yourself",
    "yourselves", "true", "false", "none", "null", "file", "path", "type", "http", "https", "com",
    "net", "org", "yaml", "json", "txt", "md", "root", "self", "def", "class", "return", "import", "from"
}

def extract_keywords_from_text(content: str, title: str, headings: List[str], tags: List[str]) -> List[str]:
    combined = f"{title} {' '.join(headings)} {' '.join(tags)} {content}".lower()
    words = re.findall(r'[a-zA-Z0-9_\-]+', combined)
    filtered = [w for w in words if len(w) >= 3 and w not in STOPWORDS and not w.isdigit()]
    counts = Counter(filtered)
    return [w for w, c in counts.most_common(25)]

# Dynamic MCP Catalog Description
def get_dynamic_catalog_description() -> str:
    base_desc = "Hybrid semantic & code symbol search across registered repositories and documentation."
    try:
        with get_db_connection() as conn:
            repos = [r["name"] for r in conn.execute("SELECT name FROM git_repositories WHERE status = 'synced'").fetchall()]
            local_paths = [r["path"] for r in conn.execute("SELECT path FROM indexed_paths WHERE enabled = 1").fetchall()]
            symbols_count = conn.execute("SELECT count(*) FROM ast_symbols").fetchone()[0]
            files_count = conn.execute("SELECT count(*) FROM indexed_files").fetchone()[0]

        parts = [base_desc]
        if repos or local_paths:
            all_sources = repos + [os.path.basename(p) for p in local_paths]
            parts.append(f"Active Sources ({len(all_sources)}): {', '.join(all_sources[:10])}.")
        if symbols_count > 0:
            parts.append(f"Indexed Code Symbols: {symbols_count} across {files_count} files.")
        return " ".join(parts)
    except Exception as e:
        logger.error(f"Error building dynamic description: {e}")
        return base_desc

# ----------------------------------------------------
# FILE & REPOSITORY PROCESSORS
# ----------------------------------------------------

def _extract_sparse_tuple(sparse_obj: Any) -> Tuple[Optional[List[int]], Optional[List[float]]]:
    if sparse_obj is None:
        return None, None
    if hasattr(sparse_obj, "indices") and hasattr(sparse_obj, "values"):
        return list(sparse_obj.indices), list(sparse_obj.values)
    if isinstance(sparse_obj, dict):
        return list(sparse_obj.get("indices", [])), list(sparse_obj.get("values", []))
    return None, None


def _resolve_cached_or_compute_embeddings(
    chunks: List[Dict[str, Any]],
    texts_to_embed: List[str],
) -> List[Dict[str, Any]]:
    """Resolves embeddings for chunks using SQLite cache, computing only cache misses."""
    if not chunks:
        return []

    active_model = _get_indexer_attr("DENSE_MODEL_NAME", DENSE_MODEL_NAME)
    chunk_hashes = [compute_text_hash(c.get("content", "").strip()) for c in chunks]
    cached_map = get_cached_embeddings_batch(chunk_hashes, model_name=active_model)

    missing_hash_to_text = {}
    for idx, h in enumerate(chunk_hashes):
        if h not in cached_map and h not in missing_hash_to_text:
            missing_hash_to_text[h] = texts_to_embed[idx]

    if missing_hash_to_text:
        unseen_hashes = list(missing_hash_to_text.keys())
        unseen_texts = list(missing_hash_to_text.values())
        embed_fn = _get_indexer_attr("get_hybrid_embeddings_batch", get_hybrid_embeddings_batch)
        new_vectors = embed_fn(unseen_texts)

        items_to_cache = []
        for i, h in enumerate(unseen_hashes):
            nv = new_vectors[i] if i < len(new_vectors) and isinstance(new_vectors[i], dict) else {}
            dense_v = nv.get("dense")
            if dense_v is None:
                continue
            s_indices, s_values = _extract_sparse_tuple(nv.get("sparse"))
            cached_map[h] = {"dense": dense_v, "sparse_indices": s_indices, "sparse_values": s_values}
            items_to_cache.append({
                "chunk_hash": h,
                "dense_vector": dense_v,
                "sparse_indices": s_indices,
                "sparse_values": s_values,
                "model_name": active_model,
            })

        if items_to_cache:
            set_cached_embeddings_batch(items_to_cache)
            trim_memory()

    return [cached_map.get(h, {}) for h in chunk_hashes]


_DEFAULT_RESOLVE_CACHED_OR_COMPUTE = _resolve_cached_or_compute_embeddings


def embed_points_across_files(points: List[VectorDocument]) -> None:
    """Computes and populates dense/sparse embeddings across a multi-file batch of VectorDocuments."""
    if not points:
        return

    pending: List[Tuple[VectorDocument, str, str]] = []
    for pt in points:
        embed_text = pt.metadata.pop("_embed_text", None) if isinstance(pt.metadata, dict) else None
        if pt.dense_vector is not None:
            continue
        raw_content = (pt.text or "").strip()
        formatted = embed_text or raw_content
        if not formatted:
            continue
        pending.append((pt, compute_text_hash(raw_content), formatted))

    if not pending:
        return

    chunks = [{"content": pt.text} for pt, _, _ in pending]
    texts_to_embed = [fmt for _, _, fmt in pending]
    resolved = _resolve_cached_or_compute_embeddings(chunks, texts_to_embed)

    for idx, (pt, _, _) in enumerate(pending):
        bv = resolved[idx] if idx < len(resolved) and isinstance(resolved[idx], dict) else {}
        pt.dense_vector = bv.get("dense")
        pt.sparse_indices = bv.get("sparse_indices")
        pt.sparse_values = bv.get("sparse_values")


def process_file_content(
    filepath: str,
    rel_path: str,
    content: str,
    repo: str,
    doc_type: str,
    git_url: Optional[str] = None,
    commit_sha: Optional[str] = None,
    category_override: Optional[str] = None,
    provider: Optional[str] = None,
    embed: bool = True,
    language: Optional[str] = None,
    language_overrides: Optional[Dict[str, str]] = None,
) -> Tuple[List[VectorDocument], List[Dict[str, Any]], Tuple, List[Dict[str, Any]], List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Processes a single file into vector documents, AST symbols, summary metadata, AST relationships, API routes, and client calls."""
    if _resolve_cached_or_compute_embeddings is not _DEFAULT_RESOLVE_CACHED_OR_COMPUTE:
        embed = True
    points: List[VectorDocument] = []
    ast_symbols = []
    ast_relationships = []
    api_routes = []
    api_calls = []
    headings = []
    tags = []
    rel_path = (rel_path or "").replace("\\", "/")
    if "://" in filepath:
        filepath = filepath.replace("\\", "/")
    language = (language or "").strip().lower() or detect_language(
        rel_path or filepath, content=content, language_overrides=language_overrides
    )
    title = os.path.basename(filepath.replace("\\", "/"))
    folder = os.path.dirname(rel_path).replace("\\", "/") or "root"
    category = category_override or folder

    file_settings = {}
    try:
        from app.services.database.connection import get_file_settings
        file_settings = get_file_settings()
    except Exception:
        pass

    summary_enabled = file_settings.get("summary_enabled", True)
    summary_threshold = file_settings.get("summary_threshold_kb", 500) * 1024
    summary_max_size = file_settings.get("summary_max_file_size_mb", 10) * 1024 * 1024

    is_pdf_file = doc_type == "pdf" or filepath.lower().endswith(".pdf")
    content_bytes_len = len(content.encode("utf-8")) if content else 0

    if is_pdf_file and content_bytes_len > MAX_PDF_SIZE_BYTES:
        logger.warning(f"Skipping PDF file {filepath} exceeding {MAX_PDF_SIZE_BYTES // (1024*1024)}MB limit")
        mtime = 0.0
        summary_tuple = (filepath, repo, title, folder, category, json.dumps([]), json.dumps([]), json.dumps([]), None, mtime)
        return points, ast_symbols, summary_tuple, ast_relationships, api_routes, api_calls

    if not is_pdf_file and content_bytes_len > summary_max_size:
        logger.warning(f"Skipping file {filepath} exceeding {summary_max_size // (1024*1024)}MB max limit ({content_bytes_len} bytes)")
        mtime = 0.0
        summary_tuple = (filepath, repo, title, folder, category, json.dumps([]), json.dumps([]), json.dumps([]), None, mtime)
        return points, ast_symbols, summary_tuple, ast_relationships, api_routes, api_calls

    # Fixed-80-column mainframe COBOL/JCL members can exceed 500 KB due to space padding; allow full AST extraction up to 5 MB.
    effective_summary_threshold = max(summary_threshold, 5 * 1024 * 1024) if language in ("cobol", "jcl") else summary_threshold
    if not is_pdf_file and content_bytes_len > effective_summary_threshold:
        mtime = 0.0
        summary_text = None
        if summary_enabled:
            try:
                from app.services.summarizer import get_summarizer_service
                summarizer = get_summarizer_service()
                gen_summary, summary_doc = summarizer.generate_file_summary(
                    filepath=filepath,
                    content=content,
                    repo=repo,
                    category=category
                )
                summary_text = gen_summary or None
                if summary_doc:
                    points.append(summary_doc)
            except Exception as se:
                logger.warning(f"Auto-summarization failed for {filepath}: {se}")

        summary_tuple = (
            filepath, repo, title, folder, category,
            json.dumps([]), json.dumps([]), json.dumps([]), summary_text, mtime
        )
        return points, ast_symbols, summary_tuple, ast_relationships, api_routes, api_calls

    if doc_type in ("doc", "pdf"):
        body_line_offset = 0
        if filepath.endswith((".md", ".txt")):
            norm_rel = rel_path.replace("\\", "/").lower()
            if any(adr_dir in norm_rel for adr_dir in ["docs/adr/", "docs/decisions/", ".adr/", "doc/architecture/decisions/", "/adr/"]):
                try:
                    from app.services.adr import sync_adr_file
                    sync_adr_file(filepath=filepath, repo=repo, content=content)
                except Exception as adr_e:
                    logger.error(f"Failed to auto-ingest ADR {filepath}: {adr_e}")

            try:
                post = frontmatter.loads(content)
                body_line_offset = frontmatter_line_offset(content, post.content)
                content = post.content
                meta = post.metadata or {}
                if "category" in meta:
                    category = meta["category"]
                if "tags" in meta:
                    raw_tags = meta["tags"]
                    tags = [t.strip() for t in raw_tags.split(",")] if isinstance(raw_tags, str) else raw_tags
            except Exception:
                pass

        doc_relationships = extract_markdown_doc_links(content, filepath=filepath, repo=repo)
        ast_relationships = [r.model_dump() for r in doc_relationships]

        chunks_models = chunk_markdown(content, max_chars=CHUNK_SIZE, overlap=CHUNK_OVERLAP)
        chunks = [c.model_dump() for c in chunks_models]
        if body_line_offset:
            for item in chunks + ast_relationships:
                for line_key in ("start_line", "end_line", "line_number"):
                    if isinstance(item.get(line_key), int):
                        item[line_key] += body_line_offset
        valid_chunks = [c for c in chunks if c.get("content", "").strip()]
        headings = [c["heading"] for c in valid_chunks if c.get("heading") and c["heading"] != "Root"]
        keywords = extract_keywords_from_text(content, title, headings, tags)

        texts_to_embed = [
            f"Repo: {repo}\nDocument: {rel_path}\nCategory: {category}\n"
            f"Heading: {chunk.get('heading', 'Root')}\nContent:\n{chunk['content'].strip()}"
            for chunk in valid_chunks
        ]

        if texts_to_embed:
            batch_vecs = _resolve_cached_or_compute_embeddings(valid_chunks, texts_to_embed) if embed else []
            total_pages_list = [int(m) for m in re.findall(r"^# Page (\d+)", content, re.MULTILINE)]
            max_page = max(total_pages_list) if total_pages_list else 1

            for idx, chunk in enumerate(valid_chunks):
                point_id = get_chunk_uuid(repo, rel_path, idx)
                github_url = format_git_permalink(git_url, commit_sha, rel_path, chunk.get("start_line"), chunk.get("end_line"), provider=provider)

                bv = batch_vecs[idx] if idx < len(batch_vecs) and isinstance(batch_vecs[idx], dict) else {}
                chunk_meta: Dict[str, Any] = {}
                if is_pdf_file:
                    page_match = re.search(r"Page\s+(\d+)", chunk.get("heading", ""))
                    page_num = int(page_match.group(1)) if page_match else 1
                    chunk_meta = {
                        "page_number": page_num,
                        "total_pages": max_page,
                        "headings": headings,
                        "doc_type": "pdf"
                    }
                if not embed:
                    chunk_meta["_embed_text"] = texts_to_embed[idx]

                points.append(VectorDocument(
                    id=point_id,
                    text=chunk["content"].strip("\r\n"),
                    dense_vector=bv.get("dense"),
                    sparse_indices=bv.get("sparse_indices"),
                    sparse_values=bv.get("sparse_values"),
                    repo=repo,
                    doc_type="pdf" if is_pdf_file else "doc",
                    path=filepath,
                    rel_path=rel_path,
                    title=title,
                    folder=folder,
                    category=category,
                    tags=tags,
                    heading=chunk.get("heading", "Root"),
                    start_line=chunk.get("start_line", 1),
                    end_line=chunk.get("end_line", 1),
                    github_url=github_url,
                    permalink_url=github_url,
                    metadata=chunk_meta,
                ))

    else:
        ast_result = extract_symbols_and_chunks(
            content, filepath, repo=repo, max_chunk_chars=CODE_CHUNK_SIZE,
            language=language, language_overrides=language_overrides,
        )
        chunks = [c.model_dump() for c in ast_result.chunks]
        ast_symbols = [s.model_dump() for s in ast_result.symbols]
        ast_relationships = [r.model_dump() for r in ast_result.relationships]
        api_routes = [r.model_dump() for r in ast_result.api_routes]
        api_calls = [c.model_dump() for c in ast_result.api_client_calls]
        valid_chunks = [c for c in chunks if c.get("content", "").strip()]
        headings = [s["name"] for s in ast_symbols]
        keywords = extract_keywords_from_text(content, title, headings, [language])

        texts_to_embed = [
            f"Repo: {repo}\nFile: {rel_path}\nLanguage: {language}\n"
            f"Symbol: {chunk.get('symbol') or title}\n"
            f"Code:\n{chunk['content'].strip()}"
            for chunk in valid_chunks
        ]

        if texts_to_embed:
            batch_vecs = _resolve_cached_or_compute_embeddings(valid_chunks, texts_to_embed) if embed else []
            for idx, chunk in enumerate(valid_chunks):
                point_id = get_chunk_uuid(repo, rel_path, idx)
                github_url = format_git_permalink(git_url, commit_sha, rel_path, chunk.get("start_line"), chunk.get("end_line"), provider=provider)
                symbol_label = chunk.get("symbol") or title

                bv = batch_vecs[idx] if idx < len(batch_vecs) and isinstance(batch_vecs[idx], dict) else {}
                chunk_meta = {"kind": chunk.get("kind", "code")}
                if not embed:
                    chunk_meta["_embed_text"] = texts_to_embed[idx]

                points.append(VectorDocument(
                    id=point_id,
                    text=chunk["content"].strip("\r\n"),
                    dense_vector=bv.get("dense"),
                    sparse_indices=bv.get("sparse_indices"),
                    sparse_values=bv.get("sparse_values"),
                    repo=repo,
                    doc_type="code",
                    language=language,
                    path=filepath,
                    rel_path=rel_path,
                    title=title,
                    folder=folder,
                    category=language,
                    symbol=symbol_label,
                    start_line=chunk.get("start_line", 1),
                    end_line=chunk.get("end_line", 1),
                    github_url=github_url,
                    permalink_url=github_url,
                    metadata=chunk_meta,
                ))

    filepath_norm = os.path.normpath(os.path.abspath(filepath))
    mtime = os.path.getmtime(filepath_norm) if os.path.exists(filepath_norm) else 0.0
    summary_tuple = (
        filepath, repo, title, folder, category,
        json.dumps(tags), json.dumps(list(set(headings[:20]))), json.dumps(keywords), None, mtime
    )

    return points, ast_symbols, summary_tuple, ast_relationships, api_routes, api_calls
