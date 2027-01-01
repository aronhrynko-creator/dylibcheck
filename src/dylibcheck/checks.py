"""Decides what would go wrong on another Mac.

The library lookup follows what dyld does: a breadth-first load from each
executable, run paths inherited from the whole loader chain, and a library that
is already loaded satisfies a later request for the same install name.
"""

from __future__ import annotations

import fnmatch
import os
import posixpath
import re
import shlex
from collections import OrderedDict, deque
from typing import Dict, Iterable, List, NamedTuple, Optional, Sequence, Set, Tuple

from .macho import Slice, Version
from .system import THIS_MAC, clean, is_system, system_has, this_mac_has
from .tree import Binary, Bundle, Tree, archs_of, format_version

# Problems that decide whether a library can be loaded.
LINK_CODES = {
    "external-library", "missing-library", "missing-arch", "relative-path",
    "no-system-library", "load-order", "fixed-location",
}

ERROR, WARNING, NOTE = "error", "warning", "note"
SEVERITIES = (ERROR, WARNING, NOTE)

ORIGINS = (
    ("/opt/homebrew/", "Homebrew"),
    ("/usr/local/", "/usr/local, where Homebrew lives on Intel Macs"),
    ("/opt/local/", "MacPorts"),
    ("/nix/store/", "Nix"),
    ("/sw/", "Fink"),
    ("/Library/Developer/", "Xcode"),
    ("/Library/Frameworks/", "a framework installed separately on the build Mac"),
    ("/Applications/", "another installed app"),
    ("/Users/", "a user folder on the build Mac"),
    ("/private/", "a temporary folder on the build Mac"),
    ("/tmp/", "a temporary folder on the build Mac"),
    ("/var/folders/", "a temporary folder on the build Mac"),
    ("/Volumes/", "another disk on the build Mac"),
)

# A link there is an accident even if it is weak.
BUILD_PREFIXES = (
    "/opt/homebrew/", "/usr/local/", "/opt/local/", "/nix/store/", "/sw/",
    "/Users/", "/private/", "/tmp/", "/var/folders/", "/Volumes/",
)

# Symlinks to these places work on every Mac.
ALWAYS_THERE = ("/System/", "/usr/", "/bin/", "/sbin/", "/Library/Apple/", "/etc/",
                "/private/etc/", "/dev/")
_CODE_NAME = re.compile(
    r"\.(dylib|so|node|bundle|framework|plugin|appex|xpc|app)$|/(MacOS|Frameworks|PlugIns)(/[^/]+)?$"
)

_ARCH_WORD = re.compile(r"(?i)x86[_-]64|arm64e?|aarch64|amd64|x64|intel|silicon")


class Finding(NamedTuple):
    severity: str
    code: str
    title: str
    file: str
    archs: Tuple[str, ...]
    dependency: Optional[str]
    chain: Tuple[str, ...]
    detail: str
    fix: str


class Report(NamedTuple):
    findings: List[Finding]
    ignored: int
    binaries: int
    archs: List[str]
    min_macos: Optional[str]


class Image(NamedTuple):
    binary: Binary
    part: Slice
    folders: Tuple[str, ...]  # what @loader_path may mean for this image
    rpaths: Tuple[str, ...]  # expanded, own ones first, then the loaders'
    chain: Tuple[str, ...]


class Host(NamedTuple):
    """A program that is running and may open plug-ins."""

    images: Tuple[Image, ...]
    folders: Tuple[str, ...]  # what @executable_path means

    def callers(self) -> List[Tuple[str, ...]]:
        """Run paths a plug-in may inherit: from the program itself or from any one
        library that it has loaded, whichever opens the plug-in."""
        return list(OrderedDict.fromkeys(image.rpaths for image in self.images)) or [()]


class Lookup(NamedTuple):
    state: str  # system, no-system, found, wrong-arch, outside, missing, relative
    path: str = ""
    alias: str = ""
    rpath: str = ""
    why: str = ""  # for "outside": how a relative path managed to leave


def origin(path: str) -> str:
    for prefix, name in ORIGINS:
        if path.startswith(prefix):
            return name
    return "a folder that exists only on the build Mac"


class Unit:
    """One app (or the loose files of a folder) that runs on its own."""

    def __init__(self, tree: Tree, bundle: Optional[Bundle], binaries: List[Binary]):
        self.tree = tree
        self.bundle = bundle
        self.binaries = binaries
        self.main = None
        if bundle is not None and bundle.executable:
            self.main = tree.binaries.get(bundle.executable)
        self.executables = [b for b in binaries if b.kind == "executable"]
        if self.main in self.executables:
            self.executables.remove(self.main)
            self.executables.insert(0, self.main)
        else:
            self.main = None
        if self.main:
            self.archs = list(self.main.archs)
        else:
            self.archs = sorted(archs_of(self.executables or binaries))


class Checker:
    def __init__(
        self,
        tree: Tree,
        min_macos: Optional[Version] = None,
        require_archs: Sequence[str] = (),
        ignore: Sequence[str] = (),
    ) -> None:
        self.tree = tree
        self.min_macos = min_macos
        self.require_archs = tuple(require_archs)
        self.ignore = tuple(ignore)
        self.found: "OrderedDict[tuple, Finding]" = OrderedDict()
        self.linked: Set[str] = set()  # outside symlinks that a library link uses

    # ---- entry point -------------------------------------------------------

    def run(self) -> Report:
        units = self._units()
        for unit in units:
            self._check_bundle(unit)
            self._check_required_archs(unit)
            self._check_unit(unit)
        self._check_links()
        for rel, reason in self.tree.damaged:
            self._add(
                WARNING, "damaged-file", "Damaged file", rel, (), None, (rel,),
                "%s. Its libraries could not be checked." % reason.capitalize(),
                "Rebuild or re-copy the file.",
            )
        for rel, reason in self.tree.unreadable:
            self._add(
                WARNING, "unreadable", "Could not be read", rel, (), None, (rel,),
                "%s, so this part was not checked." % reason,
                "Check the permissions and run dylibcheck again.",
            )
        order = {name: index for index, name in enumerate(SEVERITIES)}
        findings = sorted(
            self.found.values(), key=lambda f: (order[f.severity], f.code, f.title)
        )
        kept = [item for item in findings if not self._ignored(item)]
        apps = [unit for unit in units if unit.bundle is not None] or units
        archs = sorted({arch for unit in apps for arch in unit.archs})
        declared = None
        if len(apps) == 1:
            unit = apps[0]
            versions = [self._promise(unit, unit.main, arch) for arch in unit.archs]
            known = sorted({version for version in versions if version})
            declared = " / ".join(format_version(version) for version in known) or None
        return Report(
            kept, len(findings) - len(kept), len(self.tree.binaries), archs, declared
        )

    def _units(self) -> List[Unit]:
        groups: "OrderedDict[str, List[Binary]]" = OrderedDict()
        for path in self.tree.bundles:
            outer = self.tree.enclosing_bundles(path)[-1].path
            groups.setdefault(outer, [])
        for path, binary in self.tree.binaries.items():
            around = self.tree.enclosing_bundles(path)
            groups.setdefault(around[-1].path if around else "", []).append(binary)
        return [
            Unit(self.tree, self.tree.bundles.get(path), binaries)
            for path, binaries in groups.items()
        ]

    def _ignored(self, item: Finding) -> bool:
        names = [item.file] + ([item.dependency] if item.dependency else [])
        return any(
            fnmatch.fnmatchcase(name, pattern) for name in names for pattern in self.ignore
        )

    def _add(
        self,
        severity: str,
        code: str,
        title: str,
        file: str,
        archs: Sequence[str],
        dependency: Optional[str],
        chain: Tuple[str, ...],
        detail: str,
        fix: str,
        same: object = None,
    ) -> None:
        """Merge the same problem seen from several architectures or executables."""
        self._merge(
            (code, file, dependency, same or title),
            Finding(severity, code, title, file, tuple(archs), dependency, chain, detail, fix),
        )

    def _merge(self, key: tuple, new: Finding) -> None:
        old = self.found.get(key)
        if old is not None:
            archs = tuple(sorted(set(old.archs) | set(new.archs)))
            keep = SEVERITIES.index(old.severity) <= SEVERITIES.index(new.severity)
            new = (old if keep else new)._replace(archs=archs)
        self.found[key] = new

    # ---- whole-bundle checks -------------------------------------------------

    def _check_bundle(self, unit: Unit) -> None:
        bundle = unit.bundle
        if bundle is None or not bundle.path.lower().endswith(".app"):
            return
        if bundle.executable_name and not bundle.executable:
            self._add(
                ERROR, "missing-executable", "The app has no main executable", bundle.rel,
                (), None, (bundle.rel,),
                "Info.plist names %r, but there is no such file in the app."
                % bundle.executable_name,
                "Check CFBundleExecutable and the build step that copies the executable.",
            )
        if bundle.min_macos is None and not bundle.min_by_arch and unit.main:
            self._add(
                NOTE, "no-minimum", "Info.plist has no LSMinimumSystemVersion", bundle.rel,
                (), None, (bundle.rel,),
                "On an older Mac the app crashes instead of explaining that macOS is too "
                "old. The version of the main executable is used for the checks.",
                "Add LSMinimumSystemVersion to Info.plist.",
            )
        for arch in unit.archs if self.min_macos else ():
            plist = _at_least_first(_declared(bundle, arch), arch)
            option = _at_least_first(self.min_macos, arch)
            if plist is None or plist == option:
                continue
            newer = plist > option
            self._add(
                ERROR if newer else WARNING, "min-macos",
                "Info.plist and --min-macos do not agree", bundle.rel, (arch,), None, (bundle.rel,),
                "Info.plist allows macOS %s or later, but --min-macos is %s. %s"
                % (
                    format_version(plist),
                    format_version(option),
                    "Older Macs that you support cannot open the app."
                    if newer
                    else "Older Macs can still open the app, so they are checked too.",
                ),
                "Make LSMinimumSystemVersion in Info.plist and --min-macos the same.",
                same=plist,
            )

    def _check_links(self) -> None:
        for link in self.tree.links:
            target = clean(link.target)
            if target.startswith(ALWAYS_THERE) and not target.startswith("/usr/local/"):
                continue
            if link.path in self.linked:
                continue  # already reported together with the library that needs it
            shown = target if link.target.startswith("/") and not self._near(target) else "a folder above the app"
            self._add(
                ERROR if _CODE_NAME.search(link.path) else WARNING,
                "outside-symlink", "Symlink leads out of the app: %s" % shown,
                link.rel, (), None, (link.rel,),
                "On another Mac there is nothing at that place, so this part of the app is "
                "missing. It was not checked.",
                "Copy the real file or folder into the app instead of the symlink.",
            )

    def _near(self, target: str) -> bool:
        """Is it next to the checked app? Then the full path says nothing useful."""
        return target == self.tree.base or target.startswith(self.tree.base.rstrip("/") + "/")

    def _check_required_archs(self, unit: Unit) -> None:
        for binary in [unit.main] if unit.main else unit.executables:
            for arch in self.require_archs:
                if binary.slice_for(arch) is None:
                    self._add(
                        ERROR, "missing-arch", "Required architecture is missing: %s" % arch,
                        binary.rel, (arch,), None, (binary.rel,),
                        "The executable contains only %s." % ", ".join(binary.archs),
                        "Build for %s as well and join the results with lipo -create." % arch,
                    )

    # ---- loading ---------------------------------------------------------------

    def _check_unit(self, unit: Unit) -> None:
        hosts: Dict[str, List[Host]] = {}
        started: Set[str] = set()
        for binary in unit.executables:
            archs = [a for a in binary.archs if a in unit.archs] or binary.archs
            for arch in archs:
                images = self._load(unit, binary, arch)
                folders = (os.path.dirname(binary.path),)
                hosts.setdefault(arch, []).append(Host(tuple(images), folders))
                started.update(image.binary.path for image in images)
            if binary is not unit.main:
                self._check_optional_arch(unit, binary, "helper program")
        self._check_plugins(unit, hosts, started)

    def _load(self, unit: Unit, binary: Binary, arch: str) -> List[Image]:
        """Everything dyld would load before the executable's main() runs."""
        part = binary.slice_for(arch)
        assert part is not None
        folders = (os.path.dirname(binary.path),)
        promise = self._promise(unit, binary, arch)
        first = Image(
            binary, part, folders, self._rpaths(part, folders, folders), (binary.rel,)
        )
        return self._walk(unit, [first], arch, folders, promise, plugin=False, known={})

    def _check_plugins(
        self, unit: Unit, hosts: Dict[str, List[Host]], started: Set[str]
    ) -> None:
        """Libraries nothing links to: the app opens them later, by itself."""
        rest = [b for b in unit.binaries if b.path not in started and b.kind != "executable"]
        linked = {
            posixpath.basename(dep.name)
            for binary in rest
            for part in binary.slices
            for dep in part.dependencies
            if posixpath.basename(dep.name) != posixpath.basename(part.install_name or "")
        }
        # Start from the files nobody in the group links to, to get useful chains.
        rest.sort(key=lambda b: (b.kind != "bundle", os.path.basename(b.path) in linked))
        for arch in unit.archs:
            seen: Set[str] = set()
            for binary in rest:
                if binary.slice_for(arch) is not None and binary.path not in seen:
                    seen |= self._check_plugin(unit, binary, arch, hosts.get(arch, []))
        for binary in rest:
            self._check_optional_arch(unit, binary, "plug-in or library")

    def _check_plugin(self, unit: Unit, binary: Binary, arch: str, hosts: List[Host]) -> Set[str]:
        """Which program opens a plug-in is unknown, so one that can is enough.

        But it has to load completely there: run paths and libraries of two
        different programs, or of two different callers, are never mixed.
        """
        part = binary.slice_for(arch)
        assert part is not None
        promise = self._promise(unit, binary, arch)
        before, best, answer = self.found, None, None
        tries = [(host, rpaths) for host in hosts or [Host((), ())] for rpaths in host.callers()]
        for host, inherited in tries:
            self.found = OrderedDict()
            known: Dict[str, Binary] = {}
            for image in host.images:
                if image.part.install_name:
                    known.setdefault(image.part.install_name, image.binary)
            folders = (os.path.dirname(binary.path),)
            rpaths = self._rpaths(part, folders, host.folders) + inherited
            walked = self._walk(
                unit, [Image(binary, part, folders, rpaths, (binary.rel,))], arch, host.folders,
                promise, plugin=True, known=known, seen=[i.binary.path for i in host.images],
            )
            links = [f for f in self.found.values() if f.code in LINK_CODES]
            score = [sum(1 for f in links if f.severity == level) for level in SEVERITIES]
            if best is None or score < best:
                best, answer = score, (self.found, walked)
            if not any(score):
                break
        assert answer is not None
        self.found = before
        for key, finding in answer[0].items():
            self._merge(key, finding)
        return {image.binary.path for image in answer[1]}

    def _walk(
        self,
        unit: Unit,
        start: List[Image],
        arch: str,
        hosts: Tuple[str, ...],
        promise: Optional[Version],
        plugin: bool,
        known: Dict[str, Binary],
        seen: Iterable[str] = (),
    ) -> List[Image]:
        images = list(start)
        done = set(seen) | {image.binary.path for image in start}
        names = dict(known)
        for image in start:
            if image.part.install_name:
                names.setdefault(image.part.install_name, image.binary)
        queue = deque(start)
        while queue:
            image = queue.popleft()
            self._check_version(unit, image, arch, promise, plugin)
            self._note_rpaths(image, arch)
            waiting = []
            for dep in image.part.dependencies:
                result = self._find(dep.name, image, arch, hosts, promise)
                if result.state == "system":
                    continue
                if result.state == "found":
                    binary = self.tree.binaries[result.path]
                    if binary.path in done:
                        continue
                    done.add(binary.path)
                    part = binary.slice_for(arch)
                    assert part is not None
                    folders = tuple(
                        OrderedDict.fromkeys(
                            (os.path.dirname(binary.path), os.path.dirname(result.alias))
                        )
                    )
                    child = Image(
                        binary,
                        part,
                        folders,
                        self._rpaths(part, folders, hosts) + image.rpaths,
                        image.chain + (binary.rel,),
                    )
                    if part.install_name:
                        names.setdefault(part.install_name, binary)
                    images.append(child)
                    queue.append(child)
                else:
                    waiting.append((dep, result))
            # dyld loads all direct dependencies first, so a sibling can satisfy
            # a request by install name even if the path itself leads nowhere.
            for dep, result in waiting:
                self._report(unit, image, dep, result, arch, names, plugin)
        return images

    def _rpaths(
        self, part: Slice, folders: Tuple[str, ...], hosts: Tuple[str, ...]
    ) -> Tuple[str, ...]:
        found: List[str] = []
        for rpath in part.rpaths:
            found.extend(_expand(rpath, folders, hosts))
        return tuple(found)

    def _find(
        self, name: str, image: Image, arch: str, hosts: Tuple[str, ...],
        promise: Optional[Version],
    ) -> Lookup:
        if name.startswith("@rpath/"):
            places = [(r, r + "/" + name[len("@rpath/") :]) for r in image.rpaths]
        elif name.startswith(("@loader_path/", "@executable_path/")):
            places = [("", path) for path in _expand(name, image.folders, hosts)]
        elif name.startswith("/"):
            path = clean(name)
            if not is_system(path):
                return Lookup("outside", path)
            # The answer of this Mac counts only if the app should work on it.
            if THIS_MAC and image.part.macos and arch == THIS_MAC[1]:
                if (promise is None or promise <= THIS_MAC[0]) and not this_mac_has(path):
                    return Lookup("no-system", path)
            return Lookup("system", path)
        else:
            return Lookup("relative", name)
        wrong = outside = None
        for rpath, place in places:
            path = clean(place)
            if is_system(path):
                if system_has(path) or (THIS_MAC and this_mac_has(path)):
                    return Lookup("system", path)
                continue
            if not self.tree.inside(path) and not place.startswith(self.tree.root):
                if (rpath or name).startswith("/"):
                    outside = outside or Lookup("outside", path, rpath=rpath)
                continue
            spot = self.tree.locate(place)
            if spot is None:
                continue
            if not spot.inside:
                if is_system(clean(spot.path)):
                    return Lookup("system", spot.path)
                if spot.link:
                    why = "%s is a symlink that leads out of the app. "
                    path = clean(spot.path)
                    self.linked.add(posixpath.normpath(place))
                    outside = outside or Lookup("outside", path, why=why % self._short(place))
                continue
            binary = self.tree.binaries.get(spot.path)
            if binary is None:
                continue
            if binary.slice_for(arch) is None:
                wrong = wrong or Lookup("wrong-arch", spot.path)
                continue
            return Lookup("found", spot.path, place)
        return wrong or outside or Lookup("missing", name)

    def _short(self, place: str) -> str:
        """A name for a path that starts inside the root and may not end there."""
        place = posixpath.normpath(place)
        return self.tree.rel(place) if self.tree.inside(place) else posixpath.basename(place)

    # ---- problems -------------------------------------------------------------

    def _report(
        self,
        unit: Unit,
        image: Image,
        dep,
        result: Lookup,
        arch: str,
        names: Dict[str, Binary],
        plugin: bool,
    ) -> None:
        file, name = image.binary.rel, dep.name
        if _matched_by_name(name) and name in names and names[name].slice_for(arch):
            if name.startswith("/"):
                self._add(
                    WARNING, "load-order", "Works only thanks to the loading order: %s" % name,
                    file, (arch,), name, image.chain + (name,),
                    "The path leads outside the app. It works because %s has the same "
                    "install name and is loaded earlier." % names[name].rel,
                    _change(image, name, self.tree),
                )
            return
        if dep.weak and result.state != "outside":
            # Allowed by design. But if the library is there, it must load completely.
            if result.state != "no-system":
                self._add(
                    NOTE, "weak-missing", "Optional library is not in the app: %s" % name,
                    file, (arch,), name, image.chain + (name,),
                    "The link is weak, so the app starts without it. The feature that needs "
                    "the library will not work.",
                    "Nothing to do if this is intended.",
                )
            return
        effect = (
            "The app starts, but this part fails when it is used."
            if plugin
            else "%s will not start." % ("The app" if image.chain[0] == _main(unit) else "This program")
        )
        if result.state == "outside":
            self._outside(unit, image, dep, result, arch, plugin, effect)
            return
        severity = WARNING if plugin else ERROR
        if result.state == "wrong-arch":
            other = self.tree.binaries[result.path]
            if plugin and self._covered(unit, image.binary, arch):
                return
            self._add(
                severity, "missing-arch", "No %s code in a library the app needs" % arch,
                other.rel, (arch,), name, image.chain + (other.rel,),
                "%s is needed on %s, but contains only %s. %s"
                % (os.path.basename(other.rel), arch, ", ".join(other.archs), effect),
                "Build this library for %s too and join the results with lipo -create." % arch,
            )
        elif result.state == "no-system":
            self._add(
                severity, "no-system-library", "macOS has no such library: %s" % name,
                file, (arch,), name, image.chain + (name,),
                "The path belongs to macOS, but macOS %s on this Mac does not have the "
                "library. %s" % (format_version(THIS_MAC[0]) if THIS_MAC else "", effect),
                "Use a library that macOS has, or copy yours into the app and link to it.",
            )
        elif plugin and self._shipped(unit, name):
            self._add(
                NOTE, "load-order", "Works only if the app loads the library first: %s" % name,
                file, (arch,), name, image.chain + (name,),
                "The library is in the app, but not at a place macOS would search. If the app "
                "opens it earlier, macOS recognizes it by name. This cannot be checked here.",
                "To be safe, add the folder of the library with install_name_tool -add_rpath.",
            )
        elif result.state == "relative":
            self._add(
                severity, "relative-path", "Library path depends on the current folder: %s" % name,
                file, (arch,), name, image.chain + (name,),
                "%r is not a full path and does not start with @rpath. %s" % (name, effect),
                _change(image, name, self.tree),
            )
        else:
            self._add(
                severity, "missing-library", "Library is not in the app: %s" % name,
                file, (arch,), name, image.chain + (name,),
                "%s %s"
                % (
                    "There are no run paths (LC_RPATH) to search."
                    if name.startswith("@rpath/") and not image.rpaths
                    else "Nothing was found at any place macOS would search.",
                    effect,
                ),
                "Copy the library into the app, or add the folder where it already is with "
                "install_name_tool -add_rpath. Then sign the app again.",
            )

    def _outside(
        self, unit: Unit, image: Image, dep, result: Lookup, arch: str,
        plugin: bool, effect: str,
    ) -> None:
        name, path = dep.name, result.path
        chain = image.chain + ((name, path) if result.rpath else (name,))
        twin = self._twin(unit, path)
        if twin and path.startswith(("/Applications/", "/Library/")):
            self._add(
                WARNING, "fixed-location", "Works only from one place: %s" % path,
                image.binary.rel, (arch,), name, chain,
                "The library is included, but it is addressed by the full path. This "
                "breaks if it is renamed or started from another folder.",
                _change(image, name, self.tree),
            )
            return
        database = plugin and "/sqldrivers/" in "/" + image.binary.rel
        severity = WARNING if dep.weak or database else ERROR
        if dep.weak and not path.startswith(BUILD_PREFIXES):
            severity = NOTE  # deliberate: an optional feature of another product
        detail = result.why or "It comes from %s. " % origin(path)
        if result.rpath:
            detail += "It is not in the app, and the run path %s leads there. " % result.rpath
        if dep.weak:
            detail += "The link is weak, so a missing library does not stop the app."
        else:
            detail += "On a Mac without it: " + effect[0].lower() + effect[1:]
        if twin:
            detail += " A copy is already in the app: %s." % twin
        fix = _change(image, name, self.tree)
        if severity == NOTE:
            fix = "Nothing to do if this is intended."
        elif database:
            fix = "If the app does not use this database, delete the Qt plug-in. Otherwise: " + fix
        elif not twin:
            fix = "Copy the library into the app. " + fix
        self._add(
            severity, "external-library", "Library outside the app: %s" % path,
            image.binary.rel, (arch,), name, chain, detail, fix,
        )

    def _twin(self, unit: Unit, path: str) -> Optional[str]:
        """Does the absolute path lead to a file that is included here as well?"""
        for top in (unit.bundle.path if unit.bundle else self.tree.root, self.tree.root):
            marker = "/" + os.path.basename(top) + "/"
            if marker in path:
                spot = self.tree.locate(top + "/" + path.split(marker, 1)[1])
                if spot is not None and spot.inside:
                    return self.tree.rel(spot.path)
        return None

    def _shipped(self, unit: Unit, name: str) -> bool:
        return _matched_by_name(name) and any(part.install_name == name for b in unit.binaries for part in b.slices)

    def _covered(self, unit: Unit, binary: Binary, arch: str) -> bool:
        """Is the other architecture shipped as a separate file (darwin-x64/...)?"""
        name = _ARCH_WORD.sub("*", binary.rel)
        return any(
            other.slice_for(arch) is not None and _ARCH_WORD.sub("*", other.rel) == name
            for other in unit.binaries
        )

    def _check_optional_arch(self, unit: Unit, binary: Binary, what: str) -> None:
        if unit.main is None or not set(binary.archs) & set(unit.archs):
            return  # a leftover for another system, never used by this app
        for arch in unit.archs:
            if binary.slice_for(arch) is None and not self._covered(unit, binary, arch):
                self._add(
                    WARNING, "missing-arch", "No %s code in an optional part" % arch,
                    binary.rel, (arch,), None, (binary.rel,),
                    "The app supports %s, but this %s contains only %s."
                    % (arch, what, ", ".join(binary.archs)),
                    "Build it for %s too, or use --ignore if it is never used there." % arch,
                )

    def _promise(
        self, unit: Unit, binary: Optional[Binary], arch: str
    ) -> Optional[Version]:
        """The oldest macOS on which this file is promised to work."""
        if binary is None:
            binary = unit.main or (unit.executables[0] if unit.executables else None)
        if binary is None:
            return self.min_macos
        around = self.tree.enclosing_bundles(binary.path)
        versions = [_declared(bundle, arch) for bundle in around]
        if self.min_macos is not None:
            # Info.plist decides who can open the app, so the older one counts.
            outer = versions[-1] if versions and versions[-1] else self.min_macos
            versions = versions[:-1] + [min(outer, self.min_macos)]
        elif not versions or versions[-1] is None:
            own = (unit.main or binary).slice_for(arch)
            versions.append(own.min_macos if own else None)
        known = [version for version in versions if version]
        if not known:
            return None
        return _at_least_first(max(known), arch)

    def _check_version(
        self, unit: Unit, image: Image, arch: str, promise: Optional[Version], plugin: bool
    ) -> None:
        if not image.part.macos:
            self._add(
                NOTE, "not-checked", "Minimum macOS was not checked", image.binary.rel, (arch,),
                None, image.chain,
                "The file is built for Mac Catalyst or iOS, where versions are counted "
                "differently.",
                "Check the minimum version of this part yourself.",
            )
        needs = image.part.min_macos
        if promise is None or needs is None or needs <= promise:
            return
        # A helper that needs a newer macOS is often started only where it works.
        helper = unit.main is not None and image.chain[0] != unit.main.rel
        optional = plugin or helper
        self._add(
            WARNING if optional else ERROR,
            "min-macos",
            "Needs a newer macOS than the app promises"
            + (" (optional part)" if optional else ""),
            image.binary.rel, (arch,), None, image.chain,
            "Built for macOS %s or later, but the app promises %s. On an older Mac it can %s."
            % (
                format_version(needs),
                format_version(promise),
                "fail when it is used" if optional else "crash at start",
            ),
            "Rebuild with MACOSX_DEPLOYMENT_TARGET=%s, or raise LSMinimumSystemVersion."
            % format_version(promise),
            same=needs,
        )

    def _note_rpaths(self, image: Image, arch: str) -> None:
        for rpath in image.part.rpaths:
            path = clean(rpath)
            if path.startswith("/") and not is_system(path + "/"):
                self._add(
                    NOTE, "leftover-rpath", "Leftover search path: %s" % path,
                    image.binary.rel, (arch,), path, image.chain,
                    "macOS also looks for libraries in this folder of the build Mac. "
                    "It is harmless unless somebody has a different library there.",
                    "Remove it with install_name_tool -delete_rpath, then sign the app again.",
                )


def _declared(bundle: Bundle, arch: str) -> Optional[Version]:
    base = "arm64" if arch.startswith("arm64") else arch.replace("x86_64h", "x86_64")
    return bundle.min_by_arch.get(base) or bundle.min_macos


def _at_least_first(version: Optional[Version], arch: str) -> Optional[Version]:
    """macOS 11 is the first one for Apple Silicon, whatever Info.plist says."""
    if version is not None and arch.startswith("arm64"):
        return max(version, (11, 0, 0))
    return version


def _matched_by_name(name: str) -> bool:
    """dyld compares these names with the install names of loaded libraries."""
    return not name.startswith(("@loader_path/", "@executable_path/"))


def _main(unit: Unit) -> Optional[str]:
    return unit.main.rel if unit.main else None


def _expand(path: str, folders: Tuple[str, ...], hosts: Tuple[str, ...]) -> List[str]:
    for token, bases in (("@loader_path", folders), ("@executable_path", hosts)):
        if path == token or path.startswith(token + "/"):
            return [base + path[len(token) :] for base in bases]
    return [path] if path.startswith("/") else []


def _change(image: Image, name: str, tree: Tree) -> str:
    """Advice with a command. File names go through shlex, never to a shell."""
    leaf = posixpath.basename(name)
    parts = ["install_name_tool", "-change", name, "@rpath/" + leaf, image.binary.rel]
    if not all(part.isprintable() for part in parts):
        return "Point the link to @rpath with install_name_tool -change, then sign the app again."
    command = " ".join(shlex.quote(part) for part in parts)
    return "Point the link to the copy: %s. Then sign the app again." % command
