"""The command line: output, exit codes, hostile names."""

import json
import os
import subprocess
import sys
import tempfile
import unittest

import fake

BREW = "/opt/homebrew/lib/libA.dylib"
SOURCE = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src")


class Cli(unittest.TestCase):
    def setUp(self):
        holder = tempfile.TemporaryDirectory()
        self.addCleanup(holder.cleanup)
        self.root = os.path.realpath(holder.name)

    def run_it(self, *args, **options):
        env = dict(os.environ, PYTHONPATH=SOURCE, PYTHONDONTWRITEBYTECODE="1", **options)
        return subprocess.run([sys.executable, "-m", "dylibcheck", *args], stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, env=env, cwd=self.root, universal_newlines=True)

    def app(self, *deps, **options):
        weak = options.pop("weak", ())
        return fake.app(self.root, dict({
            "MacOS/Demo": fake.thin("executable", deps=deps, weak=weak)}, **options.pop("files", {})), **options)

    def test_exit_codes(self):
        good = self.app(name="Good.app")
        bad = self.app(BREW, name="Bad.app")
        warn = self.app(weak=[BREW], name="Warn.app")
        os.mkdir(self.root + "/empty")
        for args, code in (
            ([good], 0), ([bad], 1), ([warn], 0), ([warn, "--strict"], 1),
            ([self.root + "/empty"], 2), ([self.root + "/none.app"], 2), (["--min-macos", "x", good], 2),
            ([bad, "--ignore", "/opt/homebrew/*"], 0), ([good, "--require-arch", "arm64,x86_64"], 1),
        ):
            self.assertEqual(self.run_it(*args).returncode, code, args)

    def test_trailing_slash_and_relative_path(self):
        self.app(BREW)
        self.assertIn("Checked Demo.app:", self.run_it("Demo.app/").stdout)

    def test_json(self):
        self.app(BREW)
        done = self.run_it("Demo.app", "--json", "--json-file", "out.json")
        data = json.loads(done.stdout)
        self.assertEqual((data["ok"], data["errors"], data["schema"]), (False, 1, 1))
        self.assertEqual(data["findings"][0]["dependency"], BREW)
        with open(os.path.join(self.root, "out.json")) as handle:
            self.assertEqual(json.load(handle), data)
        self.assertNotIn(self.root, done.stdout)

    def test_report_is_never_written_into_the_app(self):
        self.app(BREW)
        done = self.run_it("Demo.app", "--json-file", "Demo.app/Contents/out.json")
        self.assertEqual(done.returncode, 2)
        self.assertFalse(os.path.exists(self.root + "/Demo.app/Contents/out.json"))

    def test_hostile_names_are_only_text(self):
        evil = "\x1b[2J$(touch pwned)`touch pwned`;touch pwned\n::error::fake\u202e'.dylib"
        self.app("/opt/homebrew/lib/" + evil, files={
            "Frameworks/" + evil.replace("/", ""): fake.thin(deps=["/usr/local/lib/a b'$(touch pwned).dylib"])})
        for extra in ([], ["--github"], ["-v"], ["--json"]):
            done = self.run_it("Demo.app", *extra)
            self.assertEqual(done.returncode, 1, done.stderr)
            self.assertNotIn("\x1b", done.stdout)
            self.assertNotIn("\u202e", done.stdout)
            for line in done.stdout.splitlines():
                self.assertFalse(line.strip().startswith("::error::fake"), line)
        self.assertEqual(os.listdir(self.root), ["Demo.app"])

    def test_name_that_is_not_utf8(self):
        self.app("/opt/homebrew/lib/lib\udcff.dylib")
        for encoding in ("utf-8", "ascii"):
            done = self.run_it("Demo.app", PYTHONIOENCODING=encoding)
            self.assertEqual(done.returncode, 1, done.stderr)
            self.assertIn("lib\\xff.dylib", done.stdout)
        self.assertEqual(self.run_it("Demo.app", "--json").returncode, 1)

    def test_github_annotations(self):
        self.app(BREW)
        lines = [x for x in self.run_it("Demo.app", "--github").stdout.splitlines() if x.startswith("::")]
        self.assertEqual(len(lines), 1)
        self.assertTrue(lines[0].startswith("::error title=dylibcheck: external-library::"))

    def test_long_lists_are_short_by_default(self):
        self.app(files={"PlugIns/%02d.so" % n: fake.thin("bundle", deps=[BREW]) for n in range(20)})
        self.assertIn("and 15 more", self.run_it("Demo.app").stdout)
        self.assertNotIn("more", self.run_it("Demo.app", "-v").stdout)

    def test_unreadable_folder_is_mentioned(self):
        path = self.app(files={"Frameworks/libA.dylib": fake.thin()})
        os.chmod(path + "/Contents/Frameworks", 0)
        try:
            done = self.run_it("Demo.app")
        finally:
            os.chmod(path + "/Contents/Frameworks", 0o755)
        if os.getuid():
            self.assertIn("Could not be read", done.stdout)


if __name__ == "__main__":
    unittest.main()
