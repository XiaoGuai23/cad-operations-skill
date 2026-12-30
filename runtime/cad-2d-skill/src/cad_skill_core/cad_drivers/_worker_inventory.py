"""Short-lived Windows change notifications for a private DWG availability query.

This module has no access to drawing paths. The only caller is the embedded
runtime checking its own ACadSharp files when a manifest omits the DWG.
A read/handle oplock is shared, with read, write and delete sharing enabled.
A break on ANY member or its directory immediately invalidates the observation.
Execution, conversion, signature verification and user data never use it.

https://learn.microsoft.com/windows/win32/api/winioctl/ni-winioctl-fsctl_request_oplock
"""
from __future__ import annotations

import atexit
import ctypes as c
from ctypes import wintypes as w
import hashlib
import os
from pathlib import Path
import stat
from threading import Lock, Thread
from time import monotonic

if os.name == "nt":
    import _winapi as win


class _Overlapped(c.Structure):
    _fields_ = [("internal", c.c_size_t), ("high", c.c_size_t),
                ("offset", c.c_uint64), ("event", w.HANDLE)]


def _bind(name, result, *args):
    fn = getattr(_kernel, name)
    fn.argtypes, fn.restype = args, result
    return fn


if os.name == "nt":
    _kernel = c.WinDLL("kernel32", use_last_error=True)
    _event = _bind("CreateEventW", w.HANDLE, w.LPVOID, w.BOOL, w.BOOL, w.LPCWSTR)
    _signal = _bind("SetEvent", w.BOOL, w.HANDLE)
    _drive = _bind("GetDriveTypeW", w.UINT, w.LPCWSTR)
    _info = _bind("GetFileInformationByHandleEx", w.BOOL, w.HANDLE, c.c_int, w.LPVOID, w.DWORD)
    _control = _bind("DeviceIoControl", w.BOOL, w.HANDLE, w.DWORD, w.LPVOID, w.DWORD,
                     w.LPVOID, w.DWORD, w.LPDWORD, c.POINTER(_Overlapped))
    _cancel = _bind("CancelIoEx", w.BOOL, w.HANDLE, c.POINTER(_Overlapped))
    _result = _bind("GetOverlappedResult", w.BOOL, w.HANDLE, c.POINTER(_Overlapped), w.LPDWORD, w.BOOL)

_WINDOW_MS = 125
_PENDING = 997
_TIMEOUT = 258
_FILE_ID_INFO, _FILE_ATTRIBUTE_TAG_INFO = 18, 9
_REQUEST_OPLOCK = 0x90240
_OVERLAPPED_NO_FOLLOW = 0x40000000 | 0x00200000
_DIRECTORY = 0x02000000
_READ_HANDLE = 1 | 2


def _new_event():
    handle = _event(None, True, False, None)
    if not handle:
        raise c.WinError(c.get_last_error())
    return handle


def _directory_key(prefixes):
    for path in prefixes:
        m = os.lstat(path)
        if not stat.S_ISDIR(m.st_mode) or m.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise ValueError("Redirected worker directory")
    if not m.st_ino:
        raise ValueError("No reliable directory identity")
    return m.st_dev, m.st_ino


def _match(handle, key, directory):
    identity, tags = (c.c_uint64 * 3)(), (w.DWORD * 2)()
    if not (_info(handle, _FILE_ID_INFO, identity, c.sizeof(identity)) and
            _info(handle, _FILE_ATTRIBUTE_TAG_INFO, tags, c.sizeof(tags))):
        raise c.WinError(c.get_last_error())
    if (not key[1] or (identity[0], identity[1] | identity[2] << 64) != key
            or tags[0] & stat.FILE_ATTRIBUTE_REPARSE_POINT
            or bool(tags[0] & stat.FILE_ATTRIBUTE_DIRECTORY) != directory):
        raise ValueError("Worker identity changed")


class _Read:
    """Keep each pending operation and its buffers alive until I/O completes."""

    def __init__(self, path, key, *, directory=False):
        self.call = _Overlapped()
        self.request = (w.DWORD * 3)(1 | (12 << 16), _READ_HANDLE, 1)  # version, size, level, REQUEST
        self.response = (w.DWORD * 6)()
        flags = _OVERLAPPED_NO_FOLLOW | (_DIRECTORY if directory else 0)
        self.handle = win.CreateFile(str(path), 0x80000000, 7, 0, 3, flags, 0)
        try:
            self.call.event = _new_event()
            _match(self.handle, key, directory)
            if _control(self.handle, _REQUEST_OPLOCK, self.request, c.sizeof(self.request),
                        self.response, c.sizeof(self.response), None, c.byref(self.call)
                        ) or c.get_last_error() != _PENDING:
                raise OSError("Read notifications unavailable")
        except BaseException:
            win.CloseHandle(self.handle)
            if self.call.event:
                win.CloseHandle(self.call.event)
            raise

    def verify(self, size, expected):
        # Read from the very handle being observed, never a second path lookup.
        op, error = win.ReadFile(self.handle, size + 1, True)
        if error not in (0, _PENDING) or op.GetOverlappedResult(True) != (size, 0):
            raise OSError("Incomplete worker read")
        if hashlib.sha256(op.getbuffer()).hexdigest() != expected:
            raise ValueError("Worker mismatch")

    def close(self):
        if win.WaitForSingleObject(self.call.event, 0) == _TIMEOUT:
            _cancel(self.handle, c.byref(self.call))
            _result(self.handle, c.byref(self.call), c.byref(w.DWORD()), True)
        win.CloseHandle(self.handle)
        win.CloseHandle(self.call.event)


class _Observation:
    def __init__(self, folder, expected):
        if len(folder.drive) != 2 or _drive(folder.anchor) != 3:  # local fixed volume
            raise OSError("Unsupported volume")
        self.folder, self.expected = folder, expected.copy()
        self.prefixes = tuple(map(str, (*reversed(folder.parents), folder)))
        self.identity = _directory_key(self.prefixes)
        self.lock, self.closed, self.reads = Lock(), False, []
        self.until = monotonic() + _WINDOW_MS / 1000
        self.threads = []
        try:
            self._watch(_Read(folder, self.identity, directory=True))
            if set(os.listdir(folder)) != self.expected.keys():
                raise ValueError("Unexpected worker files")
            for name, digest in self.expected.items():
                path = folder / name
                m = os.lstat(path)
                if not stat.S_ISREG(m.st_mode) or not 0 < m.st_size <= 2 * 1024 * 1024:
                    raise ValueError("Invalid worker member")
                self._watch(_Read(path, (m.st_dev, m.st_ino)), m.st_size, digest)
            self.events = [read.call.event for read in self.reads]
        except BaseException:
            self.finish()
            raise

    def _watch(self, read, size=0, digest=None):
        # Folder moves can notify children one at a time and wait for each
        # response. A single synchronous cancellation loop can deadlock inside
        # the filesystem, so allow every handle to respond independently.
        try:
            read.stop = _new_event()
            if digest is not None:
                read.verify(size, digest)
            thread = Thread(target=self._release, args=(read,), name="cad-worker-inventory", daemon=True)
            thread.start()
        except BaseException:
            read.close()
            if getattr(read, "stop", None):
                win.CloseHandle(read.stop)
            raise
        self.reads.append(read)
        self.threads.append(thread)

    def live(self):
        if self.closed or monotonic() >= self.until or self.identity != _directory_key(self.prefixes):
            return False
        with self.lock:
            return (not self.closed and win.WaitForMultipleObjects(self.events, False, 0) == _TIMEOUT
                    and monotonic() < self.until)

    def _release(self, read):
        try:
            remaining = max(0, int(1000 * (self.until - monotonic())))
            win.WaitForMultipleObjects([read.call.event, read.stop], False, remaining)
        finally:
            with self.lock:
                self.closed = True
                win.CloseHandle(read.stop)
                read.stop = None
            read.close()

    def finish(self):
        with self.lock:
            self.closed = True
            for read in self.reads:
                if read.stop:
                    _signal(read.stop)
        until = monotonic() + 0.5
        for thread in self.threads:
            thread.join(timeout=max(0, until - monotonic()))


_guard = Lock()
_active: _Observation | None = None


def observe(folder: Path, expected: dict[str, str]) -> bool:
    """False or an exception means the caller must perform ordinary checks."""
    global _active
    if not _guard.acquire(blocking=False):
        return False
    try:
        if _active is not None:
            if _active.folder == folder and _active.expected == expected and _active.live():
                return True
            _active.finish()
            if any(t.is_alive() for t in _active.threads):
                return False
            _active = None
        _active = _Observation(folder, expected)
        return _active.live()
    finally:
        _guard.release()


def shutdown():
    global _active
    with _guard:
        if _active is not None:
            _active.finish()
            _active = None


atexit.register(shutdown)
