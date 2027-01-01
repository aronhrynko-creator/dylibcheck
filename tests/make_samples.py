"""Builds two sample apps with clang: one good, one with three typical mistakes.

Usage: python3 tests/make_samples.py FOLDER
"""

import os
import subprocess
import sys
import tempfile

import fake

BREW = "/opt/homebrew/opt/tesseract/lib/libtesseract.5.dylib"
BOTH = ("arm64", "x86_64")


def build(root, name, broken):
    app = fake.app(root, {}, name=name + ".app", executable=name)
    libs = app + "/Contents/Frameworks/"
    os.makedirs(libs)
    os.makedirs(app + "/Contents/MacOS")
    with tempfile.TemporaryDirectory() as temp:

        def clang(code, out, *args, archs=BOTH, minimum="13.0"):
            source = os.path.join(temp, "code.c")
            with open(source, "w") as handle:
                handle.write(code)
            flags = [flag for arch in archs for flag in ("-arch", arch)]
            subprocess.run(["clang", *flags, "-mmacosx-version-min=" + minimum, source,
                            "-o", out, *args], check=True)

        def library(function, out, *args, install_name=None, **options):
            install_name = install_name or "@rpath/" + os.path.basename(out)
            code = "int %s(void) { return 0; }" % function
            clang(code, out, "-dynamiclib", "-install_name", install_name, *args, **options)

        tesseract = (temp if broken else libs) + "/libtesseract.5.dylib"
        library("ocr", tesseract, install_name=BREW if broken else None)
        library("scan", libs + "libscan.dylib", "-Wl,-needed_library," + tesseract)
        library("heif", libs + "libheif.dylib", minimum="15.0" if broken else "13.0")
        library("raw", libs + "libraw.dylib")
        clang("int main(void) { return 0; }", app + "/Contents/MacOS/" + name,
              "-Wl,-rpath,@executable_path/../Frameworks",
              *["-Wl,-needed_library," + libs + lib
                for lib in ("libscan.dylib", "libheif.dylib", "libraw.dylib")])
        if broken:
            library("raw", libs + "libraw.dylib", archs=("arm64",))


if __name__ == "__main__":
    os.makedirs(sys.argv[1], exist_ok=True)
    build(os.path.abspath(sys.argv[1]), "Good", False)
    build(os.path.abspath(sys.argv[1]), "PhotoBox", True)
