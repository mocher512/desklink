#!/usr/bin/env python3
"""Fetch pinned LibreHardwareMonitorLib.dll (Windows) and HyperHDR (MIT) into vendor/."""
from __future__ import annotations

import argparse
import json
import os
import shutil
import stat
import tarfile
import tempfile
import urllib.request
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
VENDOR = ROOT / "vendor"

LHM_API = "https://api.github.com/repos/LibreHardwareMonitor/LibreHardwareMonitor/releases/latest"
HYPERHDR_API = "https://api.github.com/repos/awawa-dev/HyperHDR/releases/latest"


def _github_get_json(url: str) -> dict:
    headers = {"Accept": "application/vnd.github+json", "User-Agent": "DeskLink-Builder"}
    token = os.environ.get("GITHUB_TOKEN")
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _download(url: str, dest: Path) -> None:
    print(f"Downloading {url} -> {dest}")
    req = urllib.request.Request(url, headers={"User-Agent": "DeskLink-Builder"})
    with urllib.request.urlopen(req, timeout=120) as resp, open(dest, "wb") as f:
        shutil.copyfileobj(resp, f)


def fetch_lhm() -> None:
    rel = _github_get_json(LHM_API)
    assets = [a for a in rel.get("assets", []) if a["name"].lower().endswith(".zip")]
    # Prefer classic .NET Framework 4.7.2 build (LibreHardwareMonitor.zip / net472) over .NET 8/9/10
    asset = (
        next((a for a in assets if a["name"].lower() == "librehardwaremonitor.zip"), None)
        or next((a for a in assets if "net472" in a["name"].lower()), None)
        or next((a for a in assets if ".net." not in a["name"].lower() and "net8" not in a["name"].lower() and "net9" not in a["name"].lower() and "net10" not in a["name"].lower()), None)
        or (assets[0] if assets else None)
    )
    if not asset:
        raise RuntimeError("Could not find LibreHardwareMonitor zip asset in latest release")

    out_dir = VENDOR / "lhm"
    out_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as td:
        zpath = Path(td) / asset["name"]
        _download(asset["browser_download_url"], zpath)
        with zipfile.ZipFile(zpath) as zf:
            for member in zf.namelist():
                base = Path(member).name
                if base.lower().endswith(".dll") and "/" not in member.strip("/"):
                    with zf.open(member) as src, open(out_dir / base, "wb") as dst:
                        shutil.copyfileobj(src, dst)
                    print(f"  Extracted {base} -> {out_dir / base}")


def fetch_hyperhdr(platform_name: str) -> None:
    rel = _github_get_json(HYPERHDR_API)
    assets = rel.get("assets", [])
    out_dir = VENDOR / "hyperhdr"
    if out_dir.exists():
        shutil.rmtree(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    if platform_name == "windows":
        asset = (
            next((a for a in assets if a["name"].lower().endswith(".zip") and ("windows" in a["name"].lower() or "win64" in a["name"].lower())), None)
            or next((a for a in assets if a["name"].lower().endswith(".exe") and "windows" in a["name"].lower() and "amd64" in a["name"].lower()), None)
        )
        if not asset:
            print("WARNING: HyperHDR Windows asset not found — skipping HyperHDR bundle")
            return
        with tempfile.TemporaryDirectory() as td:
            apath = Path(td) / asset["name"]
            _download(asset["browser_download_url"], apath)
            extract_dir = Path(td) / "ext"
            extract_dir.mkdir(parents=True, exist_ok=True)
            if apath.suffix.lower() == ".zip":
                with zipfile.ZipFile(apath) as zf:
                    zf.extractall(extract_dir)
            else:
                # Extract NSIS/Inno Windows installer using 7z (pre-installed on GitHub windows-latest)
                import subprocess

                seven_z = shutil.which("7z") or r"C:\Program Files\7-Zip\7z.exe"
                subprocess.run([seven_z, "x", "-y", f"-o{extract_dir}", str(apath)], check=False)
            exe = next(extract_dir.rglob("hyperhdr.exe"), None)
            if exe is None:
                print("WARNING: hyperhdr.exe not found inside archive")
                return
            # Copy full HyperHDR root (bin + www/index.html + lut + effects), not just bin/!
            src_root = exe.parent.parent if exe.parent.name.lower() == "bin" else exe.parent
            shutil.copytree(src_root, out_dir, dirs_exist_ok=True)
            print(f"  Bundled full HyperHDR Windows tree -> {out_dir}")
    else:
        asset = next(
            (a for a in assets if a["name"].lower().endswith(".tar.gz") and "x86_64" in a["name"].lower() and "linux" in a["name"].lower()),
            None,
        )
        if not asset:
            print("WARNING: HyperHDR Linux tar.gz asset not found — skipping HyperHDR bundle")
            return
        with tempfile.TemporaryDirectory() as td:
            tpath = Path(td) / asset["name"]
            _download(asset["browser_download_url"], tpath)
            extract_dir = Path(td) / "ext"
            with tarfile.open(tpath) as tf:
                tf.extractall(extract_dir)
            exe = next((p for p in extract_dir.rglob("hyperhdr") if p.is_file()), None)
            if exe is None:
                print("WARNING: hyperhdr binary not found inside archive")
                return
            # Copy the FULL extracted root (bin + lib + share!) so shared libs like libutils-image.so are preserved!
            top_entries = list(extract_dir.iterdir())
            src_root = top_entries[0] if (len(top_entries) == 1 and top_entries[0].is_dir()) else extract_dir
            shutil.copytree(src_root, out_dir, dirs_exist_ok=True)
            for p in out_dir.rglob("hyperhdr"):
                if p.is_file():
                    p.chmod(p.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
            print(f"  Bundled full HyperHDR Linux tree -> {out_dir}")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--platform", choices=("windows", "linux"), required=True)
    parser.add_argument("--skip-hyperhdr", action="store_true")
    args = parser.parse_args()

    if args.platform == "windows":
        fetch_lhm()
    if not args.skip_hyperhdr:
        fetch_hyperhdr(args.platform)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
