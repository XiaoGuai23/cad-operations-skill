"""Full, streaming SHA-256 checks against an immutable image of a local asset."""
from __future__ import annotations

from dataclasses import dataclass, field
from hashlib import sha256
from pathlib import Path
from typing import BinaryIO


@dataclass(frozen=True, slots=True)
class FileImage:
    """Reuse a digest only after comparing every byte, including EOF."""

    path: Path
    data: bytes = field(repr=False)
    digest: str = field(init=False)

    def __post_init__(self) -> None:
        if type(self.data) is not bytes:
            raise TypeError("File images require immutable bytes")
        object.__setattr__(self, "digest", sha256(self.data).hexdigest())

    def current_digest(self, stream: BinaryIO) -> str:
        # If a chunk differs, hash the already matched prefix and the actual
        # remainder in this same open stream. Never reopen by filename.
        buf = memoryview(bytearray(512 * 1024))
        pos = 0
        changed = None
        while (count := stream.readinto(buf)) != 0:
            if count is None:
                raise OSError("Incomplete file read")
            chunk = buf[:count]
            if changed is None and not self.data.startswith(chunk, pos):
                changed = sha256(memoryview(self.data)[:pos])
            if changed is not None:
                changed.update(chunk)
            pos += count
        if changed is not None:
            return changed.hexdigest()
        if pos != len(self.data):
            return sha256(memoryview(self.data)[:pos]).hexdigest()
        return self.digest
