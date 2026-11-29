"""
tests/test_security_secret_logging.py
=====================================
Regression suite enforcing zero clear-text credential logging and zero hardcoded
API secrets across backend/ and paper_orchestra/.

Covers:
  1. CodeQL Alert #91: paper_orchestra/utils/scholar_utils.py (no S2_API_KEY logging).
  2. CodeQL Alert #90: paper_orchestra/autoraters/citation_f1.py (no S2_API_KEY logging).
  3. Secret Scanning Alert #6: backend/hybrid/rag.py (no hardcoded Tavily API keys).
  4. Query-param credential leak hardening: backend/benchmarks/engine.py (Gemini header auth).
  5. Repo-wide AST regression guard against clear-text logging of sensitive identifiers.
"""

import ast
import importlib.util
import sys
import tempfile
import types
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent

LOG_CALL_NAMES = {"print", "debug", "info", "warning", "error", "critical", "exception"}
SENSITIVE_VAR_TOKENS = (
    "api_key",
    "s2_api_key",
    "tavily_api_key",
    "gemini_api_key",
    "openai_api_key",
    "sender_password",
    "smtp_password",
    "private_key",
    "auth_token",
    "access_token",
)


def _find_cleartext_logging_violations(py_path: Path) -> list[str]:
    source = py_path.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(py_path))
    findings: list[str] = []

    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        func_name = (
            func.id
            if isinstance(func, ast.Name)
            else (func.attr if isinstance(func, ast.Attribute) else "")
        )
        if func_name not in LOG_CALL_NAMES:
            continue

        all_args = list(node.args) + [kw.value for kw in node.keywords]
        for arg in all_args:
            for sub in ast.walk(arg):
                ident = (
                    sub.id
                    if isinstance(sub, ast.Name)
                    else (sub.attr if isinstance(sub, ast.Attribute) else "")
                )
                if ident and any(tok in ident.lower() for tok in SENSITIVE_VAR_TOKENS):
                    findings.append(f"{py_path.relative_to(REPO_ROOT)}:{node.lineno} {func_name}({ident})")
    return findings


def _load_module_with_stubs(module_name: str, file_path: Path, stubs: dict[str, types.ModuleType]):
    saved: dict[str, types.ModuleType | None] = {}
    for name, mod in stubs.items():
        saved[name] = sys.modules.get(name)
        sys.modules[name] = mod

    try:
        spec = importlib.util.spec_from_file_location(module_name, str(file_path))
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module
    finally:
        for name, old in saved.items():
            if old is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = old


def test_scholar_utils_does_not_log_s2_api_key(monkeypatch, capsys):
    """Verify paper_orchestra/utils/scholar_utils.py never prints SEMANTIC_SCHOLAR_API_KEY."""
    sentinel = "S2_SENTINEL_SECRET_NEVER_LOG_987654"
    monkeypatch.setenv("SEMANTIC_SCHOLAR_API_KEY", sentinel)

    stubs = {}
    if "thefuzz" not in sys.modules:
        thefuzz_mod = types.ModuleType("thefuzz")
        thefuzz_mod.fuzz = types.SimpleNamespace(ratio=lambda a, b: 0)
        stubs["thefuzz"] = thefuzz_mod

    mod = _load_module_with_stubs(
        "_test_scholar_utils_isolated",
        REPO_ROOT / "paper_orchestra" / "utils" / "scholar_utils.py",
        stubs,
    )
    captured = capsys.readouterr()

    assert mod.S2_API_KEY == sentinel
    assert sentinel not in captured.out
    assert sentinel not in captured.err


def test_citation_f1_does_not_log_s2_api_key(monkeypatch, capsys):
    """Verify paper_orchestra/autoraters/citation_f1.py never prints SEMANTIC_SCHOLAR_API_KEY."""
    sentinel = "S2_SENTINEL_SECRET_NEVER_LOG_123456"
    monkeypatch.setenv("SEMANTIC_SCHOLAR_API_KEY", sentinel)

    stubs: dict[str, types.ModuleType] = {}

    joblib_mod = types.ModuleType("joblib")
    joblib_mod.Parallel = lambda *a, **k: (lambda x: [])
    joblib_mod.delayed = lambda fn: fn
    stubs["joblib"] = joblib_mod

    tqdm_mod = types.ModuleType("tqdm")
    tqdm_mod.tqdm = lambda it, **k: it
    stubs["tqdm"] = tqdm_mod

    utils_pkg = types.ModuleType("utils")
    utils_pdf = types.ModuleType("utils.pdf_utils")
    utils_pdf.get_paper_references_from_pdf = lambda *a, **k: []
    utils_pdf.load_paper = lambda *a, **k: ""
    utils_common = types.ModuleType("utils.common_utils")
    utils_common.create_log_folder = lambda **k: tempfile.gettempdir()
    utils_parsing = types.ModuleType("utils.content_parsing_utils")
    utils_parsing.extract_paper_title_from_citation = lambda x: x
    utils_llm = types.ModuleType("utils.llm_backend_utils")
    utils_llm.call_llm_with_text_prompt = lambda **k: {}

    stubs["utils"] = utils_pkg
    stubs["utils.pdf_utils"] = utils_pdf
    stubs["utils.common_utils"] = utils_common
    stubs["utils.content_parsing_utils"] = utils_parsing
    stubs["utils.llm_backend_utils"] = utils_llm

    mod = _load_module_with_stubs(
        "_test_citation_f1_isolated",
        REPO_ROOT / "paper_orchestra" / "autoraters" / "citation_f1.py",
        stubs,
    )
    captured = capsys.readouterr()

    assert mod.S2_API_KEY == sentinel
    assert sentinel not in captured.out
    assert sentinel not in captured.err


def test_rag_pipeline_no_hardcoded_tavily_secret(monkeypatch):
    """Verify backend/hybrid/rag.py has no hardcoded Tavily key and reads from env."""
    rag_path = REPO_ROOT / "backend" / "hybrid" / "rag.py"
    rag_source = rag_path.read_text(encoding="utf-8")
    assert "tvly-" not in rag_source, "Hardcoded Tavily API key must never appear in rag.py"

    sentinel = "env-configured-tavily-sentinel-key"
    monkeypatch.setenv("TAVILY_API_KEY", f"  {sentinel}  ")

    fake_chroma = types.ModuleType("chromadb")
    fake_client = types.SimpleNamespace(get_or_create_collection=lambda name: object())
    fake_chroma.PersistentClient = lambda path: fake_client

    mod = _load_module_with_stubs(
        "_test_hybrid_rag_isolated",
        rag_path,
        {"chromadb": fake_chroma},
    )
    assert mod.global_rag_pipeline.tavily_api_key == sentinel


def test_gemini_benchmark_uses_header_not_query_param():
    """Verify backend/benchmarks/engine.py sends Gemini API key via header, not URL query param."""
    engine_path = REPO_ROOT / "backend" / "benchmarks" / "engine.py"
    source = engine_path.read_text(encoding="utf-8")
    assert "?key=" not in source, "API keys must not be embedded in URL query strings"
    assert "x-goog-api-key" in source


def test_repository_wide_zero_cleartext_logging_regression():
    """Verify AST check finds zero clear-text logging of sensitive variables in backend/ & paper_orchestra/."""
    findings: list[str] = []
    for root_dir in ("backend", "paper_orchestra"):
        base = REPO_ROOT / root_dir
        if not base.exists():
            continue
        for py_file in base.rglob("*.py"):
            findings.extend(_find_cleartext_logging_violations(py_file))

    assert findings == [], f"Clear-text sensitive logging detected: {findings}"
