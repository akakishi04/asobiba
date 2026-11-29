"""Prepare the GUI's Python environment before importing GUI modules.

No model downloads, system package installs, or LLM-supplied package names.
Normal launches probe locally and download wheels only for unsatisfied
dependency groups. The GUI runs in a fresh process of the same interpreter.
"""
from __future__ import annotations

import argparse
from dataclasses import dataclass
from importlib import metadata, util
import re
import shutil
import subprocess
import sys


@dataclass(frozen=True)
class Dependency:
    name: str
    group: str
    feature: str
    minimum: str = ""
    maximum: str = ""
    exact: str = ""

    @property
    def requirement(self):
        if self.exact:
            return f"{self.name}=={self.exact}"
        limits = [f">={self.minimum}"] if self.minimum else []
        if self.maximum:
            limits.append(f"<{self.maximum}")
        return self.name + ",".join(limits)


DEPENDENCIES = (
    Dependency("toon-format", "toon", "TOON input/output", exact="1.2.0"),
    Dependency("jsonschema", "toon", "TOON output validation", minimum="4.23", maximum="5"),
    Dependency("Pillow", "gui", "image preview / comparison / mask", minimum="10"),
    Dependency("tkinterdnd2", "gui", "file drag and drop", minimum="0.6.1", maximum="1"),
    Dependency("python-vlc", "video", "embedded video player", minimum="3.0.21203", maximum="4"),
)
GROUPS = ("toon", "gui", "video")


def _release(value):
    # Only the stable numeric releases used in these checked-in constraints.
    # Compare padded components, not strings (e.g. 4.9 < 4.23).
    match = re.fullmatch(r"(\d+(?:\.\d+){0,3})(?:\.post\d+)?(?:\+[a-zA-Z0-9.]+)?", value)
    if match is None:
        return None
    parts = tuple(int(part) for part in match.group(1).split("."))
    return parts + (0,) * (4 - len(parts))


def version_ok(dep, version):
    if dep.exact:
        # Do not substitute a pre-release, post-release or local build.
        return version == dep.exact
    actual = _release(version)
    if actual is None:
        return False
    return ((not dep.minimum or actual >= _release(dep.minimum))
            and (not dep.maximum or actual < _release(dep.maximum)))


def _probe(name):
    """Run in a short-lived process so imports and native errors stay isolated."""
    dep = next((item for item in DEPENDENCIES if item.name == name), None)
    if dep is None:
        print("Unknown dependency")
        return 1
    try:
        version = metadata.version(dep.name)
        if not version_ok(dep, version):
            print(f"installed {version}, requires {dep.requirement}")
            return 1
        if name == "toon-format":
            import toon_format
            sample = {"items": ["a", "b"]}
            if toon_format.loads(toon_format.dumps(sample), strict=True) != sample:
                raise RuntimeError("TOON round trip failed")
        elif name == "jsonschema":
            from jsonschema import Draft202012Validator
            Draft202012Validator({"type": "object"}).validate({})
        elif name == "Pillow":
            from PIL import Image, ImageOps, ImageTk, features
            if not features.check("webp"):
                raise RuntimeError("WebP decoder unavailable")
            Image.new("RGB", (1, 1))
        elif name == "tkinterdnd2":
            from tkinterdnd2 import TkinterDnD, DND_FILES
            if not callable(getattr(TkinterDnD, "require", None)):
                raise RuntimeError("TkinterDnD.require unavailable")
        elif name == "python-vlc":
            # The Python binding can exist even without native VLC.
            # Do not import libVLC here; check native availability separately.
            if util.find_spec("vlc") is None:
                raise RuntimeError("vlc module unavailable")
    except Exception as exc:
        print(f"{type(exc).__name__}: {exc}")
        return 1
    print(version)
    return 0


def _capture(args, *, timeout=20):
    try:
        result = subprocess.run(args, capture_output=True, text=True,
                                encoding="utf-8", errors="replace", timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return False, str(exc)
    detail = (result.stdout.strip() or result.stderr.strip() or
              f"exit code {result.returncode}")
    return result.returncode == 0, detail[-500:]


def probe(dep):
    # Recheck in a fresh interpreter, including after pip installed a new
    # user-site directory. No module imports are cached in the GUI process.
    return _capture([sys.executable, "-c",
                     "import sys; from comfy_orchestrator.launcher import _probe; "
                     "sys.exit(_probe(sys.argv[1]))", dep.name])


def _run(args, *, timeout=None):
    try:
        return subprocess.run(args, timeout=timeout).returncode
    except (OSError, subprocess.TimeoutExpired) as exc:
        print(f"[WARN] {exc}", flush=True)
        return 1


def ensure_pip():
    args = [sys.executable, "-m", "pip", "--version"]
    if _capture(args)[0]:
        return True
    print("[SETUP] pip unavailable; trying bundled ensurepip", flush=True)
    if _run([sys.executable, "-m", "ensurepip", "--upgrade"], timeout=90):
        return False
    return _capture(args)[0]


def install_group(deps):
    # No blanket upgrade or force-reinstall. Only checked-in requirements,
    # official PyPI as index, wheels rather than source builds.
    return _run([sys.executable, "-m", "pip", "--isolated",
                 "--disable-pip-version-check", "install", "--no-input",
                 "--index-url", "https://pypi.org/simple", "--only-binary=:all:",
                 "--upgrade-strategy", "only-if-needed", "--retries", "1",
                 "--timeout", "15", *(dep.requirement for dep in deps)], timeout=180)


def prepare_dependencies(*, install=True):
    """Return unsatisfied dependencies; a failed optional group cannot stop others."""
    missing = []
    for dep in DEPENDENCIES:
        ok, detail = probe(dep)
        status = "OK" if ok else "MISSING"
        print(f"[{status}] {dep.name} ({dep.feature}): {detail}", flush=True)
        if not ok:
            missing.append(dep)
    if not missing:
        print("[OK] Python dependencies ready; no downloads needed.", flush=True)
        return ()
    if not install:
        return tuple(missing)
    if not ensure_pip():
        print("[WARN] pip is unavailable; dependency installation skipped.", flush=True)
        return tuple(missing)
    unresolved = []
    for group in GROUPS:
        batch = [dep for dep in missing if dep.group == group]
        if not batch:
            continue
        print("[SETUP] Installing: " + ", ".join(dep.requirement for dep in batch), flush=True)
        status = install_group(batch)
        if status:
            print(f"[WARN] {group} installation returned {status}; checking actual result.", flush=True)
        for dep in batch:
            ok, detail = probe(dep)
            print(f"[{'OK' if ok else 'WARN'}] {dep.name}: {detail}", flush=True)
            if not ok:
                unresolved.append(dep)
    return tuple(unresolved)


def check_native(unresolved):
    # These are external applications, not Python dependencies. Never
    # download installers, invoke winget, or change the machine PATH silently.
    ffmpeg, ffprobe = shutil.which("ffmpeg"), shutil.which("ffprobe")
    if ffmpeg and ffprobe:
        print("[OK] FFmpeg / FFprobe found on PATH.", flush=True)
    else:
        print("[INFO] FFmpeg / FFprobe missing; video frame extraction/join unavailable.", flush=True)
        if sys.platform == "win32":
            print("       winget install --id Gyan.FFmpeg -e (then reopen terminal)", flush=True)
    if sys.platform == "win32" and not any(d.name == "python-vlc" for d in unresolved):
        ok, detail = _capture([sys.executable, "-c",
                               "import vlc; print(vlc.libvlc_get_version())"], timeout=10)
        if ok:
            print("[OK] Native VLC: " + detail, flush=True)
        else:
            print("[INFO] Native VLC unavailable; external player remains available.", flush=True)
            print("       winget install --id VideoLAN.VLC -e", flush=True)


def main(argv=None):
    parser = argparse.ArgumentParser(description="Comfy Orchestrator GUI launcher")
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--check-only", action="store_true",
                       help="probe dependencies without installing or launching")
    modes.add_argument("--prepare-only", action="store_true",
                       help="prepare Python dependencies without launching")
    modes.add_argument("--no-install", action="store_true",
                       help="launch without installing dependencies")
    args = parser.parse_args(argv)
    if sys.version_info < (3, 11):
        print("Python 3.11+ is required.", flush=True)
        return 1
    print("GUI Python: " + sys.executable, flush=True)
    ok, detail = _capture([sys.executable, "-c", "import tkinter; print(tkinter.TkVersion)"])
    if not ok:
        print("[ERROR] tkinter unavailable: " + detail, flush=True)
        return 1
    unresolved = prepare_dependencies(install=not (args.check_only or args.no_install))
    check_native(unresolved)
    if unresolved:
        print("[WARN] Unavailable features: " + ", ".join(d.feature for d in unresolved), flush=True)
        print("       Install again on a later launch, or select JSON if TOON is unavailable.", flush=True)
    if args.check_only or args.prepare_only:
        return int(bool(unresolved))
    # Missing optional packages must not prevent offline/basic JSON operation.
    # Never silently change the user's selected input/output format.
    return _run([sys.executable, "-m", "comfy_orchestrator.gui"])


if __name__ == "__main__":
    raise SystemExit(main())
