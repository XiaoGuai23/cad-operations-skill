"""Explicit, deterministic extractors for drawing-source documents."""

from __future__ import annotations

import csv
import hashlib
import math
from pathlib import Path
import shutil
import subprocess
import tempfile
import unicodedata
from collections.abc import Callable, Sequence
from io import BytesIO, StringIO
from typing import Any, TypeAlias
import zipfile

from docx import Document
from PIL import Image
from pypdf import PdfReader

from .models import SourceExtractionError, SourceFragment, UnsupportedSourceError

OCRResult: TypeAlias = str | tuple[str, float]
OCRCallable: TypeAlias = Callable[[Path], OCRResult]

_TEXT_MEDIA_TYPES = {".md": "text/markdown", ".txt": "text/plain"}
_TABLE_MEDIA_TYPES = {
    ".csv": ("text/csv", ","),
    ".tsv": ("text/tab-separated-values", "\t"),
}
_IMAGE_MEDIA_TYPES = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".tif": "image/tiff",
    ".tiff": "image/tiff",
}
_DOC_MEDIA_TYPE = "application/msword"
_DOCX_MEDIA_TYPE = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
_PDF_MEDIA_TYPE = "application/pdf"


def extract_sources(
    paths: Sequence[Path], *, ocr: OCRCallable | None = None
) -> list[SourceFragment]:
    """Extract independently traceable fragments from supported source files.

    ``ocr`` is optional so image files remain usable without an OCR engine. It
    receives the image path and may return text alone or ``(text, confidence)``.
    OCR-derived fragments are capped at 0.7 confidence.
    """

    fragments: list[SourceFragment] = []
    for supplied_path in paths:
        path = Path(supplied_path)
        if not path.is_file():
            raise SourceExtractionError(path, None, "file does not exist or is not a regular file")

        suffix = path.suffix.lower()
        if suffix in _TEXT_MEDIA_TYPES:
            fragments.extend(_extract_text(path, _TEXT_MEDIA_TYPES[suffix]))
        elif suffix in _TABLE_MEDIA_TYPES:
            media_type, delimiter = _TABLE_MEDIA_TYPES[suffix]
            fragments.extend(_extract_delimited_table(path, media_type, delimiter))
        elif suffix == ".docx":
            fragments.extend(_extract_docx(path, ocr=ocr))
        elif suffix == ".doc":
            fragments.extend(_extract_doc(path, ocr=ocr))
        elif suffix == ".pdf":
            fragments.extend(_extract_pdf(path))
        elif suffix in _IMAGE_MEDIA_TYPES:
            fragments.extend(_extract_image(path, _IMAGE_MEDIA_TYPES[suffix], ocr))
        else:
            raise UnsupportedSourceError(path)
    return fragments


def _extract_text(path: Path, media_type: str) -> list[SourceFragment]:
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as error:
        raise SourceExtractionError(path, None, str(error)) from error

    fragments: list[SourceFragment] = []
    for line_number, line in enumerate(text.splitlines(), start=1):
        content = _normalize_content(line)
        if content:
            locator = f"lines {line_number}-{line_number}"
            fragments.append(_fragment(path, locator, media_type, content, 1.0))
    return fragments


def _paragraph_text_with_math(paragraph: Any) -> str:
    """Extract paragraph text including inline OMML math (`<m:oMath>` / `<m:t>`)."""
    p_el = getattr(paragraph, "_p", None)
    if p_el is None:
        return str(paragraph.text or "")
    has_math = any(node.tag.endswith("}oMath") for node in p_el.iter())
    if not has_math:
        return str(paragraph.text or "")
    parts: list[str] = []
    for node in p_el.iter():
        tag = node.tag.split("}")[-1]
        if tag == "t" and node.text:
            parts.append(node.text)
        elif tag == "br":
            parts.append("\n")
    return "".join(parts)


def _extract_docx(
    path: Path,
    *,
    ocr: OCRCallable | None = None,
    source_override: Path | None = None,
    media_type_override: str | None = None,
) -> list[SourceFragment]:
    eff_path = source_override or path
    eff_media = media_type_override or _DOCX_MEDIA_TYPE
    locator: str | None = None
    try:
        document = Document(path)
        fragments: list[SourceFragment] = []
        for paragraph_number, paragraph in enumerate(document.paragraphs, start=1):
            locator = f"paragraph {paragraph_number}"
            content = _normalize_content(_paragraph_text_with_math(paragraph))
            if content:
                fragments.append(_fragment(eff_path, locator, eff_media, content, 1.0))

        for table_number, table in enumerate(document.tables, start=1):
            for row_number, row in enumerate(table.rows, start=1):
                locator = f"table {table_number} row {row_number}"
                unique_cells: list[str] = []
                last_tc: object | None = None
                for cell in row.cells:
                    tc = getattr(cell, "_tc", None)
                    if tc is not None and tc is last_tc:
                        continue
                    last_tc = tc
                    unique_cells.append(cell.text)
                content = _normalize_content(" | ".join(unique_cells))
                if content:
                    fragments.append(_fragment(eff_path, locator, eff_media, content, 1.0))

        # Extract embedded images / engineering schematics from word/media/*
        with zipfile.ZipFile(path, "r") as archive:
            media_entries = sorted(
                name
                for name in archive.namelist()
                if name.startswith("word/media/") and Path(name).suffix.lower() in _IMAGE_MEDIA_TYPES
            )
            for img_idx, member_name in enumerate(media_entries, start=1):
                img_ext = Path(member_name).suffix.lower()
                img_media = _IMAGE_MEDIA_TYPES[img_ext]
                raw_bytes = archive.read(member_name)
                locator = f"embedded image {img_idx} ({Path(member_name).name})"
                with Image.open(BytesIO(raw_bytes)) as img:
                    w_px, h_px = img.size
                    fmt = img.format or img_ext.lstrip(".").upper()
                fragments.append(
                    _fragment(
                        eff_path,
                        locator,
                        img_media,
                        f"format: {fmt}; dimensions: {w_px} x {h_px}",
                        1.0,
                    )
                )
                if ocr is not None:
                    with tempfile.TemporaryDirectory(prefix="cad-docx-img-") as tmp:
                        tmp_img = Path(tmp) / Path(member_name).name
                        tmp_img.write_bytes(raw_bytes)
                        res = ocr(tmp_img)
                    ocr_txt, conf = _unpack_ocr_result(eff_path, res)
                    norm_ocr = _normalize_content(ocr_txt)
                    if norm_ocr:
                        fragments.append(
                            _fragment(
                                eff_path,
                                f"{locator} OCR text",
                                img_media,
                                norm_ocr,
                                min(max(conf, 0.0), 0.7),
                            )
                        )
        return fragments
    except SourceExtractionError:
        raise
    except Exception as error:  # DOCX XML and relationship parsers raise library-specific errors.
        raise SourceExtractionError(eff_path, locator, str(error)) from error


def _extract_doc(path: Path, *, ocr: OCRCallable | None = None) -> list[SourceFragment]:
    """Extract legacy binary `.doc` files via local `textutil` (macOS) or `soffice`/`libreoffice`."""
    resolved_src = path.resolve()
    with tempfile.TemporaryDirectory(prefix="cad-doc-conv-") as tmp:
        tmp_dir = Path(tmp)
        staged_docx = tmp_dir / "converted.docx"
        textutil_bin = shutil.which("textutil")
        soffice_bin = shutil.which("soffice") or shutil.which("libreoffice")
        converted = False
        last_err = ""
        if textutil_bin:
            proc = subprocess.run(
                [textutil_bin, "-convert", "docx", "-output", str(staged_docx), "--", str(resolved_src)],
                capture_output=True,
                text=True,
                timeout=60,
                check=False,
            )
            if proc.returncode == 0 and staged_docx.is_file():
                converted = True
            else:
                last_err = (proc.stderr or proc.stdout or "").strip()
        if not converted and soffice_bin:
            proc = subprocess.run(
                [soffice_bin, "--headless", "--convert-to", "docx", "--outdir", str(tmp_dir), str(resolved_src)],
                capture_output=True,
                text=True,
                timeout=90,
                check=False,
            )
            cand = tmp_dir / f"{resolved_src.stem}.docx"
            if proc.returncode == 0 and cand.is_file():
                staged_docx = cand
                converted = True
            else:
                last_err = (proc.stderr or proc.stdout or "").strip()
        if not converted:
            detail = last_err or "neither macOS textutil nor LibreOffice (soffice) is available to convert .doc"
            raise SourceExtractionError(path, None, detail)
        return _extract_docx(
            staged_docx,
            ocr=ocr,
            source_override=path,
            media_type_override=_DOC_MEDIA_TYPE,
        )


def _extract_delimited_table(
    path: Path, media_type: str, delimiter: str
) -> list[SourceFragment]:
    try:
        raw_text = path.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeError) as error:
        raise SourceExtractionError(path, None, str(error)) from error

    fragments: list[SourceFragment] = []
    try:
        reader = csv.reader(StringIO(raw_text), delimiter=delimiter)
        for row_number, row in enumerate(reader, start=1):
            cleaned = [cell.strip() for cell in row]
            if not any(cleaned):
                continue
            locator = f"table 1 row {row_number}"
            content = _normalize_content(" | ".join(cleaned))
            if content:
                fragments.append(_fragment(path, locator, media_type, content, 1.0))
    except csv.Error as error:
        raise SourceExtractionError(path, "table 1", str(error)) from error
    return fragments


def _extract_pdf(path: Path) -> list[SourceFragment]:
    locator: str | None = None
    try:
        reader = PdfReader(path)
        fragments: list[SourceFragment] = []
        for page_number, page in enumerate(reader.pages, start=1):
            locator = f"page {page_number}"
            content = _normalize_content(page.extract_text() or "")
            if content:
                fragments.append(_fragment(path, locator, _PDF_MEDIA_TYPE, content, 1.0))
        return fragments
    except SourceExtractionError:
        raise
    except Exception as error:  # pypdf exposes several parser and page-tree exception types.
        raise SourceExtractionError(path, locator, str(error)) from error


def _extract_image(
    path: Path, media_type: str, ocr: OCRCallable | None
) -> list[SourceFragment]:
    try:
        with Image.open(path) as image:
            width, height = image.size
            image_format = image.format or path.suffix.lstrip(".").upper()
    except (OSError, ValueError) as error:
        raise SourceExtractionError(path, None, str(error)) from error

    fragments = [
        _fragment(
            path,
            "image metadata",
            media_type,
            f"format: {image_format}; dimensions: {width} x {height}",
            1.0,
        )
    ]
    if ocr is None:
        return fragments

    try:
        result = ocr(path)
    except Exception as error:
        raise SourceExtractionError(path, "OCR text", str(error)) from error
    text, confidence = _unpack_ocr_result(path, result)
    content = _normalize_content(text)
    if content:
        fragments.append(
            _fragment(path, "OCR text", media_type, content, min(max(confidence, 0.0), 0.7))
        )
    return fragments


def _unpack_ocr_result(path: Path, result: OCRResult) -> tuple[str, float]:
    if isinstance(result, str):
        return result, 0.7
    if isinstance(result, tuple) and len(result) == 2 and isinstance(result[0], str):
        try:
            confidence = float(result[1])
        except (TypeError, ValueError) as error:
            raise SourceExtractionError(path, "OCR text", "OCR confidence must be numeric") from error
        if not math.isfinite(confidence):
            raise SourceExtractionError(path, "OCR text", "OCR confidence must be finite")
        return result[0], confidence
    raise SourceExtractionError(path, "OCR text", "OCR callable must return text or (text, confidence)")


def _fragment(
    path: Path,
    locator: str,
    media_type: str,
    text: str,
    confidence: float,
) -> SourceFragment:
    resolved_path = str(path.resolve())
    normalized_text = _normalize_content(text)
    digest = hashlib.sha256(
        f"{resolved_path}\n{locator}\n{normalized_text}".encode("utf-8")
    ).hexdigest()
    return SourceFragment(
        id=digest,
        file=resolved_path,
        locator=locator,
        media_type=media_type,
        text=normalized_text,
        confidence=confidence,
    )


def _normalize_content(text: str) -> str:
    normalized = unicodedata.normalize("NFC", text).replace("\r\n", "\n").replace("\r", "\n")
    return "\n".join(line.rstrip() for line in normalized.split("\n")).strip()
