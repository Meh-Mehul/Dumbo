"""Build Dumbo into a single program for the system this runs on.

    python build.py      (python3 on Linux)

Windows gives dist/dumbo.exe and Linux gives dist/dumbo, both for 64-bit x86. PyInstaller cannot
build for another system, so run this once on each. It works in a temporary environment, so
nothing is installed into your own Python.
"""

import os
import platform
import shutil
import subprocess
import sys
import tempfile
import venv
from pathlib import Path

HERE = Path(__file__).resolve().parent
PROGRAMS = {"Windows": "dumbo.exe", "Linux": "dumbo"}
PYINSTALLER = "pyinstaller>=6.3,<7"
LINUX_PYTHON = "3.11"  # the version uv provides for Linux builds
# Parts of the standard library Dumbo never uses. Leaving them out keeps the file small.
EXCLUDE = ("tkinter", "unittest", "pydoc", "sqlite3", "xmlrpc", "distutils", "setuptools", "pip")


def run(*command):
    subprocess.run([str(part) for part in command], check=True, cwd=HERE)


def make_environment(folder, system):
    """Create a clean Python environment with what the build needs. Returns its python."""
    python = folder / ("Scripts/python.exe" if system == "Windows" else "bin/python")
    packages = ("-r", HERE / "requirements.txt", PYINSTALLER)
    uv = shutil.which("uv")
    if uv:
        # uv's own Python for Linux is built against an old glibc, so the result also runs on
        # distributions older than this one. The system's Python would tie it to this version.
        choice = (("--python-preference", "only-managed", "--python", LINUX_PYTHON)
                  if system == "Linux" else ("--python", sys.executable))
        run(uv, "venv", "--quiet", *choice, folder)
        run(uv, "pip", "install", "--quiet", "--python", python, *packages)
        return python
    try:
        venv.create(folder, with_pip=True)
    except (subprocess.CalledProcessError, ImportError):
        sys.exit("Could not create a build environment. Install uv (https://docs.astral.sh/uv/), "
                 "or on Debian and Ubuntu: sudo apt install python3-venv python3-dev")
    run(python, "-m", "pip", "install", "--quiet", "--disable-pip-version-check", *packages)
    return python


def check(program):
    """Start the new program once. A missing module would make it crash before this message."""
    result = subprocess.run([str(program), "no-such-folder"], capture_output=True, text=True,
                            encoding="utf-8", errors="replace", timeout=120, cwd=program.parent)
    if "Not a folder" not in result.stderr:
        sys.exit(f"The new program does not start:\n{result.stdout}{result.stderr}")


def install(program, target):
    """Put the finished program in dist/ in one step, so a failed build never breaks the old one."""
    target.parent.mkdir(exist_ok=True)
    fresh = target.with_name(target.name + ".new")
    shutil.copy2(program, fresh)
    try:
        os.replace(fresh, target)
    except PermissionError:
        fresh.unlink()
        sys.exit(f"{target} is in use. Close Dumbo and build again.")


def main():
    system, machine = platform.system(), platform.machine().lower()
    if system not in PROGRAMS or machine not in ("x86_64", "amd64"):
        sys.exit(f"No build for {system} {machine} yet, only 64-bit x86 Windows and Linux.")
    if sys.version_info < (3, 10):
        sys.exit("Dumbo needs Python 3.10 or newer.")
    name = PROGRAMS[system]
    print(f"Building {name} for {system} {machine}", flush=True)
    with tempfile.TemporaryDirectory(prefix="dumbo-build-", ignore_cleanup_errors=True) as folder:
        folder = Path(folder)
        try:
            python = make_environment(folder / "env", system)
            exclude = [part for module in EXCLUDE for part in ("--exclude-module", module)]
            run(python, "-m", "PyInstaller", "--onefile", "--console", "--name", "dumbo",
                "--noconfirm", "--log-level", "WARN", "--distpath", folder / "dist",
                "--workpath", folder / "work", "--specpath", folder, *exclude, HERE / "dumbo.py")
        except subprocess.CalledProcessError as e:
            sys.exit(f"The build failed, see above (exit code {e.returncode}).")
        check(folder / "dist" / name)
        install(folder / "dist" / name, HERE / "dist" / name)
    target = HERE / "dist" / name
    print(f"Done: {target} ({target.stat().st_size / 1_000_000:.0f} MB)")
    print("Put your .env next to it, or set SARVAM_API_KEY.")


if __name__ == "__main__":
    main()
