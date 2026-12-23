"""Package the local parse command for the Hipohipo plugin.

One archive per platform holds a Python runtime with the worker's locked
dependencies, the ``app`` and ``shared`` packages, and the description of a
parse result. The plugin pins each archive and runs a stage with
``python/<executable> -m app.local_parse`` in ``worker/``.

    uv run --no-project python scripts/package_local_parse.py <version> <output folder> [platform ...]

Every platform is packaged from any computer, out of a prebuilt runtime and the
prebuilt wheels of the target. The output folder receives
``<version>-<platform>.tar.gz`` and ``<version>-pins.json``.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path

REPOSITORY: Path = Path(__file__).resolve().parents[1]
# The Python minor version the worker image runs (deploy/docker/Dockerfile.worker).
PYTHON_VERSION: str = "3.12"
# The runtime, a relocatable CPython of astral-sh/python-build-standalone.
RUNTIME_RELEASE: str = "20260325"
RUNTIME_VERSION: str = "3.12.13"
# onnxruntime's macOS wheel asks for this version; every other one runs on it too.
MACOS_VERSION: str = "14.0"
# Dependencies the local parse never imports: the worker's cloud storage and
# server, which have no prebuilt wheel, and a library no code imports.
UNUSED_PACKAGES: tuple[str, ...] = ("oss2", "celery-redbeat", "psycogreen", "pymupdf4llm")
# Published as source only, in pure Python: its wheel serves every platform.
PURE_SOURCE_PACKAGES: tuple[str, ...] = ("jieba",)


@dataclass(frozen=True)
class Platform:
    """A platform of the plugin runtime."""

    # The target triple, which names the runtime's archive and the wheels.
    target: str
    runtime_sha256: str
    executable: str
    site_packages: str
    left_out: tuple[str, ...] = field(default=())


UNIX_EXECUTABLE: str = f"bin/python{PYTHON_VERSION}"
UNIX_SITE_PACKAGES: str = f"lib/python{PYTHON_VERSION}/site-packages"
# Windows on ARM is absent: numpy, PyMuPDF and others publish no wheel for it.
# Linux on ARM is absent: the pinned psutil publishes no wheel for it.
PLATFORMS: dict[str, Platform] = {
    "darwin-arm64": Platform(
        "aarch64-apple-darwin",
        "c33a34853ae48d54fbac15cbb84ad67ccd8a639ce2cef866ecf474ebd02f1286",
        UNIX_EXECUTABLE,
        UNIX_SITE_PACKAGES,
    ),
    # onnxruntime has no wheel for Intel Macs. Without RapidOCR a page whose
    # embedded text is garbled keeps that text, as when recognition fails.
    "darwin-amd64": Platform(
        "x86_64-apple-darwin",
        "2d0259f7939b6592a6d019e6b2fa1ac10765e215965cd96cf8cc995274df4257",
        UNIX_EXECUTABLE,
        UNIX_SITE_PACKAGES,
        left_out=("rapidocr-onnxruntime",),
    ),
    "linux-amd64": Platform(
        "x86_64-unknown-linux-gnu",
        "c77b4e1c6aa94fa73ce8d7e6cabce0f14635b6520a3564939b70b2490cfe3eff",
        UNIX_EXECUTABLE,
        UNIX_SITE_PACKAGES,
    ),
    "windows-amd64": Platform(
        "x86_64-pc-windows-msvc",
        "cae9e9b6e8c997f0377d3b3f8740c435144cda37f3ab66c0df6ad597b4ae7ef5",
        "python.exe",
        "Lib/site-packages",
    ),
}


def run(*command: str) -> None:
    subprocess.run(
        command,
        cwd=REPOSITORY,
        check=True,
        env={**os.environ, "MACOSX_DEPLOYMENT_TARGET": MACOS_VERSION},
    )


def sha256(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def unpack_runtime(platform: Platform, *, stage: Path, work: Path) -> Path:
    """The runtime's own folder, ``python``, in ``stage``."""
    name = f"cpython-{RUNTIME_VERSION}+{RUNTIME_RELEASE}-{platform.target}-install_only_stripped.tar.gz"
    archive = work / name
    address = f"https://github.com/astral-sh/python-build-standalone/releases/download/{RUNTIME_RELEASE}/{name}"
    with urllib.request.urlopen(address) as response, archive.open("wb") as output:
        shutil.copyfileobj(response, output)
    if sha256(archive) != platform.runtime_sha256:
        raise ValueError(f"The runtime does not match its digest: {name}")
    with tarfile.open(archive) as content:
        # ``share`` holds manuals and terminal descriptions, whose names clash
        # on a file system that ignores case.
        members = [member for member in content if not member.name.startswith("python/share/")]
        content.extractall(stage, members=members, filter="data")
    return stage / "python"


def write_requirements(path: Path, *, left_out: tuple[str, ...]) -> None:
    pruned = [argument for name in left_out for argument in ("--prune", name)]
    run(
        "uv", "export", "--quiet", "--frozen", "--package", "knowhere-worker-app",
        "--no-dev", "--no-emit-workspace", *pruned, "--output-file", str(path),
    )  # fmt: skip


def package_platform(name: str, platform: Platform, *, version: str, output: Path, work: Path) -> dict[str, object]:
    stage = work / "stage"
    python = unpack_runtime(platform, stage=stage, work=work)

    requirements = work / "requirements.txt"
    write_requirements(requirements, left_out=(*UNUSED_PACKAGES, *platform.left_out))
    site_packages = python / platform.site_packages
    sources = [argument for package in PURE_SOURCE_PACKAGES for argument in ("--no-binary", package)]
    run(
        "uv", "pip", "install", "--quiet", "--no-deps", "--require-hashes", "--only-binary", ":all:", *sources,
        "--python-version", PYTHON_VERSION, "--python-platform", platform.target,
        "--target", str(site_packages), "--link-mode", "copy", "--requirement", str(requirements),
    )  # fmt: skip

    ignored = shutil.ignore_patterns("__pycache__", ".pytest_cache", "tests")
    shutil.copytree(REPOSITORY / "packages/shared-python/shared", site_packages / "shared", ignore=ignored)
    shutil.copytree(REPOSITORY / "apps/worker/app", stage / "worker" / "app", ignore=ignored)
    shutil.copy2(REPOSITORY / "docs/parse-result-schema.md", stage / "parse-result-schema.md")

    executable = python / platform.executable
    archive = output / f"{version}-{name}.tar.gz"
    write_archive(archive, stage, executable=executable)
    return {
        "sha256": sha256(archive),
        "size": archive.stat().st_size,
        "pythonPath": executable.relative_to(stage).as_posix(),
        "pythonSha256": sha256(executable),
        "pythonSize": executable.stat().st_size,
    }


def write_archive(archive: Path, stage: Path, *, executable: Path) -> None:
    """Only folders and regular files, which is all the plugin unpacks.

    The runtime's links are other names for files that are archived as well.
    """
    with tarfile.open(archive, "w:gz") as output:
        for path in sorted(stage.rglob("*")):
            if path.is_symlink():
                if path == executable:
                    raise ValueError(f"The runtime's executable is a link: {path}")
                continue
            entry = output.gettarinfo(path, arcname=path.relative_to(stage).as_posix())
            entry.uid = entry.gid = 0
            entry.uname = entry.gname = ""
            if entry.isdir():
                output.addfile(entry)
                continue
            # A hard link would refer to another entry of the archive.
            entry.type, entry.linkname, entry.size = tarfile.REGTYPE, "", path.stat().st_size
            with path.open("rb") as content:
                output.addfile(entry, content)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("version")
    parser.add_argument("output", type=Path)
    parser.add_argument("platforms", nargs="*", metavar="platform", help=", ".join(PLATFORMS))
    arguments = parser.parse_args()
    names: list[str] = arguments.platforms or list(PLATFORMS)
    if unknown := [name for name in names if name not in PLATFORMS]:
        parser.error(f"unknown platform: {', '.join(unknown)}")
    output: Path = arguments.output.resolve()
    output.mkdir(parents=True, exist_ok=True)
    artifacts: dict[str, dict[str, object]] = {}
    for name in names:
        with tempfile.TemporaryDirectory() as work:
            artifacts[name] = package_platform(
                name, PLATFORMS[name], version=arguments.version, output=output, work=Path(work)
            )
        print(f"Packaged {name}", file=sys.stderr)
    pins = output / f"{arguments.version}-pins.json"
    pins.write_text(
        json.dumps({"schemaVersion": 1, "packageVersion": arguments.version, "artifacts": artifacts}, indent=2) + "\n"
    )
    print(pins)


if __name__ == "__main__":
    main()
