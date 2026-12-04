"""Unit tests for recursive OMML math serialization, DOCX zip/XXE/image-bomb guards, and isolated `.doc` conversion."""

from __future__ import annotations

import os
from pathlib import Path
import subprocess
import zipfile

import docx
from docx.oxml import parse_xml
from PIL import Image
import pytest

from cad_skill_core.documents.extract import (
    SourceExtractionError,
    _serialize_omml,
    extract_sources,
    validate_safe_docx_archive,
)
from cad_skill_core.standards.template_learner import learn_thesis_template_from_docx


_NS_DECL = (
    'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main" '
    'xmlns:m="http://schemas.openxmlformats.org/officeDocument/2006/math" '
    'xmlns:mc="http://schemas.openxmlformats.org/markup-compatibility/2006"'
)


def test_recursive_omml_serialization_and_table_cell_math(tmp_path: Path) -> None:
    """Verify `<m:f>`, `<m:sSup>`, `<m:sSub>`, `<m:sSubSup>`, `<m:rad>`, `<m:d>`, `<w:tab/>`, `<w:del>`, and `<mc:Fallback>`."""
    doc_path = tmp_path / "omml_full.docx"
    d = docx.Document()

    # Paragraph 1: Darcy-Weisbach + radical + bracket delimiter + tracked deletion + Fallback + tab
    p1 = d.add_paragraph()
    p1._p.append(parse_xml(f"<w:r {_NS_DECL}><w:t>比摩阻</w:t><w:tab/></w:r>"))
    p1._p.append(
        parse_xml(
            f"<w:del {_NS_DECL}><w:r><w:t>DELETED_OLD_FORMULA</w:t></w:r></w:del>"
        )
    )
    p1._p.append(
        parse_xml(
            f"<mc:AlternateContent {_NS_DECL}>"
            "<mc:Choice Requires=\"m\"><w:r><w:t>R=</w:t></w:r></mc:Choice>"
            "<mc:Fallback><w:r><w:t>DUPLICATE_FALLBACK_TEXT</w:t></w:r></mc:Fallback>"
            "</mc:AlternateContent>"
        )
    )
    p1._p.append(
        parse_xml(
            f"<m:oMath {_NS_DECL}>"
            "<m:f>"
            "<m:num><m:sSubSup><m:e><m:r><m:t>v</m:t></m:r></m:e><m:sub><m:r><m:t>i</m:t></m:r></m:sub><m:sup><m:r><m:t>2</m:t></m:r></m:sup></m:sSubSup></m:num>"
            "<m:den><m:r><m:t>2g</m:t></m:r><m:sSub><m:e><m:r><m:t>d</m:t></m:r></m:e><m:sub><m:r><m:t>n</m:t></m:r></m:sub></m:sSub></m:den>"
            "</m:f>"
            "<m:r><m:t>+</m:t></m:r>"
            "<m:rad><m:deg/><m:e><m:sSup><m:e><m:r><m:t>x</m:t></m:r></m:e><m:sup><m:r><m:t>2</m:t></m:r></m:sup></m:sSup></m:e></m:rad>"
            "<m:d><m:dPr><m:begChr m:val=\"[\"/><m:endChr m:val=\"]\"/></m:dPr><m:e><m:r><m:t>a+b</m:t></m:r></m:e></m:d>"
            "<m:d><m:e><m:r><m:t>c+d</m:t></m:r></m:e></m:d>"
            "</m:oMath>"
        )
    )

    # Table 1: cell containing OMML formula
    tbl = d.add_table(rows=1, cols=2)
    tbl.cell(0, 0).text = "热媒流量公式"
    c_p = tbl.cell(0, 1).paragraphs[0]
    c_p._p.append(
        parse_xml(
            f"<m:oMath {_NS_DECL}>"
            "<m:r><m:t>G=0.86</m:t></m:r>"
            "<m:f><m:num><m:r><m:t>Q</m:t></m:r></m:num><m:den><m:sSub><m:e><m:r><m:t>t</m:t></m:r></m:e><m:sub><m:r><m:t>g</m:t></m:r></m:sub></m:sSub><m:r><m:t>-</m:t></m:r><m:sSub><m:e><m:r><m:t>t</m:t></m:r></m:e><m:sub><m:r><m:t>h</m:t></m:r></m:sub></m:sSub></m:den></m:f>"
            "</m:oMath>"
        )
    )
    d.save(doc_path)

    frags = extract_sources([doc_path])
    by_loc = {f.locator: f.text for f in frags}

    p1_txt = by_loc["paragraph 1"]
    assert "比摩阻\tR=(v_i^2)/(2gd_n)+sqrt(x^2)[a+b](c+d)" == p1_txt
    assert "DELETED_OLD_FORMULA" not in p1_txt
    assert "DUPLICATE_FALLBACK_TEXT" not in p1_txt

    t1_txt = by_loc["table 1 row 1"]
    assert "热媒流量公式 | G=0.86(Q)/(t_g-t_h)" == t1_txt

    # Direct degree radical check
    cube_root = parse_xml(
        f"<m:rad {_NS_DECL}><m:deg><m:r><m:t>3</m:t></m:r></m:deg><m:e><m:r><m:t>V</m:t></m:r></m:e></m:rad>"
    )
    assert _serialize_omml(cube_root) == "sqrt[3](V)"


def test_docx_safety_rejects_entry_count_size_xxe_and_image_bombs(tmp_path: Path) -> None:
    """Verify `validate_safe_docx_archive` blocks >512 entries, >32MiB single, >64MiB total, XXE/DTD, and >25MP images."""
    valid_docx = tmp_path / "base.docx"
    doc = docx.Document()
    doc.add_paragraph("安全基准文档")
    doc.save(valid_docx)
    validate_safe_docx_archive(valid_docx)

    # 1. > 512 entries
    too_many = tmp_path / "too_many_entries.docx"
    with zipfile.ZipFile(too_many, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for idx in range(515):
            zf.writestr(f"word/extra_{idx}.txt", b"x")
    with pytest.raises(SourceExtractionError, match="entry count"):
        extract_sources([too_many])
    with pytest.raises(SourceExtractionError, match="entry count"):
        learn_thesis_template_from_docx(too_many)

    # 2. Single entry > 32 MiB (33 MiB of zeros compresses to ~33 KiB on disk)
    oversize_single = tmp_path / "single_33mb.docx"
    with zipfile.ZipFile(oversize_single, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("word/huge.xml", b"\x00" * (33 * 1024 * 1024))
    with pytest.raises(SourceExtractionError, match="exceeds"):
        extract_sources([oversize_single])
    with pytest.raises(SourceExtractionError, match="exceeds"):
        learn_thesis_template_from_docx(oversize_single)

    # 3. Cumulative uncompressed > 64 MiB across 3 x 22 MiB entries (each <= 32 MiB)
    oversize_total = tmp_path / "total_66mb.docx"
    chunk_22mb = b"\x00" * (22 * 1024 * 1024)
    with zipfile.ZipFile(oversize_total, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("word/part1.bin", chunk_22mb)
        zf.writestr("word/part2.bin", chunk_22mb)
        zf.writestr("word/part3.bin", chunk_22mb)
    with pytest.raises(SourceExtractionError, match="total"):
        extract_sources([oversize_total])

    # 4. Forbidden <!DOCTYPE / <!ENTITY in XML and .rels (UTF-8 & UTF-16LE)
    xxe_docx = tmp_path / "xxe_bomb.docx"
    with zipfile.ZipFile(valid_docx, "r") as zin, zipfile.ZipFile(xxe_docx, "w") as zout:
        for item in zin.infolist():
            if item.filename != "word/document.xml":
                zout.writestr(item, zin.read(item.filename))
        zout.writestr(
            "word/document.xml",
            b'<?xml version="1.0"?><!DOCTYPE foo [<!ENTITY xxe SYSTEM "file:///etc/passwd">]><w:document/>',
        )
    with pytest.raises(SourceExtractionError, match="DOCTYPE|ENTITY"):
        extract_sources([xxe_docx])
    with pytest.raises(SourceExtractionError, match="DOCTYPE|ENTITY"):
        learn_thesis_template_from_docx(xxe_docx)

    xxe_utf16 = tmp_path / "xxe_utf16.docx"
    with zipfile.ZipFile(xxe_utf16, "w") as zf:
        zf.writestr("_rels/.rels", '<?xml version="1.0"?><!DOCTYPE rels>'.encode("utf-16"))
    with pytest.raises(SourceExtractionError, match="DOCTYPE|ENTITY"):
        validate_safe_docx_archive(xxe_utf16)

    # 5. Embedded image > 25,000,000 pixels (5100 x 5000 = 25,500,000 px 1-bit PNG is < 5 KiB)
    big_img_png = tmp_path / "huge_px.png"
    Image.new("1", (5100, 5000), 1).save(big_img_png)
    pixel_bomb_docx = tmp_path / "pixel_bomb.docx"
    with zipfile.ZipFile(valid_docx, "r") as zin, zipfile.ZipFile(pixel_bomb_docx, "w") as zout:
        for item in zin.infolist():
            zout.writestr(item, zin.read(item.filename))
        zout.writestr("word/media/image1.png", big_img_png.read_bytes())
    with pytest.raises(SourceExtractionError, match="25000000|pixel"):
        extract_sources([pixel_bomb_docx])
    with pytest.raises(SourceExtractionError, match="25000000|pixel"):
        learn_thesis_template_from_docx(pixel_bomb_docx)


def test_doc_conversion_uses_controlled_input_isolated_soffice_profile_and_clean_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify `_extract_doc` stages `input.doc`, isolates `lo_profile`, strips sensitive env vars, and validates output `.docx`."""
    weird_doc = tmp_path / "--flag-injection-name.doc"
    weird_doc.write_bytes(b"\xd0\xcf\x11\xe0legacy-doc-placeholder")

    template_docx = tmp_path / "good_template.docx"
    d = docx.Document()
    d.add_paragraph("转换后受控提取文本 75/50℃")
    d.save(template_docx)
    good_docx_bytes = template_docx.read_bytes()

    captured: dict[str, object] = {}

    def _fake_which(cmd: str) -> str | None:
        if cmd == "textutil":
            return None
        if cmd == "soffice":
            return "/usr/bin/soffice"
        return None

    def _fake_run(args, **kwargs):
        cmd_list = list(args)
        captured["cmd"] = cmd_list
        captured["env"] = dict(kwargs.get("env") or {})
        captured["cwd"] = kwargs.get("cwd")
        outdir_idx = cmd_list.index("--outdir")
        out_dir = Path(cmd_list[outdir_idx + 1])
        input_arg = Path(cmd_list[-1])
        captured["input_name"] = input_arg.name
        captured["input_exists_at_call"] = input_arg.is_file()
        (out_dir / "input.docx").write_bytes(good_docx_bytes)
        return subprocess.CompletedProcess(cmd_list, 0, stdout="ok", stderr="")

    monkeypatch.setenv("SUPER_SECRET_TOKEN", "should-never-leak")
    monkeypatch.setattr("cad_skill_core.documents.extract.shutil.which", _fake_which)
    monkeypatch.setattr("cad_skill_core.documents.extract.subprocess.run", _fake_run)

    frags = extract_sources([weird_doc])
    assert any("75/50℃" in f.text for f in frags)
    assert all(f.file == str(weird_doc.resolve()) for f in frags)

    cmd_list = captured["cmd"]
    assert isinstance(cmd_list, list)
    assert captured["input_name"] == "input.doc"
    assert captured["input_exists_at_call"] is True
    assert "--" in cmd_list
    assert cmd_list.index("--") == len(cmd_list) - 2
    assert any(str(a).startswith("-env:UserInstallation=file://") and "lo_profile" in str(a) for a in cmd_list)

    run_env = captured["env"]
    assert isinstance(run_env, dict)
    assert "SUPER_SECRET_TOKEN" not in run_env
    assert run_env["HOME"] == str(captured["cwd"])

    # Also verify an unsafe `.docx` emitted by converter is blocked by `validate_safe_docx_archive`
    def _evil_converter_run(args, **kwargs):
        cmd_list2 = list(args)
        out_dir = Path(cmd_list2[cmd_list2.index("--outdir") + 1])
        with zipfile.ZipFile(out_dir / "input.docx", "w") as zf:
            zf.writestr("word/document.xml", b'<?xml version="1.0"?><!DOCTYPE pwn><w:document/>')
        return subprocess.CompletedProcess(cmd_list2, 0, stdout="ok", stderr="")

    monkeypatch.setattr("cad_skill_core.documents.extract.subprocess.run", _evil_converter_run)
    with pytest.raises(SourceExtractionError, match="DOCTYPE"):
        extract_sources([weird_doc])
