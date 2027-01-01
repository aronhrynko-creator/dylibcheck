# dylibcheck

Checks the libraries of a Mac app, the macOS version they need and their architectures (arm64, Intel), so you know before a release whether the app will start on somebody else's Mac.

English · [Русский](README.ru.md)

Your app works on your Mac and crashes on every other one. Usually the reason is one of these:

- It still loads a library from Homebrew or from your build folder. Your Mac has that file, other Macs do not.
- It promises macOS 13, but one library inside was built for macOS 15.
- The app is universal, but one library has no Intel part.

dylibcheck finds all three in a second or two. It only reads the files. It never starts the app and never changes it.

## Example

`PhotoBox.app` is a small sample with all three mistakes. You can build it yourself with `python3 tests/make_samples.py samples`.

```
$ dylibcheck PhotoBox.app
Checked PhotoBox.app: 4 binaries, arm64 + x86_64, macOS 13.0 or later

ERROR  Library outside the app: /opt/homebrew/opt/tesseract/lib/libtesseract.5.dylib  [external-library]
  in    PhotoBox.app/Contents/Frameworks/libscan.dylib (arm64, x86_64)
  path  PhotoBox.app/Contents/MacOS/PhotoBox
        -> PhotoBox.app/Contents/Frameworks/libscan.dylib
        -> /opt/homebrew/opt/tesseract/lib/libtesseract.5.dylib
  why   It comes from Homebrew. On a Mac without it: the app will not start.
  fix   Copy the library into the app. Point the link to the copy: install_name_tool -change /opt/homebrew/opt/tesseract/lib/libtesseract.5.dylib @rpath/libtesseract.5.dylib PhotoBox.app/Contents/Frameworks/libscan.dylib. Then sign the app again.

ERROR  Needs a newer macOS than the app promises  [min-macos]
  in    PhotoBox.app/Contents/Frameworks/libheif.dylib (arm64, x86_64)
  why   Built for macOS 15.0 or later, but the app promises 13.0. On an older Mac it can
        crash at start.
  fix   Rebuild with MACOSX_DEPLOYMENT_TARGET=13.0, or raise LSMinimumSystemVersion.

ERROR  No x86_64 code in a library the app needs  [missing-arch]
  in    PhotoBox.app/Contents/Frameworks/libraw.dylib (x86_64)
  why   libraw.dylib is needed on x86_64, but contains only arm64. The app will not start.
  fix   Build this library for x86_64 too and join the results with lipo -create.

NOT READY: 3 errors, 0 warnings
```

## Use it

You need Python 3.9 or later. There is nothing else to install.

```bash
git clone https://github.com/aronhrynko-creator/dylibcheck
python3 dylibcheck/run.py MyApp.app
```

To get the `dylibcheck` command: `pipx install git+https://github.com/aronhrynko-creator/dylibcheck`.

```bash
dylibcheck MyApp.app                                # an app
dylibcheck MyApp.dmg                                # a disk image
dylibcheck dist/                                    # a folder with programs and libraries
dylibcheck MyApp.app --require-arch arm64,x86_64    # must be universal
dylibcheck MyApp.app --min-macos 12.0               # also compare Info.plist with your promise
dylibcheck MyApp.app --ignore '*/sqldrivers/*'      # skip files or libraries by pattern
dylibcheck MyApp.app --json                         # for other programs
```

| Exit code | Meaning |
|---|---|
| 0 | No errors. There can be warnings; `--strict` turns them into a failure |
| 1 | Problems found |
| 2 | Could not check: wrong path, damaged image, nothing to check |

## GitHub Action

```yaml
permissions:
  contents: read

steps:
  # ... build the app ...
  - uses: aronhrynko-creator/dylibcheck@v0.1.0
    with:
      path: build/MyApp.app
      require-arch: arm64,x86_64
```

Other inputs: `min-macos`, `ignore` (one pattern per line), `strict`, `json-file`. The action needs no secrets. An `.app` can be checked on Linux runners too, a `.dmg` only on macOS.

## What it reports

| Code | Level | Meaning |
|---|---|---|
| `external-library` | error | A library is loaded from outside the app: Homebrew, MacPorts, a user folder and so on |
| `missing-library` | error | The library is not in the app, or is not where macOS will look |
| `min-macos` | error | A part was built for a newer macOS than the app promises |
| `missing-arch` | error | A library lacks an architecture that the app has |
| `relative-path` | error | The library path depends on the current folder |
| `no-system-library` | error | The path belongs to macOS, but macOS has no such library |
| `outside-symlink` | error | A library or plug-in in the app is a symlink to somewhere else (a warning for other files) |
| `missing-executable` | error | Info.plist names a main program that is not there |
| `load-order` | warning, note | The path is wrong, but the library is loaded earlier. A note if only the app itself can arrange that |
| `fixed-location` | warning | Works only while the app stays in one folder |
| `damaged-file`, `unreadable` | warning | This part was not checked |
| `leftover-rpath`, `no-minimum` | note | Worth cleaning up |
| `weak-missing` | note | An optional library is not in the app |
| `not-checked` | note | The minimum version of Mac Catalyst and iOS code is not compared |

Notes never fail the check. They are counted in the last line and shown with `--verbose`.

Plug-ins and helper programs are not needed to start the app, so most of their problems are warnings. A library from Homebrew is an error there too, because that feature will not work for your users. A plug-in passes if at least one program in the app can load it completely. Two exceptions: weak links, and the Qt database plug-ins in `sqldrivers`, which many apps ship and never use.

## Why not just `otool -L | grep homebrew`?

That works until the first false alarm or the first miss:

- `otool -L` prints a library's own name first. A leftover Homebrew path there is harmless.
- `@rpath` is resolved with the run paths of the whole chain, not of one file.
- A library that is already loaded satisfies a later request by name, even if the path is wrong.
- A weak link may point to nothing, but a weak library that is there must load completely.
- An `x86_64h` library does not help an `x86_64` program: under Rosetta it is refused.
- Apple Silicon starts with macOS 11, so an app that promises 10.13 is fine.

dylibcheck follows these rules. Its tests build hundreds of random apps, start them, and compare the result with the prediction.

## Limits

- It is not a replacement for a test on a clean Mac, and not for Apple's notarization.
- Libraries that the app opens by a path built at run time (`dlopen`) cannot be seen. If the file is inside the app, its own links are still checked.
- A newer "built for" version does not always mean a crash. It means nobody promised that it works.
- System libraries are compared only with the Mac that runs the check, not with older macOS versions. On Linux they are not checked.
- If a plug-in counts on the app to open another library first, that is only a note: the order cannot be seen from outside.
- Files packed inside other files (zip, asar, one-file PyInstaller programs) are not opened.
- It does not fix anything. It prints the command, you decide.

## Safety

- No network, no administrator rights, no data collection, nothing stored.
- The Mach-O parser is written from scratch in Python. Only `hdiutil`, the macOS disk image tool, is started, and only for a `.dmg`.
- A `.dmg` is opened read-only, without opening a Finder window, and is always closed again, also after an error or Ctrl-C (only a forced kill can prevent that). If it was attached already, it stays attached.
- Encrypted images are refused. Images with a license agreement need `--accept-license`.
- Symlinks and `..` that lead out of the app are reported, not followed. Outside the app, only the system library folders are looked at, to see whether a library exists.
- Strange file names are printed as harmless text.

## Tests

```bash
python3 tests/run_all.py
```

Parts that need macOS and clang are skipped on other systems.

## License

[MIT](LICENSE)
