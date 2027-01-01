"""Finds the binaries and bundles below one folder, and never leaves it."""

from __future__ import annotations

import os
import plistlib
import re
import stat
from typing import Dict, List, NamedTuple, Optional, Set, Tuple

from .macho import MachOError, Slice, Version, normalize, read_macho

MAX_PLIST_BYTES = 10 * 1024 * 1024
MAX_SYMLINKS = 40


class Binary(NamedTuple):
    path: str  # absolute, without symlinks
    rel: str  # what the user sees
    slices: Tuple[Slice, ...]

    def slice_for(self, process_arch: str) -> Optional[Slice]:
        for arch in compatible(process_arch):
            for item in self.slices:
                if item.arch == arch:
                    return item
        return None

    @property
    def archs(self) -> List[str]:
        return [item.arch for item in self.slices]

    @property
    def kind(self) -> str:
        return self.slices[0].kind


def compatible(process_arch: str) -> Tuple[str, ...]:
    """Library architectures that a process can load, best first."""
    # Not the other way round: dyld rejects x86_64h code in an x86_64 process
    # under Rosetta and on older Intel Macs.
    if process_arch == "x86_64h":
        return ("x86_64h", "x86_64")
    if process_arch.startswith("arm64") and process_arch not in ("arm64", "arm64_32"):
        return (process_arch, "arm64e", "arm64")
    return (process_arch,)


class Bundle(NamedTuple):
    path: str
    rel: str
    executable: Optional[str]  # absolute path of CFBundleExecutable, if inside
    executable_name: Optional[str]
    min_macos: Optional[Version]
    min_by_arch: Dict[str, Version]


class Link(NamedTuple):
    """A symlink in a bundle that leads out of the checked folder."""

    path: str
    rel: str
    target: str


class Location(NamedTuple):
    path: str
    inside: bool
    link: bool  # True if a symlink was followed on the way


class Tree:
    """Everything dylibcheck knows about the folder it was asked to check."""

    def __init__(self, root: str, base: Optional[str] = None) -> None:
        self.root = os.path.realpath(root)
        # Names in the report are relative to this folder.
        self.base = os.path.realpath(base) if base else os.path.dirname(self.root)
        self.binaries: Dict[str, Binary] = {}
        self.bundles: Dict[str, Bundle] = {}
        self.damaged: List[Tuple[str, str]] = []
        self.unreadable: List[Tuple[str, str]] = []
        self.links: List[Link] = []
        self._cache: Dict[str, Optional[Location]] = {}
        self._walk()

    def rel(self, path: str) -> str:
        """Path as shown to the user: starts with the app or folder name."""
        if self.inside(path):
            return os.path.relpath(path, self.base)
        return path

    def _walk(self) -> None:
        pending = [self.root]
        while pending:
            folder = pending.pop()
            try:
                with os.scandir(folder) as entries:
                    items = sorted(entries, key=lambda entry: entry.name)
            except OSError as error:
                self.unreadable.append((self.rel(folder), error.strerror or "unreadable"))
                continue
            self._read_bundle(folder)
            folders = []
            for entry in items:
                if entry.is_symlink():
                    self._read_link(entry.path)
                elif entry.is_dir(follow_symlinks=False):
                    folders.append(entry.path)
                else:
                    self._read_file(entry.path)
            pending.extend(reversed(folders))

    def _read_link(self, path: str) -> None:
        # Outside a bundle such links are normal: a .dmg has one to /Applications.
        if self.enclosing_bundles(os.path.dirname(path)):
            spot = self.locate(path)
            if spot is not None and not spot.inside:
                self.links.append(Link(path, self.rel(path), spot.path))

    def _read_file(self, path: str) -> None:
        try:
            if not stat.S_ISREG(os.lstat(path).st_mode):
                return
            slices = read_macho(path)
        except MachOError as error:
            self.damaged.append((self.rel(path), str(error)))
        except OSError as error:
            self.unreadable.append((self.rel(path), error.strerror or "unreadable"))
        else:
            if slices:
                self.binaries[path] = Binary(path, self.rel(path), tuple(slices))

    def _read_bundle(self, folder: str) -> None:
        contents = os.path.join(folder, "Contents")
        plist = self.locate(os.path.join(contents, "Info.plist"))
        if plist is None and folder.lower().endswith(".app"):
            contents = folder  # flat layout used by iOS apps
            plist = self.locate(os.path.join(folder, "Info.plist"))
        if plist is None or not plist.inside:
            return
        info = _load_plist(plist.path)
        if info is None:
            self.damaged.append((self.rel(plist.path), "Info.plist cannot be read"))
            info = {}
        name = info.get("CFBundleExecutable")
        executable = None
        if isinstance(name, str) and name and "\0" not in name:
            places = [os.path.join(contents, "MacOS", name), os.path.join(contents, name)]
            for place in places:
                found = self.locate(place)
                if found is not None and found.inside and os.path.isfile(found.path):
                    executable = found.path
                    break
        else:
            name = None
        by_arch = info.get("LSMinimumSystemVersionByArchitecture")
        versions = {}
        if isinstance(by_arch, dict):
            for arch, text in by_arch.items():
                version = parse_version(text)
                if isinstance(arch, str) and version:
                    versions[arch] = version
        self.bundles[folder] = Bundle(
            path=folder,
            rel=self.rel(folder),
            executable=executable,
            executable_name=name,
            min_macos=parse_version(info.get("LSMinimumSystemVersion")),
            min_by_arch=versions,
        )

    def enclosing_bundles(self, path: str) -> List[Bundle]:
        """Bundles around a file, innermost first."""
        found = []
        while len(path) >= len(self.root):
            if path in self.bundles:
                found.append(self.bundles[path])
            if path == self.root:
                break
            path = os.path.dirname(path)
        return found

    def locate(self, path: str) -> Optional[Location]:
        """Follow a path that starts inside the root, one component at a time.

        Returns None if nothing is there. As soon as the path leaves the root
        (through ".." or a symlink) the walk stops with inside=False, so the
        rest of the disk is never looked at.
        """
        if path not in self._cache:
            self._cache[path] = self._locate(path)
        return self._cache[path]

    def _locate(self, path: str) -> Optional[Location]:
        if "\0" in path or not path.startswith("/"):
            return None
        pending = [part for part in path.split("/") if part and part != "."][::-1]
        current = "/"
        links = 0
        while pending:
            part = pending.pop()
            if part == "..":
                current = os.path.dirname(current)
                continue
            current = os.path.join(current, part)
            if not self.inside(current):
                if self._above(current):
                    continue
                return Location(os.path.join(current, *pending[::-1]), False, links > 0)
            try:
                mode = os.lstat(current).st_mode
                if stat.S_ISLNK(mode):
                    links += 1
                    if links > MAX_SYMLINKS:
                        return None
                    target = os.readlink(current)
                    current = "/" if target.startswith("/") else os.path.dirname(current)
                    parts = [p for p in target.split("/") if p and p != "."]
                    pending.extend(parts[::-1])
            except (OSError, ValueError):
                return None
        return Location(current, self.inside(current), links > 0)

    def inside(self, path: str) -> bool:
        return path == self.root or path.startswith(self.root.rstrip("/") + "/")

    def _above(self, path: str) -> bool:
        return path == "/" or self.root.startswith(path + "/")


def _load_plist(path: str) -> Optional[dict]:
    try:
        flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOFOLLOW", 0)
        with os.fdopen(os.open(path, flags), "rb") as handle:
            if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
                return None
            data = handle.read(MAX_PLIST_BYTES + 1)
        if len(data) > MAX_PLIST_BYTES:
            return None
        info = plistlib.loads(data)
    except Exception:  # plistlib raises many different types on hostile input
        return None
    return info if isinstance(info, dict) else None


def parse_version(text: object) -> Optional[Version]:
    if not isinstance(text, str):
        return None
    match = re.match(r"\s*([0-9]{1,4})(?:\.([0-9]{1,4}))?(?:\.([0-9]{1,4}))?\s*$", text)
    if not match:
        return None
    major, minor, patch = (int(part or 0) for part in match.groups())
    return normalize((major, minor, patch))


def format_version(version: Version) -> str:
    return "%d.%d.%d" % version if version[2] else "%d.%d" % version[:2]


def archs_of(binaries: "List[Binary]") -> Set[str]:
    return {arch for binary in binaries for arch in binary.archs}
