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


_OMML_NS_MARKER = "}oMath"
_UNVERIFIED_MATH_CONFIDENCE = 0.45
_OMML_PROP_TAGS = frozenset(
    {
        "rPr",
        "pPr",
        "ctrlPr",
        "oMathParaPr",
        "fPr",
        "sSupPr",
        "sSubPr",
        "sSubSupPr",
        "sPrePr",
        "radPr",
        "dPr",
        "naryPr",
        "funcPr",
        "argPr",
        "boxPr",
        "borderBoxPr",
        "barPr",
        "accPr",
        "eqArrPr",
        "mPr",
        "mcs",
        "limLowPr",
        "limUppPr",
        "groupChrPr",
        "phantPr",
    }
)


def _xml_local_tag(node: Any) -> str:
    tag = getattr(node, "tag", "")
    return tag.split("}")[-1] if isinstance(tag, str) else ""


def _xml_attr_val(node: Any, attr_local: str, default: str = "") -> str:
    attrib = getattr(node, "attrib", None) or {}
    for k, v in attrib.items():
        if k == attr_local or (isinstance(k, str) and k.endswith(f"}}{attr_local}")):
            return str(v)
    return default


def _xml_first_child(node: Any, local_name: str) -> Any | None:
    for child in node:
        if _xml_local_tag(child) == local_name:
            return child
    return None


def _wrap_omml_atom(expr: str) -> str:
    s = expr.strip()
    if len(s) <= 1:
        return s
    if s.startswith("(") and s.endswith(")"):
        depth = 0
        balanced_outer = True
        for idx, ch in enumerate(s):
            if ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
                if depth == 0 and idx < len(s) - 1:
                    balanced_outer = False
                    break
        if balanced_outer and depth == 0:
            return s
    if any(op in s for op in ("+", "-", "/", " ")):
        return f"({s})"
    return s


def _collect_raw_math_tokens(node: Any) -> str:
    toks: list[str] = []
    for sub in node.iter():
        if _xml_local_tag(sub) == "t" and sub.text:
            toks.append(sub.text)
    return " ".join("".join(toks).split())


def _serialize_omml_element(node: Any) -> tuple[str, bool]:
    """Deterministically serialize an OMML XML subtree to readable math text and flag unverified structures."""
    tag = _xml_local_tag(node)
    if not tag or tag in _OMML_PROP_TAGS:
        return "", False

    if tag in {"oMathPara", "oMath", "e", "num", "den", "sub", "sup", "deg", "fName", "lim", "box", "borderBox"}:
        parts: list[str] = []
        unverified = False
        for child in node:
            piece, child_unv = _serialize_omml_element(child)
            parts.append(piece)
            unverified = unverified or child_unv
        return "".join(parts), unverified

    if tag == "r":
        run_parts: list[str] = []
        for child in node:
            ctag = _xml_local_tag(child)
            if ctag == "t" and child.text:
                run_parts.append(child.text)
            elif ctag in {"br", "cr"}:
                run_parts.append("\n")
            elif ctag == "tab":
                run_parts.append("\t")
        return "".join(run_parts), False

    if tag == "t":
        return str(node.text or ""), False

    if tag == "f":
        fpr = _xml_first_child(node, "fPr")
        ftype_el = _xml_first_child(fpr, "type") if fpr is not None else None
        ftype = _xml_attr_val(ftype_el, "val", "bar") if ftype_el is not None else "bar"
        num_el = _xml_first_child(node, "num")
        den_el = _xml_first_child(node, "den")
        num_s, num_u = _serialize_omml_element(num_el) if num_el is not None else ("", True)
        den_s, den_u = _serialize_omml_element(den_el) if den_el is not None else ("", True)
        num_clean = num_s.strip()
        den_clean = den_s.strip()
        if not num_clean or not den_clean or ftype == "noBar":
            raw_tok = _collect_raw_math_tokens(node)
            return f"[OMML_UNVERIFIED:f:{raw_tok}]", True
        return f"{_wrap_omml_atom(num_clean)}/{_wrap_atom_den(den_clean)}", (num_u or den_u)

    if tag == "sSup":
        e_el = _xml_first_child(node, "e")
        sup_el = _xml_first_child(node, "sup")
        base_s, bu = _serialize_omml_element(e_el) if e_el is not None else ("", True)
        sup_s, su = _serialize_omml_element(sup_el) if sup_el is not None else ("", True)
        if not base_s.strip() or not sup_s.strip():
            return f"[OMML_UNVERIFIED:sSup:{_collect_raw_math_tokens(node)}]", True
        return f"{_wrap_omml_atom(base_s.strip())}^{_wrap_omml_atom(sup_s.strip())}", (bu or su)

    if tag == "sSub":
        e_el = _xml_first_child(node, "e")
        sub_el = _xml_first_child(node, "sub")
        base_s, bu = _serialize_omml_element(e_el) if e_el is not None else ("", True)
        sub_s, su = _serialize_omml_element(sub_el) if sub_el is not None else ("", True)
        if not base_s.strip() or not sub_s.strip():
            return f"[OMML_UNVERIFIED:sSub:{_collect_raw_math_tokens(node)}]", True
        return f"{_wrap_omml_atom(base_s.strip())}_{_wrap_omml_atom(sub_s.strip())}", (bu or su)

    if tag == "sSubSup":
        e_el = _xml_first_child(node, "e")
        sub_el = _xml_first_child(node, "sub")
        sup_el = _xml_first_child(node, "sup")
        base_s, bu = _serialize_omml_element(e_el) if e_el is not None else ("", True)
        sub_s, sbu = _serialize_omml_element(sub_el) if sub_el is not None else ("", True)
        sup_s, spu = _serialize_omml_element(sup_el) if sup_el is not None else ("", True)
        if not base_s.strip() or not sub_s.strip() or not sup_s.strip():
            return f"[OMML_UNVERIFIED:sSubSup:{_collect_raw_math_tokens(node)}]", True
        return (
            f"{_wrap_omml_atom(base_s.strip())}_{_wrap_omml_atom(sub_s.strip())}^{_wrap_omml_atom(sup_s.strip())}",
            (bu or sbu or spu),
        )

    if tag == "rad":
        rpr = _xml_first_child(node, "radPr")
        deg_hide_el = _xml_first_child(rpr, "degHide") if rpr is not None else None
        deg_hide = _xml_attr_val(deg_hide_el, "val", "0").lower() in {"1", "on", "true"} if deg_hide_el is not None else False
        deg_el = _xml_first_child(node, "deg")
        e_el = _xml_first_child(node, "e")
        deg_s, du = _serialize_omml_element(deg_el) if (deg_el is not None and not deg_hide) else ("", False)
        e_s, eu = _serialize_omml_element(e_el) if e_el is not None else ("", True)
        if not e_s.strip():
            return f"[OMML_UNVERIFIED:rad:{_collect_raw_math_tokens(node)}]", True
        if deg_s.strip():
            return f"root({deg_s.strip()}, {e_s.strip()})", (du or eu)
        return f"sqrt({e_s.strip()})", (du or eu)

    if tag == "d":
        dpr = _xml_first_child(node, "dPr")
        beg_el = _xml_first_child(dpr, "begChr") if dpr is not None else None
        sep_el = _xml_first_child(dpr, "sepChr") if dpr is not None else None
        end_el = _xml_first_child(dpr, "endChr") if dpr is not None else None
        beg = _xml_attr_val(beg_el, "val", "(") if beg_el is not None else "("
        sep = _xml_attr_val(sep_el, "val", ",") if sep_el is not None else ","
        end = _xml_attr_val(end_el, "val", ")") if end_el is not None else ")"
        elems: list[str] = []
        any_unv = False
        for child in node:
            if _xml_local_tag(child) == "e":
                es, eu = _serialize_omml_element(child)
                elems.append(es)
                any_unv = any_unv or eu
        return f"{beg}{sep.join(elems)}{end}", any_unv

    if tag == "func":
        fn_el = _xml_first_child(node, "fName")
        e_el = _xml_first_child(node, "e")
        fn_s, fu = _serialize_omml_element(fn_el) if fn_el is not None else ("", True)
        e_s, eu = _serialize_omml_element(e_el) if e_el is not None else ("", True)
        if not fn_s.strip():
            return f"[OMML_UNVERIFIED:func:{_collect_raw_math_tokens(node)}]", True
        return f"{fn_s.strip()}({e_s.strip()})", (fu or eu)

    raw_fallback = _collect_raw_math_tokens(node)
    return f"[OMML_UNVERIFIED:{tag}:{raw_fallback}]", True


def _wrap_atom_den(expr: str) -> str:
    s = expr.strip()
    if len(s) <= 1:
        return s
    if any(op in s for op in ("+", "-", "*", "/", "^", " ")) and not (s.startswith("(") and s.endswith(")")):
        return f"({s})"
    return _wrap_omml_atom(s)


def _extract_wp_xml_text_with_math(p_el: Any) -> tuple[str, bool]:
    """Extract ordered Word paragraph (`w:p`) text + structured OMML formulas (`<m:oMath>`)."""
    has_math = any(isinstance(n.tag, str) and n.tag.endswith(_OMML_NS_MARKER) for n in p_el.iter())
    if not has_math:
        plain_parts: list[str] = []
        for sub in p_el.iter():
            stag = _xml_local_tag(sub)
            if stag == "t" and sub.text:
                plain_parts.append(sub.text)
            elif stag in {"br", "cr"}:
                plain_parts.append("\n")
            elif stag == "tab":
                plain_parts.append("\t")
        return "".join(plain_parts), False

    parts: list[str] = []
    has_unverified = False

    def _walk_wp_child(el: Any) -> None:
        nonlocal has_unverified
        ltag = _xml_local_tag(el)
        if ltag in {"pPr", "rPr", "del", "instrText"}:
            return
        if ltag in {"oMathPara", "oMath"}:
            math_txt, unv = _serialize_omml_element(el)
            parts.append(math_txt)
            if unv:
                has_unverified = True
            return
        if ltag == "t":
            if el.text:
                parts.append(el.text)
            return
        if ltag in {"br", "cr"}:
            parts.append("\n")
            return
        if ltag == "tab":
            parts.append("\t")
            return
        for ch in el:
            _walk_wp_child(ch)

    for child in p_el:
        _walk_wp_child(child)
    return "".join(parts), has_unverified


def _paragraph_text_with_math(paragraph: Any) -> tuple[str, bool]:
    """Extract paragraph text including structured OMML math and unverified-math flag."""
    p_el = getattr(paragraph, "_p", None)
    if p_el is None:
        return str(paragraph.text or ""), False
    return _extract_wp_xml_text_with_math(p_el)


def _table_cell_text_with_math(cell: Any) -> tuple[str, bool]:
    """Extract table cell text including structured OMML math across all cell paragraphs."""
    tc_el = getattr(cell, "_tc", None)
    if tc_el is None:
        return str(cell.text or ""), False
    para_texts: list[str] = []
    cell_unverified = False
    for child in tc_el:
        ctag = _xml_local_tag(child)
        if ctag == "p":
            ptxt, punv = _extract_wp_xml_text_with_math(child)
            if ptxt.strip():
                para_texts.append(ptxt.strip())
            cell_unverified = cell_unverified or punv
        elif ctag == "tbl":
            for sub_p in child.iter():
                if _xml_local_tag(sub_p) == "p":
                    ptxt, punv = _extract_wp_xml_text_with_math(sub_p)
                    if ptxt.strip():
                        para_texts.append(ptxt.strip())
                    cell_unverified = cell_unverified or punv
    return "\n".join(para_texts), cell_unverified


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
            raw_para, para_unverified = _paragraph_text_with_math(paragraph)
            content = _normalize_content(raw_para)
            if content:
                conf = _UNVERIFIED_MATH_CONFIDENCE if para_unverified else 1.0
                fragments.append(_fragment(eff_path, locator, eff_media, content, conf))

        for table_number, table in enumerate(document.tables, start=1):
            for row_number, row in enumerate(table.rows, start=1):
                locator = f"table {table_number} row {row_number}"
                unique_cells: list[str] = []
                row_unverified = False
                last_tc: object | None = None
                for cell in row.cells:
                    tc = getattr(cell, "_tc", None)
                    if tc is not None and tc is last_tc:
                        continue
                    last_tc = tc
                    cell_txt, cell_unv = _table_cell_text_with_math(cell)
                    unique_cells.append(cell_txt)
                    row_unverified = row_unverified or cell_unv
                content = _normalize_content(" | ".join(unique_cells))
                if content:
                    conf = _UNVERIFIED_MATH_CONFIDENCE if row_unverified else 1.0
                    fragments.append(_fragment(eff_path, locator, eff_media, content, conf))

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
