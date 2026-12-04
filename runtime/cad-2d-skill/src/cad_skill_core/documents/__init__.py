"""Traceable source-document extraction."""

from .extract import extract_sources
from .models import SourceExtractionError, SourceFragment, UnsupportedSourceError
from .semantic_parser import (
    normalize_chinese_numerals_in_text,
    normalize_colloquial_mechanical_clauses,
    normalize_fragments_for_semantic_compilation,
    parse_chinese_int,
    resolve_contextual_nl_revision_prompt,
    try_llm_semantic_brief_supplement,
)
from .spec_compiler import compile_spec_from_files, compile_spec_from_fragments

__all__ = [
    "SourceExtractionError",
    "SourceFragment",
    "UnsupportedSourceError",
    "compile_spec_from_files",
    "compile_spec_from_fragments",
    "extract_sources",
    "normalize_chinese_numerals_in_text",
    "normalize_colloquial_mechanical_clauses",
    "normalize_fragments_for_semantic_compilation",
    "parse_chinese_int",
    "resolve_contextual_nl_revision_prompt",
    "try_llm_semantic_brief_supplement",
]
