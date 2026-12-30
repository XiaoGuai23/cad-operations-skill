"""Asset digests must always refer to the entire file currently on disk."""

import hashlib
import io
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from cad_skill_core._file_image import FileImage
from cad_skill_core.rendering import pdf_font_cache as fonts


@pytest.fixture(scope="module")
def data():
    return (b"0123456789" * 120000) + b"?"


@pytest.mark.parametrize("pos", [0, 524287, 524288, 524289, -1])
def test_changed_bytes_are_hashed_in_the_original_stream(data, pos):
    class ShortReads(io.BytesIO):
        def readinto(self, buf):
            return super().readinto(buf[:541])

    image = FileImage(Path("font.ttf"), data)
    changed = bytearray(data)
    changed[pos] ^= 255
    for content in [data, bytes(changed)]:
        for stream in (io.BytesIO(content), ShortReads(content)):
            assert image.current_digest(stream) == hashlib.sha256(content).hexdigest()
            assert stream.tell() == len(content)


def test_asset_size_and_incomplete_reads(data):
    image = FileImage(Path("font.ttf"), data)
    for content in (b"", data[:-1], data[:524288], data+b"x", data + data):
        assert image.current_digest(io.BytesIO(content)) == hashlib.sha256(content).hexdigest()
    with pytest.raises(TypeError):
        FileImage(Path("font.ttf"), bytearray(data))
    with pytest.raises(OSError):
        image.current_digest(SimpleNamespace(readinto=lambda buf: None))


def test_font_content_is_checked_after_registration_and_replacement(tmp_path, monkeypatch, data):
    src = tmp_path / "中文字体.ttf"
    src.write_bytes(data)
    meta = src.stat()
    monkeypatch.setattr(fonts, "_registered", None)
    fonts.remember_registered_face(SimpleNamespace(filename=str(src), _ttf_data=data))
    assert fonts._registered.data is data
    assert fonts.font_file_digest(src) == hashlib.sha256(data).hexdigest()
    other = tmp_path / "different.ttf"
    other.write_bytes(b"other")
    assert fonts.font_file_digest(other) == hashlib.sha256(b"other").hexdigest()
    src.write_bytes(data[:-1]+b"!")
    os.utime(src, ns=(meta.st_atime_ns, meta.st_mtime_ns))
    assert fonts.font_file_digest(src) == hashlib.sha256(src.read_bytes()).hexdigest()
    src.unlink()
    with pytest.raises(FileNotFoundError):
        fonts.font_file_digest(src)
