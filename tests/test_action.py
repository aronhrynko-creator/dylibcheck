"""Runs the shell step of action.yml the way GitHub does."""

import os
import shutil
import subprocess
import tempfile
import textwrap
import unittest

import fake

HOME = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


@unittest.skipUnless(shutil.which("bash") and shutil.which("python3"), "needs bash")
class Action(unittest.TestCase):
    def setUp(self):
        holder = tempfile.TemporaryDirectory()
        self.addCleanup(holder.cleanup)
        self.root = os.path.realpath(holder.name)
        with open(os.path.join(HOME, "action.yml")) as handle:
            self.script = textwrap.dedent(handle.read().split("run: |\n")[1])

    def run_it(self, path, **inputs):
        names = ("MIN_MACOS", "REQUIRE_ARCH", "IGNORE", "STRICT", "JSON_FILE")
        env = dict(os.environ, GITHUB_ACTION_PATH=HOME, INPUT_PATH=path)
        env.update({"INPUT_" + name: inputs.get(name, "") for name in names})
        bash = "/bin/bash" if os.path.exists("/bin/bash") else "bash"
        return subprocess.run([bash, "--noprofile", "--norc", "-eo", "pipefail", "-c", self.script],
                              env=env, cwd=self.root, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                              universal_newlines=True)

    def test_good_and_bad(self):
        main = fake.thin("executable")
        fake.app(self.root, {"MacOS/Demo": main}, name="My App.app")
        bad = {"MacOS/Demo": fake.thin("executable", deps=["/opt/homebrew/lib/a.dylib", "/usr/local/b.dylib"])}
        fake.app(self.root, bad, name="Bad.app")
        self.assertEqual(self.run_it("My App.app").returncode, 0)
        done = self.run_it("Bad.app")
        self.assertEqual((done.returncode, done.stdout.count("::error ")), (1, 2), done.stdout)
        self.assertEqual(self.run_it("Bad.app", IGNORE="/opt/homebrew/*\n/usr/local/*\n").returncode, 0)
        self.assertEqual(self.run_it("My App.app", REQUIRE_ARCH="x86_64").returncode, 1)
        self.assertEqual(self.run_it("My App.app", JSON_FILE="r.json", STRICT="true").returncode, 0)
        self.assertTrue(os.path.exists(self.root + "/r.json"))

    def test_inputs_are_not_shell_code(self):
        evil = "$(touch pwned)`touch pwned`\";touch pwned;'"
        self.assertEqual(self.run_it(evil, MIN_MACOS=evil, IGNORE=evil).returncode, 2)
        self.assertEqual(self.run_it("--help; touch pwned").returncode, 2)
        self.assertEqual(os.listdir(self.root), [])

    def test_repository_cannot_replace_modules(self):
        fake.app(self.root, {"MacOS/Demo": fake.thin("executable")})
        fake.write(self.root, {"json.py": b"raise SystemExit(9)", "dylibcheck/__init__.py": b"raise SystemExit(9)"})
        self.assertEqual(self.run_it("Demo.app").returncode, 0)


if __name__ == "__main__":
    unittest.main()
