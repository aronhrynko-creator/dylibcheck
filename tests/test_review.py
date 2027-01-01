"""Cases from an outside review: each was first reproduced, then fixed."""

import os
import struct
import sys
import unittest
from unittest import mock

import fake
from dylibcheck import checks, cli, dmg
from dylibcheck.checks import Checker
from dylibcheck.macho import MachOError, read_macho
from dylibcheck.tree import Tree
from test_checks import BREW, RPATH, Case


class MissedProblems(Case):
    def test_haswell_library_is_not_enough_for_intel(self):
        # dyld: "incompatible architecture (have 'x86_64h', need 'x86_64')"
        found = self.check({
            "MacOS/Demo": self.main("@rpath/libA.dylib", arch="x86_64"),
            "Frameworks/libA.dylib": fake.thin(arch="x86_64h"),
        })
        self.assertEqual(found, [("error", "missing-arch", "libA.dylib")])

    def test_haswell_program_can_use_plain_intel_library(self):
        self.assertEqual(self.check({
            "MacOS/Demo": self.main("@rpath/libA.dylib", arch="x86_64h"),
            "Frameworks/libA.dylib": fake.thin(arch="x86_64"),
        }), [])

    def system(self, *names, **options):
        with mock.patch.object(checks, "this_mac_has", lambda path: "good" in path or "System" in path):
            with mock.patch.object(checks, "THIS_MAC", ((15, 0, 0), "arm64")):
                return self.check({"MacOS/Demo": self.main(*names, **options)})

    def test_system_library_that_does_not_exist(self):
        self.assertEqual(self.system("/usr/lib/libgood.dylib"), [])
        self.assertEqual(self.system("/usr/lib/libssl.3.dylib"), [("error", "no-system-library", "Demo")])
        self.assertEqual(self.system("/System/Library/Frameworks/Nope.framework/Nope"), [])
        self.assertEqual(self.system(weak=["/usr/lib/libssl.3.dylib"]), [])
        # iOS code and code for other processors cannot be judged from here.
        self.assertEqual(self.system("/usr/lib/libssl.3.dylib", platform=2)[0][1:2], ("not-checked",))
        self.assertEqual(self.system("/usr/lib/libssl.3.dylib", arch="x86_64"), [])

    def test_system_library_of_a_newer_macos(self):
        # The app needs a newer macOS than this Mac has: nothing can be said.
        with mock.patch.object(checks, "this_mac_has", lambda path: False):
            with mock.patch.object(checks, "THIS_MAC", ((12, 0, 0), "arm64")):
                self.assertEqual(self.check({"MacOS/Demo": self.main("/usr/lib/libnew.dylib")}), [])

    def test_plugin_must_load_completely_in_one_program(self):
        # libA is reachable only from the app, libB only from the helper.
        found = self.check({
            "MacOS/Demo": self.main(rpaths=["@executable_path/../Frameworks/a"]),
            "MacOS/helper": self.main(rpaths=["@executable_path/../Frameworks/b"]),
            "PlugIns/x.so": fake.thin("bundle", deps=["@rpath/libA.dylib", "@rpath/libB.dylib"]),
            "Frameworks/a/libA.dylib": fake.thin(),
            "Frameworks/b/libB.dylib": fake.thin(),
        })
        self.assertEqual(found, [("warning", "missing-library", "x.so")])

    def test_plugin_must_load_completely_from_one_caller(self):
        # Each of the two libraries knows one folder; nobody knows both.
        files = {
            "MacOS/Demo": self.main("@executable_path/../Frameworks/one.dylib",
                                    "@executable_path/../Frameworks/two.dylib", rpaths=[]),
            "Frameworks/one.dylib": fake.thin(rpaths=["@loader_path/a"]),
            "Frameworks/two.dylib": fake.thin(rpaths=["@loader_path/b"]),
            "PlugIns/x.so": fake.thin("bundle", deps=["@rpath/libA.dylib", "@rpath/libB.dylib"]),
            "Frameworks/a/libA.dylib": fake.thin(),
            "Frameworks/b/libB.dylib": fake.thin(),
        }
        self.assertEqual(self.check(files), [("warning", "missing-library", "x.so")])
        files["PlugIns/x.so"] = fake.thin("bundle", deps=["@rpath/libA.dylib"])
        self.assertEqual(self.check(files), [])

    def test_plugin_of_a_helper_is_fine(self):
        self.assertEqual(self.check({
            "MacOS/Demo": self.main(rpaths=[]),
            "MacOS/helper": self.main(rpaths=["@executable_path/../Frameworks/b"]),
            "PlugIns/x.so": fake.thin("bundle", deps=["@rpath/libB.dylib"]),
            "Frameworks/b/libB.dylib": fake.thin(),
        }), [])

    def test_option_and_minimum_by_architecture(self):
        def run(arm, option):
            return self.check(
                {"MacOS/Demo": self.main(minos=(12, 0))}, minimum=None, min_macos=option,
                info={"LSMinimumSystemVersionByArchitecture": {"arm64": arm}})
        self.assertEqual(run("12.0", (12, 0, 0)), [])
        self.assertEqual(run("13.0", (12, 0, 0)), [("error", "min-macos", "Demo.app")])
        # Info.plist lets macOS 11 start the app, so 11 is still promised.
        self.assertEqual(run("11.0", (12, 0, 0)),
                         [("error", "min-macos", "Demo"), ("warning", "min-macos", "Demo.app")])

    def test_weak_link_that_leads_nowhere_is_mentioned(self):
        found = self.check({"MacOS/Demo": self.main(
            weak=["@executable_path/../../../../libA.dylib", "@rpath/libB.dylib"])})
        self.assertEqual(found, [("note", "weak-missing", "Demo")] * 2)

    def test_same_file_name_is_not_a_pair(self):
        found = self.check({
            "MacOS/Demo": fake.fat("executable"),
            "PlugIns/one/addon.node": fake.thin("bundle"),
            "PlugIns/two/addon.node": fake.thin("bundle", "x86_64"),
        })
        self.assertEqual(found, [("warning", "missing-arch", "addon.node")] * 2)

    def link(self, target, name):
        path = os.path.join(self.root, "Demo.app/Contents", name)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        os.symlink(target, path)

    def test_plugin_that_is_a_symlink_to_outside(self):
        self.link("/opt/homebrew/lib/x.so", "PlugIns/x.so")
        self.link("/opt/homebrew/share/docs", "Resources/docs")
        self.link("/System/Library/Fonts/Menlo.ttc", "Resources/menlo.ttc")
        self.link("gone.txt", "Resources/broken.txt")
        self.assertEqual(self.check({"MacOS/Demo": self.main()}),
                         [("error", "outside-symlink", "x.so"), ("warning", "outside-symlink", "docs")])

    def test_linked_symlink_is_reported_once(self):
        self.link("/opt/homebrew/lib/libA.dylib", "Frameworks/libA.dylib")
        self.assertEqual(self.check({"MacOS/Demo": self.main("@rpath/libA.dylib")}),
                         [("error", "external-library", "Demo")])

    def test_applications_link_of_a_disk_image_is_fine(self):
        os.symlink("/Applications", self.root + "/Applications")
        fake.app(self.root, {"MacOS/Demo": self.main()})
        self.assertEqual(Checker(Tree(self.root)).run().findings, [])

    def test_plugin_that_needs_help_from_the_app_is_noted(self):
        found = self.check({
            "MacOS/Demo": self.main(),
            "PlugIns/x.so": fake.thin("bundle", deps=["@rpath/libB.dylib"]),
            "Resources/deep/libB.dylib": fake.thin(name="@rpath/libB.dylib"),
        })
        self.assertEqual(found, [("note", "load-order", "x.so")])

    def test_catalyst_version_is_called_unchecked(self):
        found = self.check({
            "MacOS/Demo": self.main("@rpath/libA.dylib"),
            "Frameworks/libA.dylib": fake.thin(minos=(17, 0), platform=6),
        })
        self.assertEqual(found, [("note", "not-checked", "libA.dylib")])


class Parser(Case):
    def broken(self, blob):
        path = os.path.join(self.root, "x")
        with open(path, "wb") as handle:
            handle.write(blob)
        return read_macho(path)

    def command(self, *numbers):
        head = bytearray(fake.thin(minos=None))
        extra = struct.pack("<%dI" % len(numbers), *numbers)
        struct.pack_into("<II", head, 16, 1, len(extra))
        return bytes(head[:32]) + extra

    def test_version_commands_must_have_the_exact_size(self):
        self.assertEqual(self.broken(self.command(0x24, 16, 13 << 16, 0))[0].min_macos, (13, 0, 0))
        self.assertEqual(self.broken(self.command(0x32, 32, 1, 13 << 16, 0, 1, 3, 0))[0].min_macos, (13, 0, 0))
        for bad in ((0x24, 12, 13 << 16), (0x24, 24, 13 << 16, 0, 0, 0), (0x32, 16, 1, 13 << 16),
                    (0x32, 24, 1, 13 << 16, 0, 9), (0x32, 32, 1, 13 << 16, 0, 0, 0, 0)):
            with self.assertRaises(MachOError, msg=str(bad)):
                self.broken(self.command(*bad))


class FakeHdiutil:
    """Answers like hdiutil, and remembers what was detached."""

    def __init__(self, path, **options):
        self.path, self.options, self.detached, self.images = path, options, [], []

    def __call__(self, *args, timeout=None):
        if args[0] == "attach":
            holder = args[args.index("-mountrandom") + 1]
            mounts = self.options.get("mounts", [holder + "/dmg.1"])
            entities = [{"dev-entry": "/dev/disk9"}]
            entities += [{"dev-entry": "/dev/disk9s%d" % n, "mount-point": m} for n, m in enumerate(mounts, 1)]
            self.images.append({"image-path": self.path, "system-entities": entities})
            if self.options.get("interrupted"):
                raise KeyboardInterrupt
            return self.images[-1]
        if args[0] == "info":
            if self.images and self.options.get("info_fails"):
                raise dmg.DmgError("info failed")
            return {"images": self.options.get("others", []) * bool(self.images) + self.images}
        if args[0] == "detach":
            if args[1] not in [e["dev-entry"] for i in self.images for e in i["system-entities"]]:
                self.detached.append("FOREIGN " + args[1])
                return {}
            self.detached.append(args[1])
            self.images = []
        if args[0] == "unmount":
            self.detached.append(args[1])
        return {}


class Detaching(Case):
    def mount(self, **options):
        path = os.path.join(self.root, "a.dmg")
        fake_tool = FakeHdiutil(path, **options)
        with mock.patch.object(dmg, "_hdiutil", fake_tool), mock.patch.object(sys, "platform", "darwin"), \
                mock.patch.object(dmg.time, "sleep", lambda seconds: None):
            try:
                with dmg.mounted(path):
                    pass
            except (dmg.DmgError, KeyboardInterrupt):
                pass
        return fake_tool

    def test_normal(self):
        self.assertEqual(self.mount().detached, ["/dev/disk9"])

    def test_detached_even_if_info_fails(self):
        self.assertEqual(self.mount(info_fails=True).detached, ["/dev/disk9"])

    def test_detached_when_attach_was_interrupted(self):
        self.assertEqual(self.mount(interrupted=True).detached, ["/dev/disk9"])

    def test_detached_when_there_is_no_volume(self):
        self.assertEqual(self.mount(mounts=[]).detached, ["/dev/disk9"])

    def test_somebody_elses_attachment_is_left_alone(self):
        for entities in ([{"dev-entry": "/dev/disk5"}], [{"dev-entry": "/dev/disk5s1", "mount-point": "/Volumes/x"}]):
            other = [{"image-path": os.path.join(self.root, "a.dmg"), "system-entities": entities}]
            for interrupted in (False, True):
                self.assertEqual(self.mount(others=other, interrupted=interrupted).detached, ["/dev/disk9"])


class Output(unittest.TestCase):
    def test_json_file_is_refused_inside_any_root(self):
        self.assertTrue(cli.is_inside("/out.json", "/"))
        self.assertTrue(cli.is_inside("/a/b", "/a"))
        self.assertTrue(cli.is_inside("/a", "/a"))
        self.assertFalse(cli.is_inside("/ab", "/a"))


if __name__ == "__main__":
    unittest.main()
