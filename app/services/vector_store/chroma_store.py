import json
import logging
import os
import tempfile
import uuid
from typing import Any, Dict, List, Optional, Tuple, Union
from urllib.parse import urlparse
import chromadb

from app.services.embeddings import get_dense_dim, get_dense_embedding
from app.services.vector_store.base import VectorDocument, VectorSearchResult, VectorStore
from app.services.vector_store.chroma_queries import (
    build_chroma_where_filter,
    execute_chroma_file_chunks,
    execute_chroma_grep_chunks,
    execute_chroma_search,
)

logger = logging.getLogger("contextcortex.vector_store.chroma")


def _sanitize_metadata(metadata: Dict[str, Any]) -> Dict[str, Any]:
    """Sanitizes metadata dictionary to conform to ChromaDB constraints."""
    clean: Dict[str, Any] = {}
    for raw_key, value in metadata.items():
        if value is None:
            continue
        key = str(raw_key)
        if key.startswith("$"):
            key = f"meta_{key.lstrip('$') or 'field'}"
        if isinstance(value, str):
            val_clean = value.replace("\x00", "")
            if key in ("path", "rel_path", "filepath", "folder", "permalink_url", "github_url"):
                val_clean = val_clean.replace("\\", "/")
            clean[key] = val_clean
        elif isinstance(value, (int, float, bool)):
            clean[key] = value
        elif isinstance(value, list):
            if len(value) == 0:
                continue
            if all(isinstance(x, (str, int, float, bool)) for x in value):
                clean[key] = [x.replace("\x00", "") if isinstance(x, str) else x for x in value]
            else:
                clean[key] = [str(x).replace("\x00", "") for x in value]
        elif isinstance(value, dict):
            clean[key] = json.dumps(value)
        else:
            clean[key] = str(value).replace("\x00", "")
    return clean


def get_default_chroma_storage_path() -> str:
    env_path = os.getenv("CHROMA_STORAGE_PATH")
    if env_path:
        return env_path
    if os.path.exists("/app") and os.access("/app", os.W_OK):
        return "/app/data/chroma_storage"
    return os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data", "chroma_storage")


def validate_chroma_storage_path(target_storage: str) -> str:
    clean = os.path.normpath(os.path.abspath(target_storage))
    data_dir = os.path.abspath(os.getenv("DATA_DIR", "/app/data"))
    repo_data_dir = os.path.abspath(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data"))
    allowed_roots = [data_dir, repo_data_dir, os.path.abspath(tempfile.gettempdir()), "/tmp"]
    for root in allowed_roots:
        if clean.startswith(root):
            return clean
    raise ValueError(f"Invalid Chroma storage path outside authorized directories: {target_storage}")


class ChromaVectorStore(VectorStore):
    """ChromaDB vector store backend supporting persistent disk, in-memory, and remote HTTP modes with auto-fallback."""

    def __init__(
        self,
        host: Optional[str] = None,
        port: Optional[int] = None,
        ssl: Optional[bool] = None,
        headers: Optional[Dict[str, str]] = None,
        storage_path: Optional[str] = None,
        collection_name: Optional[str] = None,
        prefer_remote: Optional[bool] = None,
        url: Optional[str] = None,
        client: Optional[Any] = None,
        auto_init: bool = True,
        allow_fallback: Optional[bool] = None,
    ):
        self.collection_name = collection_name or os.getenv("COLLECTION_NAME", "knowledge_rag_v1")
        self.collection = None

        if url:
            parsed = urlparse(url if "://" in url else f"http://{url}")
            host = parsed.hostname or host
            if parsed.port:
                port = parsed.port
            if parsed.scheme == "https":
                ssl = True
            if prefer_remote is None:
                prefer_remote = True

        target_host = host or os.getenv("CHROMA_HOST", "localhost")
        target_port = int(port or os.getenv("CHROMA_PORT", "8000"))
        target_ssl = ssl if ssl is not None else os.getenv("CHROMA_SSL", "false").lower() in ("true", "1", "yes")
        target_storage = storage_path or get_default_chroma_storage_path()

        if prefer_remote is None:
            prefer_remote = os.getenv("CHROMA_PREFER_REMOTE", "false").lower() in ("true", "1", "yes")
            if host is not None:
                prefer_remote = True
        if allow_fallback is None:
            allow_fallback = os.getenv("CHROMA_ALLOW_FALLBACK", "false").lower() in ("true", "1", "yes")

        self.fallback_active = False
        self.fallback_reason = None

        if client is not None:
            self.client = client
            self.configured_mode = "custom"
            self.effective_mode = "custom"
            self.mode = "custom"
            self.location = "injected_client"
        elif prefer_remote:
            self.configured_mode = "remote"
            try:
                remote_client = chromadb.HttpClient(
                    host=target_host, port=target_port, ssl=target_ssl, headers=headers,
                )
                remote_client.heartbeat()
                self.client = remote_client
                self.mode = "remote"
                self.effective_mode = "remote"
                self.location = f"{'https' if target_ssl else 'http'}://{target_host}:{target_port}"
                logger.info(f"Connected to remote Chroma server at {self.location}")
            except Exception as e:
                if not allow_fallback:
                    logger.error(f"Failed to connect to remote Chroma at {target_host}:{target_port}: {e}")
                    raise ConnectionError(f"Failed to connect to remote Chroma at {target_host}:{target_port}: {e}") from e

                self.fallback_active = True
                self.fallback_reason = str(e)
                logger.warning(
                    f"Failed to connect to remote Chroma at {target_host}:{target_port}: {e}. "
                    f"Falling back to persistent disk storage at {target_storage} (opt-in fallback active)"
                )
                if target_storage == ":memory:":
                    self.client = chromadb.EphemeralClient()
                    self.mode = "memory"
                    self.effective_mode = "memory"
                    self.location = target_storage
                else:
                    clean_storage = validate_chroma_storage_path(target_storage)
                    os.makedirs(clean_storage, exist_ok=True)
                    self.client = chromadb.PersistentClient(path=clean_storage)
                    self.mode = "persistent"
                    self.effective_mode = "persistent"
                    self.location = clean_storage
        else:
            if target_storage == ":memory:":
                self.client = chromadb.EphemeralClient()
                self.configured_mode = "memory"
                self.effective_mode = "memory"
                self.mode = "memory"
                self.location = target_storage
            else:
                clean_storage = validate_chroma_storage_path(target_storage)
                os.makedirs(clean_storage, exist_ok=True)
                self.client = chromadb.PersistentClient(path=clean_storage)
                self.configured_mode = "persistent"
                self.effective_mode = "persistent"
                self.mode = "persistent"
                self.location = clean_storage
            logger.info(f"Initialized local Chroma client at {self.location}")

        if auto_init:
            self.ensure_collection()

    def ensure_collection(self) -> bool:
        """Initializes or retrieves the collection with cosine distance metric."""
        try:
            dim = get_dense_dim()
            try:
                col = self.client.get_collection(name=self.collection_name)
                if col.count() > 0:
                    peek_res = col.get(limit=1, include=["embeddings"])
                    if peek_res and peek_res.get("embeddings") is not None and len(peek_res["embeddings"]) > 0:
                        existing_dim = len(peek_res["embeddings"][0])
                        if existing_dim != dim:
                            logger.warning(
                                f"Chroma collection '{self.collection_name}' dimension mismatch: expected {dim}d, found {existing_dim}d. Recreating..."
                            )
                            self.client.delete_collection(name=self.collection_name)
                            try:
                                from app.services.database import clear_indexing_metadata
                                clear_indexing_metadata()
                            except Exception as cm_err:
                                logger.warning(f"Failed to clear indexing metadata during Chroma collection recreation: {cm_err}")
            except Exception:
                pass

            self.collection = self.client.get_or_create_collection(
                name=self.collection_name,
                metadata={"hnsw:space": "cosine"},
            )
            logger.info(f"Chroma collection '{self.collection_name}' ready.")
            return True
        except Exception as e:
            logger.error(f"Error initializing Chroma collection '{self.collection_name}': {e}")
            return False

    def upsert_documents(
        self,
        documents: List[Union[VectorDocument, Dict[str, Any]]],
        batch_size: int = 100,
    ) -> bool:
        """Upserts a batch of document chunks with vectors and payload."""
        if not documents:
            return True
        try:
            if self.collection is None and not self.ensure_collection():
                return False

            ids: List[str] = []
            embeddings: List[Optional[List[float]]] = []
            placeholder_indices: List[int] = []
            documents_text: List[str] = []
            metadatas: List[Dict[str, Any]] = []

            for doc in documents:
                if isinstance(doc, dict):
                    doc_id = str(doc.get("id") or uuid.uuid4())
                    text = str(doc.get("text") or doc.get("content") or "").replace("\x00", "")
                    dense_vec = doc.get("dense_vector") or doc.get("dense")
                    raw_payload = dict(doc.get("payload")) if "payload" in doc and isinstance(doc.get("payload"), dict) else {
                        k: v for k, v in doc.items()
                        if k not in ("id", "text", "dense_vector", "dense", "sparse_indices", "sparse_values", "sparse")
                    }
                    if "content" not in raw_payload and text:
                        raw_payload["content"] = text
                else:
                    doc_id = str(doc.id)
                    text = (doc.text or "").replace("\x00", "")
                    dense_vec = doc.dense_vector
                    raw_payload = doc.to_payload()

                if dense_vec is None and text and raw_payload.get("doc_type") != "code":
                    dense_vec = get_dense_embedding(text)

                if dense_vec is None:
                    placeholder_indices.append(len(embeddings))
                    raw_payload["_placeholder"] = True
                else:
                    self._placeholder_dim = len(dense_vec)

                ids.append(doc_id)
                embeddings.append(dense_vec)
                documents_text.append(text)
                metadatas.append(_sanitize_metadata(raw_payload))

            if placeholder_indices:
                dim = getattr(self, "_placeholder_dim", None)
                if not dim:
                    try:
                        peek = self.collection.peek(limit=1)
                        peek_embs = peek.get("embeddings") if isinstance(peek, dict) else None
                        if peek_embs is not None and len(peek_embs) > 0 and peek_embs[0] is not None:
                            dim = len(peek_embs[0])
                    except Exception:
                        dim = None
                if not dim:
                    try:
                        dim = get_dense_dim()
                    except Exception:
                        dim = 384
                    self._placeholder_dim = dim
                zero_vec = [0.0] * int(dim)
                for p_idx in placeholder_indices:
                    embeddings[p_idx] = list(zero_vec)

            effective_batch_size = max(1, batch_size)
            for i in range(0, len(ids), effective_batch_size):
                self.collection.upsert(
                    ids=ids[i : i + effective_batch_size],
                    embeddings=embeddings[i : i + effective_batch_size],
                    documents=documents_text[i : i + effective_batch_size],
                    metadatas=metadatas[i : i + effective_batch_size],
                )
            return True
        except Exception as e:
            logger.error(f"Error upserting documents into Chroma collection '{self.collection_name}': {e}")
            return False

    def delete_by_path(self, filepath: str) -> bool:
        """Purges vectors associated with a specific file path."""
        try:
            if self.collection is None and not self.ensure_collection():
                return False
            norm_fp = (filepath or "").replace("\\", "/")
            where_clause: Dict[str, Any] = (
                {"path": {"$eq": filepath}}
                if norm_fp == filepath
                else {"$or": [{"path": {"$eq": filepath}}, {"path": {"$eq": norm_fp}}]}
            )
            self.collection.delete(where=where_clause)
            return True
        except Exception as e:
            logger.error(f"Error deleting by path '{filepath}' in Chroma: {e}")
            return False

    def delete_by_repo(self, repo_name: str) -> bool:
        """Purges all vectors belonging to a repository."""
        try:
            if self.collection is None and not self.ensure_collection():
                return False
            self.collection.delete(where={"repo": {"$eq": repo_name}})
            return True
        except Exception as e:
            logger.error(f"Error deleting by repo '{repo_name}' in Chroma: {e}")
            return False

    def search(
        self,
        query_text: str,
        doc_type: Optional[str] = None,
        repo: Optional[str] = None,
        language: Optional[str] = None,
        category: Optional[str] = None,
        tag: Optional[str] = None,
        limit: int = 5,
        dense_weight: Optional[float] = None,
        search_mode: str = "semantic",
    ) -> List[VectorSearchResult]:
        if not query_text or not query_text.replace("\x00", "").strip():
            return []
        supported = self.get_capabilities().get("search_modes", ["semantic"])
        mode = (search_mode or "semantic").lower().strip()
        if mode not in supported:
            raise ValueError(
                f"Search mode '{search_mode}' is not supported by Chroma vector store. "
                f"Supported modes: {supported}"
            )
        if self.collection is None and not self.ensure_collection():
            return []
        return execute_chroma_search(
            collection=self.collection,
            collection_name=self.collection_name,
            supported_modes=supported,
            dense_embed_fn=get_dense_embedding,
            query_text=query_text,
            doc_type=doc_type,
            repo=repo,
            language=language,
            category=category,
            tag=tag,
            limit=limit,
            search_mode=search_mode,
        )

    def get_capabilities(self) -> Dict[str, Any]:
        return {"search_modes": ["semantic"], "supports_weighting": False}

    def get_stats(self) -> Dict[str, Any]:
        base_stats: Dict[str, Any] = {
            "backend": "chroma",
            "mode": self.mode,
            "configured_mode": getattr(self, "configured_mode", self.mode),
            "effective_mode": getattr(self, "effective_mode", self.mode),
            "fallback_active": getattr(self, "fallback_active", False),
            "fallback_reason": getattr(self, "fallback_reason", None),
            "collection_name": self.collection_name,
            "location": self.location,
        }
        try:
            if self.collection is None:
                base_stats.update({
                    "exists": False, "points_count": 0, "status": "not_initialized",
                    "capabilities": self.get_capabilities(),
                })
                return base_stats
            base_stats.update({
                "exists": True, "points_count": self.collection.count(), "status": "ok",
                "capabilities": self.get_capabilities(),
            })
            return base_stats
        except Exception as e:
            logger.error(f"Error getting stats for Chroma collection '{self.collection_name}': {e}")
            base_stats.update({
                "exists": False, "error": "Failed to retrieve Chroma statistics.",
                "capabilities": self.get_capabilities(),
            })
            return base_stats

    def health_check(self) -> Tuple[bool, str]:
        try:
            hb = self.client.heartbeat()
            count = self.collection.count() if self.collection is not None else 0
            fallback_note = (
                f" [DEGRADED: Fallback to {self.effective_mode} from {self.configured_mode} active; reason: {self.fallback_reason}]"
                if getattr(self, "fallback_active", False)
                else ""
            )
            return True, f"Chroma ({self.effective_mode} @ {self.location}) is healthy; heartbeat: {hb}, collection '{self.collection_name}' count: {count}{fallback_note}"
        except Exception as e:
            logger.warning(f"Chroma ({self.mode}) health check failed: {e}")
            return False, f"Chroma ({self.mode}) health check failed."

    def get_file_chunks(self, path: str, repo: Optional[str] = None) -> List[Dict[str, Any]]:
        if self.collection is None and not self.ensure_collection():
            return []
        return execute_chroma_file_chunks(collection=self.collection, path=path, repo=repo)

    def grep_chunks(
        self,
        pattern: str,
        repo: Optional[str] = None,
        path_glob: Optional[str] = None,
        is_regex: bool = False,
        case_sensitive: bool = False,
        limit: int = 100,
    ) -> List[Dict[str, Any]]:
        if self.collection is None and not self.ensure_collection():
            return []
        return execute_chroma_grep_chunks(
            collection=self.collection, pattern=pattern, repo=repo,
            path_glob=path_glob, is_regex=is_regex,
            case_sensitive=case_sensitive, limit=limit,
        )

    def close(self) -> None:
        pass


__all__ = [
    "ChromaVectorStore",
    "_sanitize_metadata",
    "get_default_chroma_storage_path",
    "validate_chroma_storage_path",
    "build_chroma_where_filter",
]
