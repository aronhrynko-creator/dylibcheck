"""Opens a .dmg read-only and always closes it again (macOS only)."""

from __future__ import annotations

import contextlib
import os
import plistlib
import signal
import subprocess
import sys
import tempfile
import threading
import time
from typing import Iterator, List, Optional

HDIUTIL = "/usr/bin/hdiutil"
ATTACH_TIMEOUT = 600
COMMAND_TIMEOUT = 60


class DmgError(Exception):
    pass


def looks_like_dmg(path: str) -> bool:
    if path.lower().endswith(".dmg"):
        return True
    try:
        with open(path, "rb") as handle:
            handle.seek(-512, os.SEEK_END)
            return handle.read(4) == b"koly"
    except OSError:
        return False


def _hdiutil(*args: str, timeout: int = COMMAND_TIMEOUT) -> dict:
    """Run hdiutil with a fixed argument list: no shell, no questions asked."""
    try:
        done = subprocess.run(
            [HDIUTIL, *args],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=timeout,
            start_new_session=True,  # Ctrl-C must not kill a detach half-way
        )
    except subprocess.TimeoutExpired:
        raise DmgError("hdiutil %s did not finish in %d seconds" % (args[0], timeout))
    except OSError as error:
        raise DmgError("cannot run hdiutil: %s" % error.strerror)
    if done.returncode != 0:
        lines = done.stderr.decode("utf-8", "replace").strip().splitlines()
        raise DmgError(lines[-1] if lines else "hdiutil %s failed" % args[0])
    try:
        result = plistlib.loads(done.stdout) if done.stdout.strip() else {}
    except Exception:
        raise DmgError("hdiutil gave an answer that cannot be read")
    return result if isinstance(result, dict) else {}


def _entities(image: dict) -> List[dict]:
    return [item for item in image.get("system-entities", []) if isinstance(item, dict)]


def _mounts(image: dict) -> List[str]:
    return [item["mount-point"] for item in _entities(image) if item.get("mount-point")]


def _attached(path: str) -> List[dict]:
    images = _hdiutil("info", "-plist").get("images", [])
    return [
        image
        for image in images
        if os.path.realpath(str(image.get("image-path", ""))) == path
    ]


@contextlib.contextmanager
def _no_interruptions() -> Iterator[None]:
    if threading.current_thread() is not threading.main_thread():
        yield
        return
    signals = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)
    old = [(number, signal.signal(number, signal.SIG_IGN)) for number in signals]
    try:
        yield
    finally:
        for number, handler in old:
            signal.signal(number, handler)


@contextlib.contextmanager
def mounted(path: str, accept_license: bool = False) -> Iterator[List[str]]:
    """Yield the folders where the volumes of the image can be read."""
    if sys.platform != "darwin":
        raise DmgError("a .dmg can be opened only on macOS; pass the .app or a folder")
    path = os.path.realpath(path)  # absolute, so it can never look like an option
    # Opened by somebody else, so it is not ours to close.
    already = _attached(path)
    folders = [folder for image in already for folder in _mounts(image)]
    if folders:
        yield folders
        return
    if _hdiutil("isencrypted", "-plist", path).get("encrypted"):
        raise DmgError("the image is encrypted; open it yourself and pass the .app")
    if not accept_license:
        properties = _hdiutil("imageinfo", "-plist", path).get("Properties", {})
        if properties.get("Software License Agreement"):
            raise DmgError(
                "the image shows a license agreement; read it, then use --accept-license, "
                "or open the image yourself and pass the .app"
            )
    with tempfile.TemporaryDirectory(prefix="dylibcheck-") as holder:
        holder = os.path.realpath(holder)
        device = None
        try:
            options = ["-readonly", "-nobrowse", "-noautoopen", "-plist"]
            image = _attach(path, options + ["-mountrandom", holder], accept_license)
            folders = _mounts(image)
            if not already and (_is_ours(image, holder) or not folders):
                device = _device(image)
            if not folders:
                raise DmgError("there is no volume that macOS can read in this image")
            yield folders
        finally:
            with _no_interruptions():
                if already:
                    _unmount(path, holder)
                else:
                    _close(path, holder, device)


def _is_ours(image: dict, holder: str) -> bool:
    """Is it mounted in our own temporary folder, and nowhere else?"""
    mounts = [os.path.realpath(mount) for mount in _mounts(image)]
    return bool(mounts) and all(mount.startswith(holder + "/") for mount in mounts)


def _device(image: dict) -> Optional[str]:
    names = [item["dev-entry"] for item in _entities(image) if item.get("dev-entry")]
    return min(names, key=len) if names else None


def _attach(path: str, options: List[str], accept_license: bool) -> dict:
    if not accept_license:
        return _hdiutil("attach", *options, path, timeout=ATTACH_TIMEOUT)
    try:
        done = subprocess.run(
            [HDIUTIL, "attach", *options, path],
            input=b"Y\n",
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=ATTACH_TIMEOUT,
            start_new_session=True,
            env=dict(os.environ, PAGER="/bin/cat"),
        )
    except subprocess.TimeoutExpired:
        raise DmgError("hdiutil attach did not finish in %d seconds" % ATTACH_TIMEOUT)
    start = done.stdout.find(b"<?xml")
    if done.returncode != 0 or start < 0:
        raise DmgError("hdiutil could not open the image")
    return plistlib.loads(done.stdout[start:])


def _unmount(path: str, holder: str) -> None:
    """The image was attached without a volume, as "hdiutil create" can leave it.

    We only added our own view of the volume, so only that is removed.
    """
    for attempt in range(6):
        if attempt:
            time.sleep(0.5 * attempt)
        try:
            mounts = [mount for image in _attached(path) for mount in _mounts(image)]
            ours = [m for m in mounts if os.path.realpath(m).startswith(holder + "/")]
            if not ours:
                return
            for mount in ours:
                _hdiutil("unmount", mount, *(["-force"] if attempt >= 3 else []))
        except DmgError:
            continue
    raise DmgError("the volume could not be unmounted; see 'hdiutil info'")


def _close(path: str, holder: str, device: Optional[str]) -> None:
    """Detach what we attached, and nothing else.

    The device is known from our own attach. Only if that was interrupted do we
    search for an image mounted in our temporary folder.
    """
    for attempt in range(6):
        if attempt:
            time.sleep(0.5 * attempt)
        if device is None:
            with contextlib.suppress(DmgError):
                ours = [image for image in _attached(path) if _is_ours(image, holder)]
                device = _device(ours[0]) if ours else None
            if device is None:
                if attempt >= 2:
                    return  # the interrupted attach left nothing behind
                continue
        try:
            _hdiutil("detach", device, *(["-force"] if attempt >= 3 else []))
            return
        except DmgError:
            with contextlib.suppress(DmgError):
                if device not in [_device(image) for image in _attached(path)]:
                    return  # it is gone already
    raise DmgError("the image could not be detached; run: hdiutil detach %s" % device)
