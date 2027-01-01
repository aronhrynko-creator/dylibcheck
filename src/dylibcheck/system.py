"""What macOS itself provides. Only system folders are looked at from here."""

from __future__ import annotations

import ctypes
import os
import platform
import posixpath
import re
import sys
from typing import Optional, Tuple

from .macho import Version, normalize

SYSTEM_PREFIXES = ("/System/", "/usr/lib/", "/Library/Apple/")
# dyld also looks here; some system libraries live only in this volume.
CRYPTEX = "/System/Volumes/Preboot/Cryptexes/OS"
# Libraries every Mac has in /usr/lib, for lookups that go through an rpath.
SYSTEM_LIBRARIES = re.compile(
    r"^(libc\+\+|libc\+\+abi|libSystem|libobjc|libz|libbz2|liblzma|libiconv|libcharset"
    r"|libxml2|libxslt|libexslt|libsqlite3|libcurl|libresolv|libffi|libncurses|libedit"
    r"|libpam|libcups|libarchive|libexpat)(\.[0-9A-Za-z]+)*\.dylib$"
)


def clean(path: str) -> str:
    """Lexically normalize an absolute path, so /usr/lib/../local is not system."""
    path = posixpath.normpath(path)
    return "/" + path.lstrip("/") if path.startswith("/") else path


def is_system(path: str) -> bool:
    return path.startswith(SYSTEM_PREFIXES)


def system_has(path: str) -> bool:
    """Would a typical Mac provide this path? Works on any computer."""
    if path.startswith("/usr/lib/swift/"):
        return posixpath.basename(path).startswith("libswift")
    if path.startswith("/usr/lib/"):
        return bool(SYSTEM_LIBRARIES.match(posixpath.basename(path)))
    return is_system(path)


def _this_mac() -> Optional[Tuple[Version, str]]:
    """Version and processor of this Mac; None on other systems."""
    if sys.platform != "darwin":
        return None
    try:
        numbers = [int(part) for part in platform.mac_ver()[0].split(".")[:3]]
    except ValueError:
        return None
    major, minor, patch = (numbers + [0, 0, 0])[:3]
    return normalize((major, minor, patch)), platform.machine()


def _shared_cache():
    # Most system libraries are not files: they live in the dyld shared cache.
    try:
        function = ctypes.CDLL(None)._dyld_shared_cache_contains_path
    except (AttributeError, OSError, TypeError):
        return None
    function.restype = ctypes.c_bool
    function.argtypes = [ctypes.c_char_p]
    return function


THIS_MAC = _this_mac()
_CACHE = _shared_cache() if THIS_MAC else None


def this_mac_has(path: str) -> bool:
    """Does this very Mac provide the system library? True if it is unknown."""
    if _CACHE is None or "\0" in path:
        return True
    return os.path.exists(path) or os.path.exists(CRYPTEX + path) or _CACHE(os.fsencode(path))
