import fnmatch
import json
import os
import re
from typing import Dict, Any, Optional

EXTENSION_TO_LANGUAGE = {
    ".py": "python",
    ".js": "javascript",
    ".jsx": "javascript",
    ".mjs": "javascript",
    ".cjs": "javascript",
    ".ts": "typescript",
    ".mts": "typescript",
    ".cts": "typescript",
    ".tsx": "tsx",
    ".cbl": "cobol",
    ".cob": "cobol",
    ".cpy": "cobol",
    ".jcl": "jcl",
    ".proc": "jcl",
    ".go": "go",
    ".rs": "rust",
    ".cs": "c_sharp",
    ".cpp": "cpp",
    ".cc": "cpp",
    ".cxx": "cpp",
    ".c": "c",
    ".h": "c",
    ".hpp": "cpp",
    ".java": "java",
    ".rb": "ruby",
    ".php": "php",
    ".sh": "bash",
    ".bash": "bash",
    ".sql": "sql",
    ".html": "html",
    ".htm": "html",
    ".css": "css",
    ".json": "json",
    ".yaml": "yaml",
    ".yml": "yaml",
    ".toml": "toml",
    ".md": "markdown",
    ".txt": "text"
}

_PARSERS: Dict[str, Any] = {}

_COBOL_DIVISION_CHECK_RE = re.compile(
    r"^\s*(?:IDENTIFICATION|ID|ENVIRONMENT|DATA|PROCEDURE)\s+DIVISION\b|^\s*PROGRAM-ID\s*\.",
    re.I,
)
_COBOL_DATA_ITEM_RE = re.compile(
    r"^\s*(?:0?[1-9]|[1-4][0-9]|66|77|88)\s+[A-Za-z0-9][A-Za-z0-9_-]*\b"
    r"(?:.*\b(?:PIC|PICTURE|COMP(?:-[0-9]+)?|BINARY|PACKED-DECIMAL|USAGE|OCCURS|REDEFINES|VALUE|VALUES|INDEXED|SIGN|SYNC|SYNCHRONIZED|JUSTIFIED|BLANK|EXTERNAL|GLOBAL)\b|\s*\.)",
    re.I,
)
_COBOL_COPY_OR_EXEC_RE = re.compile(
    r"^\s*(?:COPY\s+['\"]?[A-Za-z0-9_./\\-]+|EXEC\s+(?:SQL|CICS)\b)",
    re.I,
)
_NON_COBOL_AFP_OR_ASM_RE = re.compile(
    r"^\s*(?:FORMDEF|PAGEDEF|SETUNITS|OVERLAY|FONT|PRINTLINE|DEFINE\s+COLOR|CONDITION|PAGEFORMAT)\b"
    r"|^[A-Za-z@#$][A-Za-z0-9@#$]{0,7}\s+CSECT\b",
    re.I,
)
_JCL_CARD_RE = re.compile(
    r"^//(?:[A-Za-z0-9@#$]{1,8})?\s+(?:JOB|EXEC|PROC|PEND|DD|INCLUDE|JCLLIB|SET|OUTPUT|IF|ELSE|ENDIF)\b",
    re.I,
)
_JCL_SNIFF_RE = re.compile(
    r"^//(?:[A-Za-z0-9@#$]{1,8})?\s+(?:JOB|EXEC|PROC)\b",
    re.I,
)


def parse_language_overrides(raw: Any) -> Dict[str, str]:
    """Normalizes a JSON string or dict of `{path_glob: language}` overrides."""
    if not raw:
        return {}
    data = raw
    if isinstance(raw, str):
        stripped = raw.strip()
        if not stripped:
            return {}
        try:
            data = json.loads(stripped)
        except Exception:
            return {}
    if not isinstance(data, dict):
        return {}
    cleaned: Dict[str, str] = {}
    for k, v in data.items():
        if not isinstance(k, str) or not isinstance(v, str):
            continue
        pat = k.strip().replace("\\", "/")
        lang = v.strip().lower()
        if pat and lang:
            cleaned[pat] = lang
    return cleaned


def _normalize_override_path(filepath: str) -> str:
    clean = (filepath or "").replace("\\", "/")
    if "://" in clean:
        clean = clean.split("://", 1)[1]
    while clean.startswith("./"):
        clean = clean[2:]
    return clean.lstrip("/")


def match_language_override(filepath: str, language_overrides: Optional[Dict[str, str]]) -> Optional[str]:
    """Returns the overridden language if `filepath` matches a glob in `language_overrides`."""
    overrides = parse_language_overrides(language_overrides) if not isinstance(language_overrides, dict) else language_overrides
    if not overrides or not filepath:
        return None
    norm = _normalize_override_path(filepath)
    if not norm:
        return None
    norm_low = norm.lower()
    parts = norm.split("/")
    parts_low = norm_low.split("/")
    for pattern, lang in overrides.items():
        pat = pattern.strip().replace("\\", "/").lstrip("/")
        if not pat:
            continue
        pat_low = pat.lower()
        if fnmatch.fnmatch(norm, pat) or fnmatch.fnmatch(norm_low, pat_low):
            return lang.strip().lower()
        seg_count = pat.count("/") + 1
        if len(parts) >= seg_count:
            tail = "/".join(parts[-seg_count:])
            tail_low = "/".join(parts_low[-seg_count:])
            if fnmatch.fnmatch(tail, pat) or fnmatch.fnmatch(tail_low, pat_low):
                return lang.strip().lower()
    return None


def _cobol_code_slice(raw_line: str) -> Optional[str]:
    """Extracts the code area of a COBOL line (fixed or free format), returning None for comments/blanks."""
    line = raw_line.rstrip("\r\n")
    if not line.strip():
        return None
    if len(line) >= 7 and (line[:6].isdigit() or line[:6] == "      "):
        indicator = line[6]
        if indicator in ("*", "/"):
            return None
        if indicator in (" ", "-", "D", "d"):
            code = line[7:72] if len(line) >= 72 else line[7:]
            stripped = code.strip()
            return stripped if stripped and not stripped.startswith("*>") else None
    stripped = line.lstrip()
    if stripped.startswith("*>") or stripped.startswith("*"):
        return None
    return stripped


def looks_like_cobol_content(content: str) -> bool:
    """Checks whether text content looks like a COBOL program or copybook (excluding AFP overlays, JCL, Assembler)."""
    if not content or not content.strip():
        return False

    non_empty_checked = 0
    data_item_hits = 0
    group_01_hit = False
    subordinate_hit = False
    afp_or_asm_hits = 0
    jcl_hits = 0

    for raw in content.splitlines()[:400]:
        stripped_raw = raw.strip()
        if not stripped_raw:
            continue
        non_empty_checked += 1
        if stripped_raw.startswith("//"):
            if _JCL_CARD_RE.match(stripped_raw):
                jcl_hits += 1
            continue
        code = _cobol_code_slice(raw)
        if not code:
            continue
        if _COBOL_DIVISION_CHECK_RE.match(code):
            return True
        if _NON_COBOL_AFP_OR_ASM_RE.match(code):
            afp_or_asm_hits += 1
            continue
        if _COBOL_COPY_OR_EXEC_RE.match(code):
            return True
        m_data = _COBOL_DATA_ITEM_RE.match(code)
        if m_data:
            data_item_hits += 1
            lvl = int(re.match(r"^\s*(\d{1,2})\b", code).group(1))
            if lvl in (1, 77):
                group_01_hit = True
            elif 2 <= lvl <= 49 or lvl == 88:
                subordinate_hit = True
            if re.search(r"\b(?:PIC|PICTURE|COMP(?:-[0-9]+)?|VALUE|OCCURS|REDEFINES|USAGE)\b", code, re.I):
                return True
        if non_empty_checked >= 200:
            break

    if jcl_hits >= 1 or afp_or_asm_hits >= 1:
        return False
    return (group_01_hit and subordinate_hit) or data_item_hits >= 2


def looks_like_jcl_content(content: str) -> bool:
    """Checks whether text content contains z/OS JCL statement cards."""
    if not content or not content.strip():
        return False
    for raw in content.splitlines()[:150]:
        line = raw.rstrip("\r\n")
        if not line.strip() or line.startswith("//*"):
            continue
        if _JCL_CARD_RE.match(line):
            return True
    return False


def sniff_extensionless_language(content: str) -> Optional[str]:
    """Best-effort content sniffing for extensionless mainframe files (COBOL division header or JCL JOB/EXEC/PROC)."""
    if not content or not content.strip():
        return None
    for raw in content.splitlines()[:150]:
        line = raw.rstrip("\r\n")
        if not line.strip():
            continue
        if line.startswith("//") and not line.startswith("//*"):
            if _JCL_SNIFF_RE.match(line):
                return "jcl"
            continue
        code = _cobol_code_slice(raw)
        if code and _COBOL_DIVISION_CHECK_RE.match(code):
            return "cobol"
    return None


def get_tree_sitter_parser(lang_name: str):
    """Retrieve or initialize a cached Tree-sitter parser for a language."""
    if lang_name in _PARSERS:
        return _PARSERS[lang_name]
    try:
        import tree_sitter_language_pack as tslp
        try:
            parser = tslp.get_parser(lang_name)
        except Exception:
            # Fallback for naming variants like c_sharp <-> csharp
            alt_name = "csharp" if lang_name == "c_sharp" else "c_sharp" if lang_name == "csharp" else lang_name
            parser = tslp.get_parser(alt_name)
        _PARSERS[lang_name] = parser
        return parser
    except Exception:
        return None


def detect_language(
    filepath: str,
    content: Optional[str] = None,
    language_overrides: Optional[Dict[str, str]] = None,
) -> str:
    bname = os.path.basename((filepath or "").replace("\\", "/"))
    ext = os.path.splitext(bname)[1].lower()
    if ext in EXTENSION_TO_LANGUAGE:
        return EXTENSION_TO_LANGUAGE[ext]

    if language_overrides:
        ov_lang = match_language_override(filepath, language_overrides)
        if ov_lang:
            if ov_lang == "cobol" and content is not None and not looks_like_cobol_content(content):
                return "text"
            if ov_lang == "jcl" and content is not None and not looks_like_jcl_content(content):
                return "text"
            return ov_lang

    if not ext and content is not None:
        sniffed = sniff_extensionless_language(content)
        if sniffed:
            return sniffed

    return "text"


def is_cobol_file(
    filepath: Optional[str],
    language: Optional[str] = None,
    content: Optional[str] = None,
    language_overrides: Optional[Dict[str, str]] = None,
) -> bool:
    """Shared COBOL check based on detected language (works for extensionless members too)."""
    if language:
        return language.strip().lower() == "cobol"
    if not filepath:
        return False
    return detect_language(filepath, content=content, language_overrides=language_overrides) == "cobol"


def is_code_file(
    filepath: str,
    content: Optional[str] = None,
    language_overrides: Optional[Dict[str, str]] = None,
    language: Optional[str] = None,
) -> bool:
    lang = (language or "").strip().lower() or detect_language(
        filepath, content=content, language_overrides=language_overrides
    )
    return lang not in ("markdown", "text", "json", "yaml", "toml", "html")

