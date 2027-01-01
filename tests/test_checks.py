"""What counts as a problem, and above all what does not."""

import os
import tempfile
import unittest

import fake
from dylibcheck.checks import Checker
from dylibcheck.macho import MachOError, read_macho
from dylibcheck.system import clean, is_system, system_has
from dylibcheck.tree import Tree, parse_version

RPATH = "@executable_path/../Frameworks"
BREW = "/opt/homebrew/opt/openssl@3/lib/libssl.3.dylib"
SYSTEM = "/usr/lib/libSystem.B.dylib"


class Case(unittest.TestCase):
    def setUp(self):
        holder = tempfile.TemporaryDirectory()
        self.addCleanup(holder.cleanup)
        self.root = os.path.realpath(holder.name)

    def check(self, files, name="Demo.app", minimum="13.0", info=None, **options):
        path = fake.app(self.root, files, name=name, minimum=minimum, **(info or {}))
        self.report = Checker(Tree(path), **options).run()
        return [(f.severity, f.code, os.path.basename(f.file)) for f in self.report.findings]

    def main(self, *deps, **options):
        options.setdefault("rpaths", [RPATH])
        return fake.thin("executable", deps=(SYSTEM,) + deps, **options)


class Libraries(Case):
    def test_good_app(self):
        self.assertEqual(
            self.check({
                "MacOS/Demo": self.main("@rpath/libA.dylib", "/System/Library/Frameworks/AppKit.framework/AppKit"),
                "Frameworks/libA.dylib": fake.thin(name="@rpath/libA.dylib", deps=["@loader_path/libB.dylib"]),
                "Frameworks/libB.dylib": fake.thin(name="@rpath/libB.dylib"),
            }), [])
        self.assertEqual(self.report.binaries, 3)

    def test_homebrew_in_a_nested_library_shows_the_chain(self):
        found = self.check({
            "MacOS/Demo": self.main("@rpath/libA.dylib"),
            "Frameworks/libA.dylib": fake.thin(name="@rpath/libA.dylib", deps=[BREW]),
        })
        self.assertEqual(found, [("error", "external-library", "libA.dylib")])
        item = self.report.findings[0]
        self.assertEqual(item.chain, (
            "Demo.app/Contents/MacOS/Demo", "Demo.app/Contents/Frameworks/libA.dylib", BREW))
        self.assertIn("Homebrew", item.detail)
        self.assertIn("install_name_tool -change " + BREW, item.fix)

    def test_homebrew_in_a_plugin_is_an_error(self):
        found = self.check({
            "MacOS/Demo": self.main(),
            "Resources/_ssl.so": fake.thin("bundle", deps=[BREW]),
        })
        self.assertEqual(found, [("error", "external-library", "_ssl.so")])

    def test_own_install_name_is_not_a_dependency(self):
        # "otool -L" prints it first, which fools simple checks.
        self.assertEqual(
            self.check({
                "MacOS/Demo": self.main("@rpath/libssl.3.dylib"),
                "Frameworks/libssl.3.dylib": fake.thin(name=BREW),
            }), [])

    def test_unused_database_plugin_is_a_warning(self):
        found = self.check({
            "MacOS/Demo": self.main(),
            "PlugIns/sqldrivers/libqsqlpsql.dylib": fake.thin(deps=["/opt/homebrew/lib/libpq.5.dylib"]),
        })
        self.assertEqual(found, [("warning", "external-library", "libqsqlpsql.dylib")])

    def test_missing_library(self):
        found = self.check({"MacOS/Demo": self.main("@rpath/libGone.dylib")})
        self.assertEqual(found, [("error", "missing-library", "Demo")])

    def test_missing_library_of_a_plugin_is_a_warning(self):
        found = self.check({
            "MacOS/Demo": self.main(),
            "PlugIns/x.so": fake.thin("bundle", deps=["@rpath/libGone.dylib"]),
        })
        self.assertEqual(found, [("warning", "missing-library", "x.so")])

    def test_weak_links(self):
        self.assertEqual(self.check({
            "MacOS/Demo": self.main(weak=[
                "@rpath/libGone.dylib",
                "/Library/Developer/PrivateFrameworks/X.framework/X",
                "/opt/homebrew/lib/libz.dylib",
            ])}), [("warning", "external-library", "Demo"), ("note", "external-library", "Demo"),
                   ("note", "weak-missing", "Demo")])

    def test_library_found_only_through_a_homebrew_rpath(self):
        found = self.check({"MacOS/Demo": self.main("@rpath/libA.dylib", rpaths=["/opt/homebrew/lib"])})
        self.assertEqual(found, [("error", "external-library", "Demo"), ("note", "leftover-rpath", "Demo")])
        self.assertIn("/opt/homebrew/lib", self.report.findings[0].detail)

    def test_leftover_rpath_is_only_a_note(self):
        found = self.check({
            "MacOS/Demo": self.main("@rpath/libA.dylib", rpaths=["/Users/me/build", RPATH]),
            "Frameworks/libA.dylib": fake.thin(name="@rpath/libA.dylib"),
        })
        self.assertEqual(found, [("note", "leftover-rpath", "Demo")])

    def test_rpath_is_inherited_from_the_loader(self):
        self.assertEqual(self.check({
            "MacOS/Demo": self.main("@rpath/libA.dylib"),
            "Frameworks/libA.dylib": fake.thin(deps=["@rpath/libB.dylib"]),
            "Frameworks/libB.dylib": fake.thin(),
        }), [])

    def test_plugin_uses_rpath_of_the_app(self):
        self.assertEqual(self.check({
            "MacOS/Demo": self.main(),
            "PlugIns/x.so": fake.thin("bundle", deps=["@rpath/libB.dylib"]),
            "Frameworks/libB.dylib": fake.thin(),
        }), [])

    def test_loaded_library_is_matched_by_install_name(self):
        # dyld accepts this: libA is loaded before libB asks for it.
        found = self.check({
            "MacOS/Demo": self.main("@rpath/libA.dylib", "@rpath/libB.dylib"),
            "Frameworks/libA.dylib": fake.thin(name="/build/libA.dylib"),
            "Frameworks/libB.dylib": fake.thin(deps=["/build/libA.dylib"]),
        })
        self.assertEqual(found, [("warning", "load-order", "libB.dylib")])

    def test_swift_runtime_comes_from_the_system(self):
        self.assertEqual(self.check({
            "MacOS/Demo": self.main("@rpath/libswift_Concurrency.dylib", rpaths=["/usr/lib/swift"]),
        }), [])

    def test_relative_path(self):
        found = self.check({"MacOS/Demo": self.main("libA.dylib")})
        self.assertEqual(found, [("error", "relative-path", "Demo")])

    def test_full_path_into_itself(self):
        found = self.check({
            "MacOS/Demo": self.main("/Applications/Demo.app/Contents/Frameworks/libA.dylib",
                                    "/Users/me/out/Demo.app/Contents/Frameworks/libA.dylib"),
            "Frameworks/libA.dylib": fake.thin(),
        })
        self.assertEqual(found, [("error", "external-library", "Demo"), ("warning", "fixed-location", "Demo")])

    def test_symlink_out_of_the_app(self):
        path = os.path.join(self.root, "Demo.app/Contents/Frameworks")
        os.makedirs(path)
        os.symlink("/opt/homebrew/lib/libA.dylib", os.path.join(path, "libA.dylib"))
        found = self.check({"MacOS/Demo": self.main("@rpath/libA.dylib")})
        self.assertEqual(found, [("error", "external-library", "Demo")])
        self.assertIn("symlink", self.report.findings[0].detail)

    def test_framework_symlinks_inside_are_followed(self):
        base = os.path.join(self.root, "Demo.app/Contents/Frameworks/K.framework")
        os.makedirs(base + "/Versions/A")
        os.symlink("A", base + "/Versions/Current")
        os.symlink("Versions/Current/K", base + "/K")
        self.assertEqual(self.check({
            "MacOS/Demo": self.main("@rpath/K.framework/K"),
            "Frameworks/K.framework/Versions/A/K": fake.thin(),
        }), [])

    def test_weak_library_that_is_there_must_load_completely(self):
        # dyld forgives only a missing library itself, not what it needs.
        found = self.check({
            "MacOS/Demo": self.main(weak=["@rpath/libA.dylib"]),
            "Frameworks/libA.dylib": fake.thin(deps=["@rpath/libGone.dylib"]),
        })
        self.assertEqual(found, [("error", "missing-library", "libA.dylib")])

    def test_loader_path_is_not_matched_by_install_name(self):
        found = self.check({
            "MacOS/Demo": self.main("@rpath/libA.dylib", "@rpath/sub/libB.dylib"),
            "Frameworks/libA.dylib": fake.thin(name="@loader_path/libA.dylib"),
            "Frameworks/sub/libB.dylib": fake.thin(deps=["@loader_path/libA.dylib"]),
        })
        self.assertEqual(found, [("error", "missing-library", "libB.dylib")])

    def test_dependency_loop_ends(self):
        self.assertEqual(self.check({
            "MacOS/Demo": self.main("@rpath/libA.dylib"),
            "Frameworks/libA.dylib": fake.thin(deps=["@rpath/libB.dylib"]),
            "Frameworks/libB.dylib": fake.thin(deps=["@rpath/libA.dylib"]),
        }), [])

    def test_ignore(self):
        files = {"MacOS/Demo": self.main(BREW)}
        self.assertEqual(self.check(files, ignore=["/opt/homebrew/*"]), [])
        self.assertEqual(self.report.ignored, 1)
        self.assertEqual(self.check(files, ignore=["*/MacOS/Demo"]), [])
        self.assertEqual(len(self.check(files, ignore=["*/Other"])), 1)


class MinimumMacOS(Case):
    def test_library_needs_newer(self):
        found = self.check({
            "MacOS/Demo": self.main("@rpath/libA.dylib"),
            "Frameworks/libA.dylib": fake.thin(minos=(15, 0)),
        })
        self.assertEqual(found, [("error", "min-macos", "libA.dylib")])
        self.assertIn("macOS 15.0 or later, but the app promises 13.0", self.report.findings[0].detail)

    def test_plugin_and_helper_are_warnings(self):
        found = self.check({
            "MacOS/Demo": self.main(),
            "MacOS/helper": self.main(minos=(14, 0)),
            "PlugIns/x.so": fake.thin("bundle", minos=(26, 0)),
        })
        self.assertEqual(sorted(found), [("warning", "min-macos", "helper"), ("warning", "min-macos", "x.so")])

    def test_apple_silicon_starts_with_11(self):
        self.assertEqual(self.check({"MacOS/Demo": self.main(minos=(11, 0))}, minimum="10.13"), [])

    def test_10_16_is_11(self):
        self.assertEqual(self.check({"MacOS/Demo": self.main(arch="x86_64", minos=(11, 0))}, minimum="10.16"), [])

    def test_extension_may_ask_for_newer(self):
        fake.app(os.path.join(self.root, "Demo.app/Contents/PlugIns"),
                 {"MacOS/W": self.main(minos=(14, 0))}, name="W.appex", executable="W", minimum="14.0")
        self.assertEqual(self.check({"MacOS/Demo": self.main()}), [])

    def test_old_plist_inside_does_not_lower_the_promise(self):
        fake.app(os.path.join(self.root, "Demo.app/Contents/Resources"),
                 {"MacOS/Python": self.main(minos=(11, 0))}, name="Python.app", executable="Python", minimum="10.9")
        self.assertEqual(self.check({"MacOS/Demo": self.main()}), [])

    def test_minimum_by_architecture(self):
        files = {"MacOS/Demo": fake.join({
            "arm64": self.main(minos=(12, 0)), "x86_64": self.main(arch="x86_64", minos=(10, 15))})}
        info = {"LSMinimumSystemVersionByArchitecture": {"arm64": "12.0", "x86_64": "10.15"}}
        self.assertEqual(self.check(files, minimum=None, info=info), [])

    def test_no_minimum_in_plist(self):
        found = self.check({
            "MacOS/Demo": self.main("@rpath/libA.dylib"),
            "Frameworks/libA.dylib": fake.thin(minos=(14, 0)),
        }, minimum=None)
        self.assertEqual(found, [("error", "min-macos", "libA.dylib"), ("note", "no-minimum", "Demo.app")])

    def test_option_overrides_plist(self):
        found = self.check({"MacOS/Demo": self.main()}, min_macos=(12, 0, 0))
        self.assertEqual([item[1] for item in found], ["min-macos", "min-macos"])


class Architectures(Case):
    def universal(self, *deps):
        return fake.fat("executable", deps=deps, rpaths=[RPATH])

    def test_library_without_intel(self):
        found = self.check({
            "MacOS/Demo": self.universal("@rpath/libA.dylib"),
            "Frameworks/libA.dylib": fake.thin(),
        })
        self.assertEqual(found, [("error", "missing-arch", "libA.dylib")])
        self.assertEqual(self.report.findings[0].archs, ("x86_64",))

    def test_required_architecture(self):
        found = self.check({"MacOS/Demo": self.main()}, require_archs=["arm64", "x86_64"])
        self.assertEqual(found, [("error", "missing-arch", "Demo")])

    def test_thin_plugin_is_a_warning(self):
        found = self.check({"MacOS/Demo": self.universal(), "PlugIns/x.so": fake.thin("bundle")})
        self.assertEqual(found, [("warning", "missing-arch", "x.so")])

    def test_separate_files_per_architecture(self):
        self.assertEqual(self.check({
            "MacOS/Demo": self.universal(),
            "Resources/prebuilds/darwin-arm64/a.node": fake.thin("bundle"),
            "Resources/prebuilds/darwin-x64/a.node": fake.thin("bundle", "x86_64"),
            "Resources/b.darwin-arm64.node": fake.thin("bundle"),
            "Resources/b.darwin-x64.node": fake.thin("bundle", "x86_64"),
        }), [])

    def test_unused_half_of_a_universal_library(self):
        # The app is arm64 only, so the Intel half is never loaded.
        self.assertEqual(self.check({
            "MacOS/Demo": self.main("@rpath/libA.dylib"),
            "Frameworks/libA.dylib": fake.join({
                "arm64": fake.thin(), "x86_64": fake.thin(arch="x86_64", deps=["/usr/local/lib/libz.dylib"])}),
        }), [])


class Folders(Case):
    def test_command_line_tools(self):
        fake.write(self.root + "/dist", {
            "bin/good": fake.thin("executable", deps=["@loader_path/../lib/libA.dylib"]),
            "bin/bad": fake.thin("executable", deps=[BREW]),
            "lib/libA.dylib": fake.thin(),
        })
        report = Checker(Tree(self.root + "/dist")).run()
        self.assertEqual([(f.code, f.file) for f in report.findings], [("external-library", "dist/bin/bad")])

    def test_two_apps_are_separate(self):
        fake.app(self.root + "/out", {"MacOS/Demo": self.main("@rpath/libA.dylib")}, name="One.app")
        fake.app(self.root + "/out", {"MacOS/Demo": self.main(), "Frameworks/libA.dylib": fake.thin()}, name="Two.app")
        report = Checker(Tree(self.root + "/out")).run()
        self.assertEqual([(f.code, f.file) for f in report.findings],
                         [("missing-library", "out/One.app/Contents/MacOS/Demo")])

    def test_framework_installed_in_a_fixed_place(self):
        fake.write(self.root + "/P.framework", {
            "P": fake.thin(), "bin/p": fake.thin("executable", deps=["/Library/Frameworks/P.framework/P"])})
        report = Checker(Tree(self.root + "/P.framework")).run()
        self.assertEqual([(f.severity, f.code) for f in report.findings], [("warning", "fixed-location")])

    def test_missing_main_executable(self):
        self.assertEqual(self.check({"MacOS/Other": self.main()})[0][:2], ("error", "missing-executable"))

    def test_script_as_main_executable(self):
        self.assertEqual(self.check({"MacOS/Demo": b"#!/bin/sh\n", "MacOS/real": self.main()}), [])


class Hostile(Case):
    def test_every_truncation_is_handled(self):
        for blob in (self.main(BREW), fake.fat(deps=[BREW])):
            path = os.path.join(self.root, "x")
            for size in list(range(0, min(len(blob), 700))) + [4096, 4100, 4200, 8192, 8200]:
                with open(path, "wb") as handle:
                    handle.write(blob[:size])
                try:
                    read_macho(path)
                except MachOError:
                    pass

    def test_random_damage_never_crashes(self):
        import random
        source = random.Random(1)
        for turn in range(3000):
            blob = bytearray(source.choice([self.main(BREW), fake.fat(deps=[BREW])]))
            for _ in range(source.randint(1, 6)):
                blob[source.randrange(min(len(blob), 400))] = source.randrange(256)
            path = os.path.join(self.root, "x")
            with open(path, "wb") as handle:
                handle.write(blob)
            try:
                read_macho(path)
            except MachOError:
                pass

    def test_damaged_file_is_reported(self):
        found = self.check({"MacOS/Demo": self.main(), "Frameworks/libA.dylib": fake.thin(deps=[BREW])[:60]})
        self.assertEqual(found, [("warning", "damaged-file", "libA.dylib")])

    def test_other_files_with_similar_start(self):
        java = b"\xca\xfe\xba\xbe\0\0\0\x34" + b"\0" * 100
        self.assertEqual(self.check({"MacOS/Demo": self.main(), "Resources/A.class": java,
                                     "Resources/a.o": fake.thin("object")}), [])
        self.assertEqual(self.report.binaries, 1)

    def test_fifo_and_symlink_loop(self):
        folder = os.path.join(self.root, "Demo.app/Contents/Frameworks")
        os.makedirs(folder)
        os.mkfifo(folder + "/pipe.dylib")
        os.symlink("loop.dylib", folder + "/loop.dylib")
        os.symlink("..", folder + "/up")
        found = self.check({"MacOS/Demo": self.main("@rpath/loop.dylib", "@rpath/pipe.dylib")})
        self.assertEqual({item[1] for item in found}, {"missing-library"})

    def test_symlinked_folder_is_not_scanned(self):
        fake.write(self.root + "/secret", {"lib.dylib": fake.thin(deps=[BREW])})
        os.makedirs(self.root + "/Demo.app/Contents")
        os.symlink(self.root + "/secret", self.root + "/Demo.app/Contents/Frameworks")
        found = self.check({"MacOS/Demo": self.main("@rpath/lib.dylib")})
        self.assertEqual(self.report.binaries, 1)
        self.assertEqual(found, [("error", "external-library", "Demo"), ("error", "outside-symlink", "Frameworks")])

    def test_dots_do_not_leave_the_folder(self):
        fake.write(self.root, {"outside.dylib": fake.thin()})
        found = self.check({"MacOS/Demo": self.main("@executable_path/../../../outside.dylib")})
        self.assertEqual(found, [("error", "missing-library", "Demo")])
        self.assertNotIn(self.root, str(self.report))

    def test_leaving_and_coming_back_is_fine(self):
        self.assertEqual(self.check({
            "MacOS/Demo": self.main("@executable_path/../../../Demo.app/Contents/Frameworks/libA.dylib"),
            "Frameworks/libA.dylib": fake.thin(),
        }), [])

    def test_disguised_system_path(self):
        self.assertEqual(self.check({"MacOS/Demo": self.main("/usr/lib/../local/lib/libA.dylib")}),
                         [("error", "external-library", "Demo")])

    def test_bad_plists(self):
        for data in (b"", b"garbage", b"bplist00" + b"\xff" * 40, b"<plist><array/></plist>",
                     b'<?xml version="1.0"?><!DOCTYPE p [<!ENTITY a "b">]><plist><dict/></plist>'):
            self.check({"MacOS/Demo": self.main(), "Info.plist": data})
        self.check({"MacOS/Demo": self.main()}, info={"LSMinimumSystemVersionByArchitecture": "x"})

    def test_executable_name_cannot_escape(self):
        fake.write(self.root, {"evil": fake.thin("executable")})
        path = fake.app(self.root, {"MacOS/Demo": self.main()}, executable="../../../evil")
        report = Checker(Tree(path)).run()
        self.assertEqual(report.findings[0].code, "missing-executable")


class Small(unittest.TestCase):
    def test_versions(self):
        self.assertEqual(parse_version("13"), (13, 0, 0))
        self.assertEqual(parse_version("10.16"), (11, 0, 0))
        self.assertEqual(parse_version("10.15.7"), (10, 15, 7))
        for bad in ("", "x", "13.0b", None, 13, "1.2.3.4"):
            self.assertIsNone(parse_version(bad))

    def test_system_paths(self):
        self.assertEqual(clean("//usr/lib/x"), "/usr/lib/x")
        self.assertTrue(is_system("/usr/lib/libz.1.dylib"))
        self.assertFalse(is_system("/usr/library/x"))
        self.assertTrue(system_has("/usr/lib/libc++.1.dylib"))
        self.assertFalse(system_has("/usr/lib/libssl.3.dylib"))
        self.assertFalse(system_has("/usr/lib/swift/libfoo.dylib"))


if __name__ == "__main__":
    unittest.main()
