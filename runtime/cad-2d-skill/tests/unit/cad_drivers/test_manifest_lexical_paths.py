"""A shared spelling of a filename is never a shared filesystem result."""
from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path

from cad_skill_core.cad_drivers import delivery_evidence as evidence


def resolve(base, name="计划.pdf"):
    return evidence._resolve_contained_merkle_artifact(name, base, expected_suffix=".pdf")


def test_lexical_paths_are_case_sensitive_even_on_windows(tmp_path):
    for root in ("Project", "project", "Project"):
        for leaf in ("Part.dxf", "PART.DXF", "Part.dxf"):
            base = tmp_path / root
            assert str(evidence._manifest_parent(base / leaf)) == str(base)
            assert str(evidence._manifest_sibling(str(base), leaf)) == str(base / leaf)


def test_manifest_path_lookup_rechecks_replaced_ancestors_and_file(tmp_path):
    root = tmp_path / "目录"
    root.mkdir()
    path = root / "计划.pdf"
    path.write_bytes(b"first")
    assert resolve(root) == (path, None)
    root.rename(tmp_path / "old")
    root.mkdir()
    assert resolve(root) == (None, "artifact_missing")
    path.mkdir()
    assert resolve(root) == (None, "artifact_missing")
    path.rmdir()
    path.write_bytes(b"second")
    assert resolve(root) == (path, None)


def test_path_hits_still_check_directory_and_file_each_time(tmp_path, monkeypatch):
    path = tmp_path / "计划.pdf"
    path.write_bytes(b"payload")
    seen = []
    directory = evidence._ordinary_manifest_directory
    file = evidence._ordinary_manifest_file

    def check_directory(base):
        seen.append(("base", base))
        return directory(base)

    def check_file(artifact):
        seen.append(("file", artifact))
        return file(artifact)

    monkeypatch.setattr(evidence, "_ordinary_manifest_directory", check_directory)
    monkeypatch.setattr(evidence, "_ordinary_manifest_file", check_file)
    for _ in range(3):
        assert resolve(tmp_path) == (path, None)
    assert seen == [("base", tmp_path), ("file", path)] * 3


def test_parallel_manifests_keep_their_own_base_and_reject_escapes(tmp_path):
    bases = [tmp_path / str(i) for i in range(9)]
    for base in bases:
        base.mkdir()
        (base / "计划.pdf").write_bytes(base.name.encode())

    def lookup(base):
        resolved, error = resolve(base)
        assert error is None and resolved == base / "计划.pdf"
        assert resolved.read_bytes() == base.name.encode()
        for bad in ("../计划.pdf", "bad\x00.pdf", "..\\计划.pdf", "C:\\outside\\计划.pdf"):
            assert resolve(base, bad)[0] is None

    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(lookup, bases * 3))


def test_replaced_by_link_after_hit(monkeypatch, tmp_path):
    root = tmp_path / "base"
    root.mkdir()
    path = root / "计划.pdf"
    path.write_bytes(b"initial")
    assert resolve(root) == (path, None)
    original = Path.is_symlink
    monkeypatch.setattr(evidence, "_ordinary_manifest_file", lambda p: False)
    monkeypatch.setattr(Path, "is_symlink", lambda p: p == path or original(p))
    assert resolve(root) == (None, "symlink_forbidden")


def test_real_external_link_after_hit(tmp_path):
    root = tmp_path / "base"
    root.mkdir()
    path = root / "计划.pdf"
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / path.name).write_bytes(b"outside")
    path.write_bytes(b"initial")
    assert resolve(root) == (path, None)
    root.rename(tmp_path / "old")
    if os.name == "nt":
        import _winapi

        _winapi.CreateJunction(str(outside), str(root))
    else:
        root.symlink_to(outside, target_is_directory=True)
    assert path.samefile(outside / path.name)
    resolved, error = resolve(root)
    assert resolved is None and error in ("path_outside_base_dir", "symlink_forbidden")
