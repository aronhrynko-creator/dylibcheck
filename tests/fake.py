"""Writes tiny Mach-O files by hand, so most tests run on any system."""

import os
import plistlib
import struct

ARCHS = {"arm64": (0x0100000C, 0), "x86_64": (0x01000007, 3), "arm64e": (0x0100000C, 2),
         "x86_64h": (0x01000007, 8)}
TYPES = {"executable": 2, "dylib": 6, "bundle": 8, "object": 1}


def _text(cmd, text, extra=b""):
    raw = os.fsencode(text) + b"\0"
    head = 12 + len(extra)
    size = (head + len(raw) + 7) // 8 * 8
    return struct.pack("<III", cmd, size, head) + extra + raw.ljust(size - head, b"\0")


def thin(kind="dylib", arch="arm64", deps=(), weak=(), rpaths=(), name=None,
         minos=(13, 0), platform=1):
    dylib = struct.pack("<III", 2, 0x10000, 0x10000)
    commands = []
    if name:
        commands.append(_text(0xD, name, dylib))
    commands += [_text(0xC, dep, dylib) for dep in deps]
    commands += [_text(0x80000018, dep, dylib) for dep in weak]
    commands += [_text(0x8000001C, path) for path in rpaths]
    if minos:
        packed = minos[0] << 16 | minos[1] << 8
        commands.append(struct.pack("<IIIIII", 0x32, 24, platform, packed, packed, 0))
    body = b"".join(commands)
    cpu, sub = ARCHS[arch]
    head = struct.pack("<IIIIIIII", 0xFEEDFACF, cpu, sub, TYPES[kind], len(commands),
                       len(body), 0, 0)
    return head + body


def fat(kind="dylib", archs=("arm64", "x86_64"), **options):
    return join({arch: thin(kind, arch, **options) for arch in archs})


def join(slices):
    table, data = b"", b""
    offset = 4096
    for arch, blob in slices.items():
        cpu, sub = ARCHS[arch]
        table += struct.pack(">IIIII", cpu, sub, offset + len(data), len(blob), 12)
        data += blob.ljust((len(blob) + 4095) // 4096 * 4096, b"\0")
    return (struct.pack(">II", 0xCAFEBABE, len(slices)) + table).ljust(offset, b"\0") + data


def write(root, files):
    for name, data in files.items():
        path = os.path.join(root, name)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as handle:
            handle.write(data)


def app(root, files, name="Demo.app", minimum="13.0", executable="Demo", **info):
    """An app folder; file names are relative to Contents."""
    info["CFBundleExecutable"] = executable
    if minimum:
        info["LSMinimumSystemVersion"] = minimum
    path = os.path.join(root, name)
    write(os.path.join(path, "Contents"), dict({"Info.plist": plistlib.dumps(info)}, **files))
    return path
