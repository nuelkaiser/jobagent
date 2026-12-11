"""Build the AWS Lambda deployment folder (build/lambda) without Docker.

Lambda runs Linux/arm64, but this may be run on Windows or macOS, so dependencies are installed with
`pip --platform ... --only-binary=:all:`, which downloads the Linux wheels instead of building anything locally.

    python deploy/lambda/build.py

boto3 is NOT bundled: the Lambda Python runtime already provides it. Secrets are never bundled either.
"""
from __future__ import annotations

import shutil
import subprocess
import sys
import tomllib
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
OUT = ROOT / "build" / "lambda"
PY_VERSION = "3.12"                     # must match `Runtime` in deploy/lambda/template.yaml
PLATFORMS = ("manylinux2014_aarch64", "manylinux_2_28_aarch64")   # must match `Architectures: [arm64]`
UNZIPPED_LIMIT_MB = 250                 # Lambda's hard limit for code + layers
CONFIG_FILES = ("profile.yaml", "companies.yaml")


def dependencies() -> list[str]:
    data = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    return list(data["project"]["dependencies"])


def folder_mb(path: Path) -> float:
    return sum(f.stat().st_size for f in path.rglob("*") if f.is_file()) / 1_048_576


def main() -> int:
    if OUT.exists():
        shutil.rmtree(OUT)
    OUT.mkdir(parents=True)

    deps = dependencies()
    print(f"Installing {len(deps)} dependencies for Linux arm64 / Python {PY_VERSION}: {', '.join(deps)}")
    cmd = [
        sys.executable, "-m", "pip", "install", "--quiet", "--target", str(OUT), "--upgrade",
        "--implementation", "cp", "--python-version", PY_VERSION, "--only-binary=:all:",
    ]
    for p in PLATFORMS:
        cmd += ["--platform", p]
    result = subprocess.run(cmd + deps)
    if result.returncode != 0:
        print("pip could not find Linux arm64 wheels for every dependency (see above).")
        return 1

    # Our own code and the two config files sit at the package root, next to the dependencies.
    shutil.copytree(ROOT / "src" / "jobagent", OUT / "jobagent")
    for name in CONFIG_FILES:
        shutil.copy(ROOT / name, OUT / name)

    for cache in OUT.rglob("__pycache__"):
        shutil.rmtree(cache, ignore_errors=True)
    for pyc in OUT.rglob("*.pyc"):
        pyc.unlink(missing_ok=True)

    size = folder_mb(OUT)
    zip_path = OUT.parent / "lambda.zip"
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
        for f in OUT.rglob("*"):
            if f.is_file():
                zf.write(f, f.relative_to(OUT))
    print(f"Built {OUT}  unzipped {size:.1f} MB (limit {UNZIPPED_LIMIT_MB}), zipped {zip_path.stat().st_size / 1_048_576:.1f} MB")
    if size > UNZIPPED_LIMIT_MB:
        print("Too large for Lambda.")
        return 1
    # Files that must never be shipped. (Not flagged, because they are legitimate library content: the Anthropic
    # SDK's own "credentials" folder and certifi's public CA bundle cacert.pem.)
    leaked = [
        p for p in OUT.rglob("*")
        if p.is_file() and (p.name == ".env" or p.name.startswith(".env.") or p.name.startswith("id_rsa")
                            or p.suffix in (".db", ".key", ".csv", ".xlsx"))
    ]
    if leaked:
        print("Refusing: secrets or databases found in the package:", *leaked, sep="\n  ")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
