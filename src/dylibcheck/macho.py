"""A small, read-only Mach-O parser.

It reads headers and load commands only. Nothing is executed or loaded, and no
external tool sees the (possibly hostile) file. Every offset and size in the
file is treated as untrusted.
"""

from __future__ import annotations

import os
import stat
import struct
from typing import List, NamedTuple, Optional, Tuple

MAX_LOAD_COMMAND_BYTES = 16 * 1024 * 1024
MAX_FAT_SLICES = 30  # a Java .class file shares the magic; its "count" is >= 45

MH_EXECUTE, MH_DYLIB, MH_BUNDLE = 2, 6, 8
KINDS = {MH_EXECUTE: "executable", MH_DYLIB: "dylib", MH_BUNDLE: "bundle"}

PLATFORM_MACOS, PLATFORM_CATALYST = 1, 6

_LC_LOAD_DYLIB = 0xC
_LC_ID_DYLIB = 0xD
_LC_LOAD_WEAK_DYLIB = 0x80000018
_LC_RPATH = 0x8000001C
_LC_REEXPORT_DYLIB = 0x8000001F
_LC_LAZY_LOAD_DYLIB = 0x20
_LC_LOAD_UPWARD_DYLIB = 0x80000023
_LC_VERSION_MIN_MACOSX = 0x24
_LC_BUILD_VERSION = 0x32
# Old "lazy" and new "delay-init" links are counted as required: today's dyld does
# not start a program without such a library either.
_LOADS = {
    _LC_LOAD_DYLIB,
    _LC_LOAD_WEAK_DYLIB,
    _LC_REEXPORT_DYLIB,
    _LC_LAZY_LOAD_DYLIB,
    _LC_LOAD_UPWARD_DYLIB,
}
# Newer linkers can store "weak" as a flag inside a plain LC_LOAD_DYLIB.
_DYLIB_USE_MARKER = 0x1A741800
_DYLIB_USE_WEAK = 0x1

_CPU_X86, _CPU_X86_64 = 7, 0x01000007
_CPU_ARM, _CPU_ARM64, _CPU_ARM64_32 = 12, 0x0100000C, 0x0200000C
_CPU_PPC, _CPU_PPC64 = 18, 0x01000012

Version = Tuple[int, int, int]


class MachOError(Exception):
    """The file claims to be Mach-O but its structure is broken."""


class Dependency(NamedTuple):
    name: str
    weak: bool


class Slice(NamedTuple):
    arch: str
    kind: str
    dependencies: Tuple[Dependency, ...]
    rpaths: Tuple[str, ...]
    install_name: Optional[str]
    min_macos: Optional[Version]
    macos: bool  # False for Mac Catalyst, iOS and other platforms


def arch_name(cputype: int, cpusubtype: int) -> str:
    sub = cpusubtype & 0x00FFFFFF
    if cputype == _CPU_X86_64:
        return "x86_64h" if sub == 8 else "x86_64"
    if cputype == _CPU_ARM64:
        names = {0: "arm64", 1: "arm64", 2: "arm64e", 12: "arm64e.x1"}
        return names.get(sub, "arm64.%d" % sub)
    return {
        _CPU_X86: "i386",
        _CPU_ARM: "arm",
        _CPU_ARM64_32: "arm64_32",
        _CPU_PPC: "ppc",
        _CPU_PPC64: "ppc64",
    }.get(cputype, "cpu-%#x" % cputype)


def read_macho(path: str) -> Optional[List[Slice]]:
    """Return the loadable slices, or None if this is not loadable Mach-O.

    Object files, dSYMs and static archives are not loadable, so they give None.
    Raises MachOError for broken files and OSError for unreadable ones.
    """
    # O_NONBLOCK: never hang on a FIFO. O_NOFOLLOW: never leave via a symlink.
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    fd = os.open(path, flags | getattr(os, "O_CLOEXEC", 0))
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            return None
        return _read(fd, info.st_size)
    finally:
        os.close(fd)


def _pread(fd: int, size: int, offset: int) -> bytes:
    data = b""
    while len(data) < size:
        chunk = os.pread(fd, size - len(data), offset + len(data))
        if not chunk:
            raise MachOError("file is truncated")
        data += chunk
    return data


def _read(fd: int, size: int) -> Optional[List[Slice]]:
    if size < 28:
        return None
    magic = _pread(fd, 8, 0)
    if magic[:4] in (b"\xca\xfe\xba\xbe", b"\xca\xfe\xba\xbf"):
        count = struct.unpack(">I", magic[4:])[0]
        if not 0 < count <= MAX_FAT_SLICES:
            return None
        wide = magic[3] == 0xBF
        entry = struct.Struct(">IIQQII" if wide else ">IIIII")
        table = _pread(fd, entry.size * count, 8)
        slices = []
        for index in range(count):
            fields = entry.unpack_from(table, index * entry.size)
            offset, length = fields[2], fields[3]
            if offset + length > size:
                raise MachOError("an architecture slice points past the end of the file")
            parsed = _read_thin(fd, offset, length)
            if parsed is not None:
                slices.append(parsed)
        return slices or None
    parsed = _read_thin(fd, 0, size)
    return None if parsed is None else [parsed]


def _read_thin(fd: int, base: int, length: int) -> Optional[Slice]:
    if length < 28:
        raise MachOError("an architecture slice is too small")
    header = _pread(fd, 28, base)
    try:
        endian, wide = {
            b"\xcf\xfa\xed\xfe": ("<", True),
            b"\xce\xfa\xed\xfe": ("<", False),
            b"\xfe\xed\xfa\xcf": (">", True),
            b"\xfe\xed\xfa\xce": (">", False),
        }[header[:4]]
    except KeyError:
        return None  # data, or a static archive inside a universal file
    cputype, subtype, filetype, ncmds, sizeofcmds = struct.unpack(
        endian + "IIIII", header[4:24]
    )
    if filetype not in KINDS:
        return None
    start = 32 if wide else 28
    if sizeofcmds > MAX_LOAD_COMMAND_BYTES or start + sizeofcmds > length:
        raise MachOError("load commands do not fit in the file")
    data = _pread(fd, sizeofcmds, base + start)
    arch = arch_name(cputype, subtype)
    return _commands(data, ncmds, endian, arch, KINDS[filetype])


def _commands(data: bytes, ncmds: int, endian: str, arch: str, kind: str) -> Slice:
    u32 = struct.Struct(endian + "I")
    pair = struct.Struct(endian + "II")
    deps: List[Dependency] = []
    rpaths: List[str] = []
    install_name = None
    platforms = {}
    pos = 0
    for _ in range(ncmds):
        if pos + 8 > len(data):
            raise MachOError("load commands are truncated")
        cmd, cmdsize = pair.unpack_from(data, pos)
        if cmdsize < 8 or pos + cmdsize > len(data):
            raise MachOError("a load command has an impossible size")
        body = data[pos : pos + cmdsize]
        pos += cmdsize
        if cmd in _LOADS:
            weak = cmd == _LC_LOAD_WEAK_DYLIB
            if (
                cmd == _LC_LOAD_DYLIB
                and len(body) >= 28
                and u32.unpack_from(body, 12)[0] == _DYLIB_USE_MARKER
                and u32.unpack_from(body, 8)[0] == 28
            ):
                weak = bool(u32.unpack_from(body, 24)[0] & _DYLIB_USE_WEAK)
            deps.append(Dependency(_string(body, u32), weak))
        elif cmd == _LC_ID_DYLIB:
            install_name = _string(body, u32)
        elif cmd == _LC_RPATH:
            rpaths.append(_string(body, u32))
        elif cmd == _LC_VERSION_MIN_MACOSX:
            if cmdsize != 16:
                raise MachOError("LC_VERSION_MIN_MACOSX has a wrong size")
            platforms[PLATFORM_MACOS] = _version(u32.unpack_from(body, 8)[0])
        elif cmd == _LC_BUILD_VERSION:
            # dyld refuses the whole file if the list of tools does not fit exactly.
            if cmdsize < 24 or cmdsize != 24 + 8 * u32.unpack_from(body, 20)[0]:
                raise MachOError("LC_BUILD_VERSION has a wrong size")
            platform, minos = pair.unpack_from(body, 8)
            platforms[platform] = _version(minos)
    return Slice(
        arch=arch,
        kind=kind,
        dependencies=tuple(deps),
        rpaths=tuple(rpaths),
        install_name=install_name,
        min_macos=platforms.get(PLATFORM_MACOS),
        macos=not platforms or PLATFORM_MACOS in platforms,
    )


def _string(body: bytes, u32: struct.Struct) -> str:
    if len(body) < 12:
        raise MachOError("a load command is too short")
    offset = u32.unpack_from(body, 8)[0]
    if offset < 12 or offset >= len(body):
        raise MachOError("a load command has a bad string offset")
    return os.fsdecode(body[offset:].split(b"\0", 1)[0])


def _version(packed: int) -> Version:
    return normalize((packed >> 16, (packed >> 8) & 0xFF, packed & 0xFF))


def normalize(version: Version) -> Version:
    """10.16 is how old SDKs spelled 11.0, and 16 is how some spelled 26."""
    if version[:2] == (10, 16):
        return (11, 0, 0)
    if version[0] == 16:
        return (26,) + version[1:]
    return version
