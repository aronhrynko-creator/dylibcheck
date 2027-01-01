"""Command line."""

from __future__ import annotations

import argparse
import os
import signal
import sys
from typing import List, Optional

from . import __version__
from .checks import Checker, Report
from .dmg import DmgError, looks_like_dmg, mounted
from .report import as_github, as_json, as_text, failed, safe
from .tree import Tree, parse_version

OK, PROBLEMS, CANNOT_CHECK = 0, 1, 2
ARCHS = ("arm64", "x86_64")


class CannotCheck(Exception):
    pass


def _version(text: str):
    version = parse_version(text)
    if version is None:
        raise argparse.ArgumentTypeError("%r is not a macOS version such as 13.0" % text)
    return version


def _archs(text: str) -> List[str]:
    names = [name.strip() for name in text.split(",") if name.strip()]
    for name in names:
        if name not in ARCHS:
            raise argparse.ArgumentTypeError("use arm64, x86_64 or arm64,x86_64")
    return names


def parser() -> argparse.ArgumentParser:
    result = argparse.ArgumentParser(
        prog="dylibcheck",
        description="Check before a release that a Mac app will start on other Macs: "
        "no libraries outside the app, no part that needs a newer macOS than promised, "
        "no missing architecture. The app is only read, never started or changed.",
        epilog="Exit code: 0 ready, 1 problems found, 2 could not check.",
    )
    result.add_argument("path", help="an .app, a folder or a .dmg")
    result.add_argument(
        "--min-macos", type=_version, metavar="VERSION",
        help="oldest macOS you support (Info.plist is checked against it too)",
    )
    result.add_argument(
        "--require-arch", type=_archs, default=[], metavar="ARCHS",
        help="architectures the app must have, for example arm64,x86_64",
    )
    result.add_argument(
        "--ignore", action="append", default=[], metavar="PATTERN",
        help="skip findings whose file or library matches, for example "
        "'*/sqldrivers/*' (can be repeated)",
    )
    result.add_argument("--strict", action="store_true", help="fail on warnings too")
    result.add_argument("--json", action="store_true", help="print JSON instead of text")
    result.add_argument("--json-file", metavar="FILE", help="also save the JSON report here")
    result.add_argument(
        "--github", action="store_true", help="also print annotations for GitHub Actions"
    )
    result.add_argument("-v", "--verbose", action="store_true", help="show notes and full lists")
    result.add_argument(
        "--accept-license", action="store_true",
        help="agree to the license that a .dmg shows when it is opened",
    )
    result.add_argument("--version", action="version", version="dylibcheck " + __version__)
    return result


def check(args: argparse.Namespace) -> Report:
    path = args.path
    if not os.path.exists(path):
        raise CannotCheck("there is no such file or folder: %s" % path)
    if os.path.isdir(path):
        report = _check_folder(args, path)
    elif os.path.isfile(path) and looks_like_dmg(path):
        with mounted(path, args.accept_license) as folders:
            report = _join([_check_folder(args, folder, folder) for folder in folders])
    else:
        raise CannotCheck("pass an .app, a folder or a .dmg")
    if not report.binaries:
        raise CannotCheck("no Mac programs or libraries were found in %s" % path)
    return report


def _check_folder(args: argparse.Namespace, path: str, base: Optional[str] = None) -> Report:
    tree = Tree(path, base)
    return Checker(tree, args.min_macos, args.require_arch, args.ignore).run()


def _join(reports: List[Report]) -> Report:
    first = reports[0]
    for other in reports[1:]:
        first = Report(
            first.findings + other.findings,
            first.ignored + other.ignored,
            first.binaries + other.binaries,
            sorted(set(first.archs) | set(other.archs)),
            first.min_macos or other.min_macos,
        )
    return first


def is_inside(path: str, folder: str) -> bool:
    return path == folder or path.startswith(folder.rstrip(os.sep) + os.sep)


def _stop(number: int, _frame: object) -> None:
    # An exception, so that an open .dmg is detached on the way out.
    raise SystemExit(128 + number)


def main(argv: Optional[List[str]] = None) -> int:
    args = parser().parse_args(argv)
    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGHUP, _stop)
    try:
        report = check(args)
        target = os.path.basename(os.path.abspath(args.path)) or "/"
        if args.json_file:
            place = os.path.realpath(args.json_file)
            if is_inside(place, os.path.realpath(args.path)):
                raise CannotCheck("--json-file must be outside the checked app")
            with open(place, "w", encoding="utf-8") as handle:
                handle.write(as_json(report, target, args.strict) + "\n")
        if args.json:
            _print(as_json(report, target, args.strict))
        else:
            color = sys.stdout.isatty() and "NO_COLOR" not in os.environ
            _print(as_text(report, target, args.strict, args.verbose, color))
        if args.github:
            text = as_github(report)
            if text:
                _print(text, sys.stderr if args.json else sys.stdout)
        return PROBLEMS if failed(report, args.strict) else OK
    except (CannotCheck, DmgError) as error:
        message = str(error)
    except KeyboardInterrupt:
        message = "interrupted"
    except BrokenPipeError:
        # The reader (head, less) went away: the verdict was not delivered.
        os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
        return CANNOT_CHECK
    except OSError as error:
        message = "%s: %s" % (error.filename or args.path, error.strerror)
    print("dylibcheck: " + safe(message), file=sys.stderr)
    return CANNOT_CHECK


def _print(text: str, stream=None) -> None:
    stream = stream or sys.stdout
    encoding = stream.encoding or "ascii"
    stream.write(text.encode(encoding, "backslashreplace").decode(encoding) + "\n")
    stream.flush()
