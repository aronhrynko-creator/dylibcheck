"""Real programs built with clang and swiftc, and real disk images. macOS only.

The sample programs are our own, so they can be started to compare the verdict
of dylibcheck with what dyld really does.
"""

import os
import plistlib
import random
import shutil
import signal
import struct
import subprocess
import sys
import tempfile
import time
import unittest
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor

import fake
from dylibcheck import dmg
from dylibcheck.checks import LINK_CODES, Checker, Host
from dylibcheck.tree import Tree

MAC = sys.platform == "darwin" and shutil.which("clang")
SOURCE = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src")
RANDOM_CASES = int(os.environ.get("RANDOM_CASES", "60"))
RANDOM_SEED = int(os.environ.get("RANDOM_SEED", "0"))  # to run different parts in parallel


def tool(*args):
    subprocess.run(args, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)


def clang(source, out, *args, minimum="13.0", archs=("arm64",)):
    os.makedirs(os.path.dirname(out), exist_ok=True)
    flags = [flag for arch in archs for flag in ("-arch", arch)]
    tool("clang", *flags, "-mmacosx-version-min=" + minimum, source, "-o", out, *args)


def codes(path, **options):
    report = Checker(Tree(path), **options).run()
    return sorted({(item.severity, item.code) for item in report.findings})


class Temporary(unittest.TestCase):
    def setUp(self):
        holder = tempfile.TemporaryDirectory()
        self.addCleanup(holder.cleanup)
        self.root = os.path.realpath(holder.name)
        self.lib = self.source("lib.c", "int answer(void) { return 42; }\n")
        self.use = self.source("main.c", "int answer(void); int main(void) { return answer() - 42; }\n")

    def source(self, name, text):
        path = os.path.join(self.root, name)
        with open(path, "w") as handle:
            handle.write(text)
        return path

    def build(self, name, lib_id="@rpath/libA.dylib", archs=("arm64", "x86_64"), lib_archs=None,
              minimum="13.0", lib_minimum="13.0", keep=True):
        app = fake.app(self.root, {}, name=name + ".app", minimum="13.0")
        lib = app + "/Contents/Frameworks/libA.dylib"
        clang(self.lib, lib, "-dynamiclib", "-install_name", lib_id, archs=archs, minimum=lib_minimum)
        clang(self.use, app + "/Contents/MacOS/Demo", lib,
              "-Wl,-rpath,@executable_path/../Frameworks", archs=archs, minimum=minimum)
        if lib_archs:
            clang(self.lib, lib, "-dynamiclib", "-install_name", lib_id, archs=lib_archs)
        if not keep:
            os.remove(lib)
        return app


@unittest.skipUnless(MAC, "needs macOS with clang")
class RealPrograms(Temporary):
    def test_one_program_per_problem(self):
        cases = [
            ("Good", {}, []),
            ("Homebrew", {"lib_id": "/opt/homebrew/opt/a/lib/libA.dylib"}, [("error", "external-library")]),
            ("Missing", {"keep": False}, [("error", "missing-library")]),
            ("NewLibrary", {"lib_minimum": "15.0"}, [("error", "min-macos")]),
            ("NewProgram", {"minimum": "14.0"}, [("error", "min-macos")]),
            ("NoIntel", {"lib_archs": ("arm64",)}, [("error", "missing-arch")]),
            ("Relative", {"lib_id": "libA.dylib"}, [("error", "relative-path")]),
        ]
        with ThreadPoolExecutor(4) as pool:
            apps = list(pool.map(lambda case: self.build(case[0], **case[1]), cases))
        for app, (name, _, expected) in zip(apps, cases):
            with self.subTest(name):
                self.assertEqual(codes(app), expected)

    @unittest.skipUnless(shutil.which("swiftc"), "needs swiftc")
    def test_swift_program(self):
        code = self.source("main.swift", "import Foundation\nprint(ProcessInfo.processInfo.processName)\n")
        for target, expected in (("13.0", []), ("14.0", [("error", "min-macos")])):
            app = fake.app(self.root, {}, name="Swift%s.app" % target)
            os.makedirs(app + "/Contents/MacOS")
            tool("swiftc", "-target", "arm64-apple-macosx" + target, code, "-o", app + "/Contents/MacOS/Demo")
            self.assertEqual(codes(app), expected)

    def test_delayed_library_is_needed_at_start(self):
        # "delay-init" sounds optional, but dyld does not start without it.
        lib = self.root + "/libA.dylib"
        clang(self.lib, lib, "-dynamiclib", "-install_name", "@rpath/libA.dylib")
        app = fake.app(self.root, {}, name="Delay.app")
        try:
            clang(self.use, app + "/Contents/MacOS/Demo", "-Wl,-delay_library," + lib, minimum="15.0")
        except subprocess.CalledProcessError:
            self.skipTest("this linker is too old")
        done = subprocess.run([app + "/Contents/MacOS/Demo"], stderr=subprocess.PIPE)
        self.assertNotEqual(done.returncode, 0)
        self.assertIn(("error", "missing-library"), codes(app))

    def test_newer_weak_link_flag(self):
        app = self.build("Weak", keep=True)
        clang(self.use, app + "/Contents/MacOS/Demo", "-Wl,-weak_library," + app + "/Contents/Frameworks/libA.dylib",
              "-Wl,-rpath,@executable_path/../Frameworks", minimum="15.0")
        part = Tree(app).binaries[app + "/Contents/MacOS/Demo"].slices[0]
        self.assertEqual([(d.name, d.weak) for d in part.dependencies][0], ("@rpath/libA.dylib", True))


STUB = """--- !tapi-tbd
tbd-version: 4
targets: [ arm64-macos, x86_64-macos ]
install-name: '%s'
...
"""
PROGRAM = """#include <dlfcn.h>
int main(int count, char **args) { return count > 1 && !dlopen(args[1], RTLD_NOW) ? 7 : 0; }
"""


class OnlyProgram(Host):
    def callers(self):
        return super().callers()[:1]


class Recorder(Checker):
    """Remembers the verdict for every program and plug-in separately.

    The report shows a problem once, even if two programs have it.
    """

    def __init__(self, *args):
        super().__init__(*args)
        self.programs, self.plugins = {}, {}

    def _apart(self, method, *args):
        before, self.found = self.found, OrderedDict()
        result = method(*args)
        mine, self.found = self.found, before
        for key, finding in mine.items():
            self._merge(key, finding)
        return result, {f.severity for f in mine.values() if f.code in LINK_CODES}

    def _load(self, unit, binary, arch):
        images, levels = self._apart(super()._load, unit, binary, arch)
        self.programs[binary.path] = "error" not in levels
        return images

    def _check_plugin(self, unit, binary, arch, hosts):
        # In these tests plug-ins are opened by the programs, not by their libraries.
        self._apart_plugin(unit, binary, arch, [OnlyProgram(*host) for host in hosts])
        return super()._check_plugin(unit, binary, arch, hosts)

    def _apart_plugin(self, unit, binary, arch, hosts):
        before = self.found.copy()
        _, levels = self._apart(super()._check_plugin, unit, binary, arch, hosts)
        self.plugins[binary.path] = "bad" if levels - {"note"} else "unsure" if levels else "good"
        self.found = before


@unittest.skipUnless(MAC, "needs macOS with clang")
class SameAnswerAsDyld(Temporary):
    """Random apps with a helper: does dyld agree about the start and the plug-ins?"""

    def one(self, seed):
        pick = random.Random(seed)
        app = fake.app(self.root, {}, name="R%d.app" % seed, minimum="13.0")
        contents = app + "/Contents/"
        number = pick.randint(1, 5)
        folders = ["Frameworks", "Frameworks/sub", "MacOS"]
        place = {n: "%s/lib%d.dylib" % (pick.choice(folders), n) for n in range(number)}
        programs = ["MacOS/Demo", pick.choice(["MacOS/helper", "Helpers/helper"])]
        for folder in folders + ["Helpers"]:
            os.makedirs(contents + folder, exist_ok=True)
        names = {}
        for n in range(number):
            leaf = os.path.basename(place[n])
            names[n] = pick.choice([
                "@rpath/" + leaf, "@rpath/" + leaf, "@rpath/" + leaf, "@rpath/sub/" + leaf,
                "@executable_path/../" + place[n], "@executable_path/../" + place[n],
                "@executable_path/../" + place[n], "@loader_path/" + leaf,
                "@loader_path/../Frameworks/" + leaf, "/nonexistent/build/" + leaf, leaf,
                "/usr/lib/" + leaf,
            ])
            # A text stub is enough to link against a library with this name.
            self.source("s%d_%d.tbd" % (seed, n), STUB % names[n])
        rpaths = ["@executable_path/../Frameworks", "@loader_path/../Frameworks", "@loader_path",
                  "@loader_path/sub", "@executable_path", "/nonexistent/lib"]

        def link(source, out, uses, *args):
            for n in uses:
                kind = "-weak_library" if pick.random() < 0.25 else "-needed_library"
                args += ("-Wl,%s,%s/s%d_%d.tbd" % (kind, self.root, seed, n),)
            args += tuple("-Wl,-rpath," + r for r in pick.sample(rpaths, pick.randint(1, 4)))
            tool("clang", "-mmacosx-version-min=13.0", source, "-o", contents + out, *args)

        for n in range(number):
            uses = [m for m in range(n + 1, number) if pick.random() < 0.5]
            link(self.empty, place[n], uses, "-dynamiclib", "-install_name", names[n],
                 "-Wl,-not_for_dyld_shared_cache")
        for program in programs:
            link(self.program, program, [m for m in range(number) if pick.random() < 0.4])
        if pick.random() < 0.15:
            os.remove(contents + place[pick.randrange(number)])

        def run(program, *args):
            done = subprocess.run([contents + program, *args], cwd="/", stderr=subprocess.PIPE)
            return done.returncode == 0

        checker = Recorder(Tree(app))
        report = checker.run()
        if not all(checker.programs.values()):
            self.assertTrue(any(f.severity == "error" for f in report.findings), seed)
        answers = []
        for program in programs:
            answers.append((seed, "start", program, checker.programs[contents + program], run(program)))
        if all(item[4] for item in answers):
            for path, verdict in checker.plugins.items():
                if verdict != "unsure":
                    loads = any(run(program, path) for program in programs)
                    answers.append((seed, "plug-in", path[len(contents):], verdict == "good", loads))
        return answers

    def test_random_apps(self):
        self.empty, self.program = self.root + "/empty.o", self.root + "/program.o"
        for out, code in ((self.empty, "int unused;\n"), (self.program, PROGRAM)):
            tool("clang", "-c", "-mmacosx-version-min=13.0", self.source("code.c", code), "-o", out)
        with ThreadPoolExecutor(4) as pool:
            numbers = range(RANDOM_SEED, RANDOM_SEED + RANDOM_CASES)
            answers = [item for some in pool.map(self.one, numbers) for item in some]
        wrong = [item for item in answers if item[3] != item[4]]
        for kind in ("start", "plug-in"):
            real = [item[4] for item in answers if item[1] == kind]
            print("\n%d random apps, %s: %d yes, %d no" % (RANDOM_CASES, kind, sum(real), len(real) - sum(real)), end="")
        print("\n%d wrong answers" % len(wrong))
        self.assertEqual(wrong, [], "(number, what, file, dylibcheck says, dyld says)")


def detach(path):
    # On a busy Mac "hdiutil create" itself can leave its new image attached.
    for image in dmg._attached(os.path.realpath(path)):
        subprocess.run(["hdiutil", "detach", "-quiet", "-force", dmg._device(image)],
                       stderr=subprocess.DEVNULL)


class WithImages(Temporary):
    templates = ()

    @classmethod
    def setUpClass(cls):
        # Creating images is slow, so they are made once and copied.
        holder = tempfile.TemporaryDirectory()
        cls.addClassCleanup(holder.cleanup)
        cls.folder = os.path.realpath(holder.name)
        cls.addClassCleanup(cls.detach_templates)
        with ThreadPoolExecutor(3) as pool:
            list(pool.map(cls.template, cls.templates))

    @classmethod
    def detach_templates(cls):
        for name in cls.templates:
            detach(os.path.join(cls.folder, name + ".dmg"))

    @classmethod
    def template(cls, name):
        folder = os.path.join(cls.folder, name)
        deps = [] if name == "good" else ["/opt/homebrew/lib/libA.dylib"]
        fake.app(folder, {"MacOS/Demo": fake.thin("executable", deps=deps)})
        os.symlink("/Applications", folder + "/Applications")
        if name == "apfs":
            tool("hdiutil", "create", "-fs", "APFS", "-srcfolder", folder, folder + ".dmg")
        else:
            tool("hdiutil", "makehybrid", "-hfs", "-o", folder + "-raw.dmg", folder)
            tool("hdiutil", "convert", "-format", "UDZO", "-o", folder + ".dmg", folder + "-raw.dmg")

    def image(self, name, kind="good"):
        return shutil.copy(os.path.join(self.folder, kind + ".dmg"), os.path.join(self.root, name))

    def run_it(self, *args):
        env = dict(os.environ, PYTHONPATH=SOURCE, PYTHONDONTWRITEBYTECODE="1")
        return subprocess.run([sys.executable, "-m", "dylibcheck", *args], env=env, cwd=self.root,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True)

    def content(self, path):
        with open(path, "rb") as handle:
            return handle.read()

    def assert_detached(self, path):
        self.assertEqual(dmg._attached(os.path.realpath(path)), [])


@unittest.skipUnless(MAC, "needs macOS")
class DiskImages(WithImages):
    templates = ("good", "bad")

    def test_image_is_checked_and_closed(self):
        path = self.image("-evil $(touch pwned).dmg", "bad")
        before = self.content(path)
        done = self.run_it("--", "-evil $(touch pwned).dmg")
        self.assertEqual(done.returncode, 1, done.stderr)
        self.assertIn("  in    Demo.app/Contents/MacOS/Demo", done.stdout)
        self.assert_detached(path)
        self.assertEqual(self.content(path), before)
        self.assertFalse(os.path.exists(self.root + "/pwned"))

    def test_closed_after_an_error(self):
        path = self.image("a.dmg")
        with self.assertRaises(ZeroDivisionError):
            with dmg.mounted(path) as folders:
                self.assertFalse(os.access(folders[0] + "/Demo.app", os.W_OK))
                1 / 0
        self.assertFalse(os.path.exists(folders[0]))
        self.assert_detached(path)

    def test_closed_after_a_signal(self):
        path = self.image("a.dmg")
        # A shell that runs us in the background leaves Ctrl-C switched off.
        code = ("import sys, time, signal; from dylibcheck import cli\n"
                "signal.signal(signal.SIGINT, signal.default_int_handler)\n"
                "cli._check_folder = lambda *a: (print('open', flush=True), time.sleep(60))\n"
                "sys.exit(cli.main([sys.argv[1]]))\n")
        env = dict(os.environ, PYTHONPATH=SOURCE, PYTHONDONTWRITEBYTECODE="1")
        for number in (signal.SIGTERM, signal.SIGINT):
            child = subprocess.Popen([sys.executable, "-c", code, path], env=env, stdout=subprocess.PIPE,
                                     stderr=subprocess.DEVNULL)
            self.assertEqual(child.stdout.readline(), b"open\n")
            self.assertTrue(dmg._attached(path))
            child.send_signal(number)
            try:
                self.assertNotEqual(child.wait(30), 0)
            finally:
                child.kill()
                child.stdout.close()
            self.assert_detached(path)

    def test_image_that_was_already_open_stays_open(self):
        path = self.image("a.dmg")
        mount = os.path.join(self.root, "mine")
        os.mkdir(mount)
        tool("hdiutil", "attach", "-quiet", "-nobrowse", "-readonly", "-mountpoint", mount, path)
        try:
            self.assertEqual(self.run_it("a.dmg").returncode, 0)
            self.assertTrue(os.path.exists(mount + "/Demo.app"))
        finally:
            tool("hdiutil", "detach", "-quiet", mount)

    def test_image_attached_without_a_volume(self):
        path = self.image("a.dmg", "bad")
        tool("hdiutil", "attach", "-nomount", path)
        try:
            with dmg.mounted(path) as folders:
                self.assertTrue(os.statvfs(folders[0]).f_flag & os.ST_RDONLY)
            self.assertEqual(self.run_it("a.dmg").returncode, 1)
            left = dmg._attached(path)
            self.assertEqual((len(left), dmg._mounts(left[0])), (1, []))
        finally:
            detach(path)

    def test_broken_image(self):
        path = os.path.join(self.root, "bad.dmg")
        with open(path, "wb") as handle:
            handle.write(os.urandom(50000))
        done = self.run_it("bad.dmg")
        self.assertEqual(done.returncode, 2)
        self.assertIn("dylibcheck: ", done.stderr)
        self.assertNotIn("Traceback", done.stderr)
        self.assert_detached(path)


@unittest.skipUnless(MAC, "needs macOS")
class SpecialDiskImages(WithImages):
    templates = ("good", "apfs")

    def test_apfs_image(self):
        path = self.image("a.dmg", "apfs")
        self.assertEqual(self.run_it("a.dmg").returncode, 1)
        self.assert_detached(path)

    def test_license_needs_consent(self):
        path = self.image("a.dmg")

        def resource(data):
            return [{"Attributes": "0x0000", "Data": data, "ID": "5000", "Name": "English"}]

        words = [b"English", b"Agree", b"Disagree", b"Print", b"Save", b"Press Agree"]
        strings = struct.pack(">H", len(words)) + b"".join(bytes([len(w)]) + w for w in words)
        plist = os.path.join(self.root, "license.plist")
        with open(plist, "wb") as handle:
            plistlib.dump({"LPic": resource(struct.pack(">HHHHH", 0, 1, 0, 0, 0)),
                           "STR#": resource(strings), "TEXT": resource(b"Sample license")}, handle)
        try:
            # Deprecated by Apple, and it wants an empty argument before the image.
            tool("hdiutil", "udifrez", "-xml", plist, "", path)
        except subprocess.CalledProcessError:
            self.skipTest("this macOS cannot add a license to an image")
        done = self.run_it("a.dmg")
        self.assertEqual((done.returncode, "--accept-license" in done.stderr), (2, True))
        self.assertEqual(self.run_it("a.dmg", "--accept-license").returncode, 0)
        self.assert_detached(path)

    def test_encrypted_image_does_not_ask(self):
        folder = os.path.join(self.root, "src")
        os.mkdir(folder)
        path = os.path.join(self.root, "locked.dmg")
        subprocess.run(["hdiutil", "create", "-quiet", "-encryption", "-stdinpass", "-srcfolder", folder, path],
                       input=b"test", check=True)
        detach(path)
        start = time.time()
        done = self.run_it("locked.dmg")
        self.assertEqual(done.returncode, 2)
        self.assertIn("encrypted", done.stderr)
        self.assertLess(time.time() - start, 30)


if __name__ == "__main__":
    unittest.main()
