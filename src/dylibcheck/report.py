"""Turns the findings into text, JSON and GitHub annotations."""

from __future__ import annotations

import json
import textwrap
from collections import OrderedDict
from typing import Dict, List

from . import __version__
from .checks import ERROR, NOTE, WARNING, Finding, Report

SCHEMA = 1
SHOWN = 5
_COLORS = {ERROR: "31", WARNING: "33", NOTE: "36", "ok": "32"}


def safe(text: str) -> str:
    """Make a file name harmless for a terminal or a build log.

    Control characters, escape sequences, text-direction marks and broken
    UTF-8 are shown as \\x.. codes.
    """
    return "".join(
        char if char.isprintable() else char.encode("unicode_escape", "backslashreplace").decode()
        if not 0xDC80 <= ord(char) <= 0xDCFF
        else "\\x%02x" % (ord(char) - 0xDC00)
        for char in text
    )


def count(number: int, word: str, plural: str = "") -> str:
    return "%d %s" % (number, word if number == 1 else plural or word + "s")


def totals(report: Report) -> Dict[str, int]:
    return {
        level: sum(1 for item in report.findings if item.severity == level)
        for level in (ERROR, WARNING, NOTE)
    }


def failed(report: Report, strict: bool) -> bool:
    number = totals(report)
    return bool(number[ERROR] or (strict and number[WARNING]))


def as_json(report: Report, target: str, strict: bool) -> str:
    number = totals(report)
    data = OrderedDict(
        [
            ("schema", SCHEMA),
            ("dylibcheck", __version__),
            ("target", target),
            ("ok", not failed(report, strict)),
            ("binaries", report.binaries),
            ("architectures", report.archs),
            ("min_macos", report.min_macos),
            ("errors", number[ERROR]),
            ("warnings", number[WARNING]),
            ("notes", number[NOTE]),
            ("ignored", report.ignored),
            ("findings", [item._asdict() for item in report.findings]),
        ]
    )
    return json.dumps(data, indent=2)


def as_text(report: Report, target: str, strict: bool, verbose: bool, color: bool) -> str:
    def paint(text: str, name: str) -> str:
        return "\033[1;%sm%s\033[0m" % (_COLORS[name], text) if color else text

    about = [count(report.binaries, "binary", "binaries")]
    if report.archs:
        about.append(" + ".join(report.archs))
    if report.min_macos:
        about.append("macOS %s or later" % report.min_macos)
    lines = ["Checked %s: %s" % (safe(target), ", ".join(about)), ""]

    groups: "OrderedDict[tuple, List[Finding]]" = OrderedDict()
    for item in report.findings:
        if item.severity != NOTE or verbose:
            groups.setdefault((item.severity, item.code, item.title), []).append(item)
    for (severity, code, title), items in groups.items():
        label = paint(severity.upper(), severity)
        lines.append("%s  %s  [%s]" % (label, safe(title), code))
        reasons: "OrderedDict[str, List[Finding]]" = OrderedDict()
        for item in items:
            reasons.setdefault(item.detail, []).append(item)
        for detail, same in reasons.items():
            shown = same if verbose else same[:SHOWN]
            for item in shown:
                where = safe(item.file)
                if item.archs and len(report.archs) > 1:
                    where += " (%s)" % ", ".join(item.archs)
                lines.append("  in    " + where)
                if len(item.chain) > 2:
                    path = "\n        -> ".join(safe(name) for name in item.chain)
                    lines.append("  path  " + path)
            if len(same) > len(shown):
                lines.append("        and %d more, see --verbose" % (len(same) - len(shown)))
            lines += _wrap("  why   ", detail)
        lines += _wrap("  fix   ", items[0].fix)
        lines.append("")

    number = totals(report)
    parts = [count(number[ERROR], "error"), count(number[WARNING], "warning")]
    if number[NOTE]:
        parts.append(count(number[NOTE], "note") + ("" if verbose else " (see --verbose)"))
    if report.ignored:
        parts.append("%d ignored" % report.ignored)
    if failed(report, strict):
        verdict = paint("NOT READY", ERROR)
    else:
        verdict = paint("OK", "ok")
    lines.append("%s: %s" % (verdict, ", ".join(parts)))
    return "\n".join(lines)


def _wrap(label: str, text: str) -> List[str]:
    # Commands stay on one line, so that they can be copied.
    return textwrap.wrap(
        safe(text), 92, initial_indent=label, subsequent_indent=" " * 8,
        break_long_words=False, break_on_hyphens=False,
    ) if "install_name_tool -change" not in text else [label + safe(text)]


def as_github(report: Report) -> str:
    """Workflow commands that GitHub shows as annotations."""
    names = {ERROR: "error", WARNING: "warning", NOTE: "notice"}
    lines = []
    for item in report.findings:
        if item.severity == NOTE:
            continue
        title = "dylibcheck: " + item.code
        text = "%s. In %s. %s" % (item.title, item.file, item.detail)
        lines.append("::%s title=%s::%s" % (names[item.severity], title, _escape(safe(text))))
    return "\n".join(lines)


def _escape(text: str) -> str:
    return text.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")
