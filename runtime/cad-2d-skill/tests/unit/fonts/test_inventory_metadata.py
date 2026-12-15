from __future__ import annotations

from cad_skill_core.fonts import inventory


def test_recursive_font_order_and_fresh_metadata_after_replacement(tmp_path, monkeypatch):
    monkeypatch.setattr(inventory, "_FONT_FACE_CACHE", {})
    primary = tmp_path / "primary"
    nested = primary / "Beta"
    nested.mkdir(parents=True)
    secondary = tmp_path / "secondary"
    secondary.mkdir()
    first = nested / "Shared.SHX"
    for path in (primary / "gamma.shx", first, primary / "alpha.shx", secondary / "shared.shx"):
        path.write_bytes(b"one")
    (primary / "ignored.txt").write_bytes(b"not a font")
    (primary / "broken.TTF").write_bytes(b"broken")
    roots = (tmp_path / "missing", primary, secondary)
    result = inventory.discover_fonts(roots)
    assert result.names == ("alpha", "Shared", "gamma")
    assert result.find("shared").path == first
    initial_key = (str(first.resolve()), first.stat().st_size, first.stat().st_mtime_ns)
    assert initial_key in inventory._FONT_FACE_CACHE
    first.write_bytes(b"replaced")
    refreshed = inventory.discover_fonts(roots)
    assert refreshed.find("shared") is not result.find("shared")
    assert refreshed.find("alpha") is result.find("alpha")
    assert refreshed.names == result.names
