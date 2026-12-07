"""
Ookla ADB Speedtest Lab
=======================
A local FastAPI application that runs the official Ookla Speedtest CLI on
Android devices connected over ADB, with built-in portable ADB provisioning.

Run:
    python server.py
    then open http://localhost:8080

The project directory is self contained:
    tools/platform-tools/   portable adb / fastboot
    tools/ookla-cache/      cached official Ookla Linux static binaries
    ookla_results.db        SQLite result history
"""

from __future__ import annotations

import argparse
import asyncio
import csv
import io
import json
import logging
import os
import platform
import re
import shutil
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import urllib.request
import uuid
import webbrowser
import zipfile
from collections import deque
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

import uvicorn
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, field_validator

APP_NAME = "Ookla ADB Speedtest Lab"
APP_VERSION = "1.0.0"
BIND_HOST = "127.0.0.1"
BIND_PORT = 8080

BASE_DIR = Path(__file__).resolve().parent
TOOLS_DIR = Path(os.environ.get("OOKLA_TOOLS_DIR", BASE_DIR / "tools")).resolve()
PLATFORM_TOOLS_DIR = TOOLS_DIR / "platform-tools"
OOKLA_CACHE_DIR = TOOLS_DIR / "ookla-cache"
SETTINGS_PATH = TOOLS_DIR / "settings.json"
DB_PATH = Path(os.environ.get("OOKLA_DB_PATH", BASE_DIR / "ookla_results.db")).resolve()
STATIC_DIR = BASE_DIR / "static"

DEVICE_BINARY = "/data/local/tmp/speedtest"
DEVICE_CA_BUNDLE = "/data/local/tmp/cacert.pem"
DEVICE_SUPPORT_MARKER = "/data/local/tmp/ookla-android-support"
# Android has no /etc/resolv.conf and the static Ookla build uses Go's own
# resolver. The deployed copy is patched to read this path instead; it must
# stay exactly as long as "/etc/resolv.conf" (16 bytes) for the swap.
DEVICE_RESOLV_CONF = "/sdcard/res.conf"
OOKLA_RESOLV_PATH = b"/etc/resolv.conf"
ANDROID_CA_DIRS = (
    "/apex/com.android.conscrypt/cacerts",
    "/system/etc/security/cacerts",
    "/product/etc/security/cacerts",
)
ANDROID_NAMESERVERS = ("8.8.8.8", "1.1.1.1")
OOKLA_CLI_VERSION = os.environ.get("OOKLA_CLI_VERSION", "1.2.0")
OOKLA_URL_TEMPLATE = (
    "https://install.speedtest.net/app/cli/"
    "ookla-speedtest-{version}-linux-{arch}.tgz"
)
PLATFORM_TOOLS_URLS = {
    "windows": "https://dl.google.com/android/repository/platform-tools-latest-windows.zip",
    "linux": "https://dl.google.com/android/repository/platform-tools-latest-linux.zip",
    "darwin": "https://dl.google.com/android/repository/platform-tools-latest-darwin.zip",
}
IS_WINDOWS = os.name == "nt"
ADB_BINARY_NAME = "adb.exe" if IS_WINDOWS else "adb"

logger = logging.getLogger("ookla-adb")
logger.setLevel(logging.INFO)
if not logger.handlers:
    _handler = logging.StreamHandler()
    _handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s", "%H:%M:%S"))
    logger.addHandler(_handler)

LOG_BUFFER: deque[dict[str, str]] = deque(maxlen=400)
SETTINGS_LOCK = threading.RLock()
ACTIVE_PROCS: dict[str, asyncio.subprocess.Process] = {}
START_LOCK = asyncio.Lock()


# ---------------------------------------------------------------------------
# Small utilities
# ---------------------------------------------------------------------------


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _safe_float(value: Any) -> float | None:
    try:
        if value is None or value == "":
            return None
        result = float(value)
        if result != result or result in (float("inf"), float("-inf")):
            return None
        return result
    except (TypeError, ValueError):
        return None


def _round(value: Any, digits: int = 2) -> float | None:
    number = _safe_float(value)
    return round(number, digits) if number is not None else None


def _subprocess_flags() -> dict[str, Any]:
    if IS_WINDOWS:
        return {"creationflags": subprocess.CREATE_NO_WINDOW}
    return {}


def _decode(data: bytes | str | None) -> str:
    if data is None:
        return ""
    if isinstance(data, str):
        return data
    return data.decode("utf-8", errors="replace")


def _trim(text: str, limit: int = 1200) -> str:
    text = (text or "").strip()
    return text if len(text) <= limit else text[:limit].rstrip() + " ..."


class AdbError(RuntimeError):
    pass


# ---------------------------------------------------------------------------
# Host / ADB provisioning
# ---------------------------------------------------------------------------


def host_os_key() -> str:
    system = platform.system().strip().lower()
    if system == "windows":
        return "windows"
    if system == "linux":
        return "linux"
    if system == "darwin":
        return "darwin"
    return system or "unknown"


def host_arch() -> str:
    machine = (platform.machine() or "").strip().lower()
    aliases = {
        "amd64": "x86_64",
        "x64": "x86_64",
        "x86_64": "x86_64",
        "arm64": "arm64",
        "aarch64": "arm64",
        "i386": "x86",
        "i686": "x86",
    }
    return aliases.get(machine, machine or "unknown")


def platform_tools_url() -> str | None:
    return PLATFORM_TOOLS_URLS.get(host_os_key())


def portable_adb_path() -> Path:
    return PLATFORM_TOOLS_DIR / ADB_BINARY_NAME


def _is_executable_file(path: Path) -> bool:
    try:
        return path.is_file() and (IS_WINDOWS or os.access(path, os.X_OK))
    except OSError:
        return False


def load_settings() -> dict[str, str]:
    with SETTINGS_LOCK:
        if not SETTINGS_PATH.exists():
            return {"adb_path": ""}
        try:
            data = json.loads(SETTINGS_PATH.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                return {"adb_path": ""}
            return {"adb_path": str(data.get("adb_path") or "")}
        except (OSError, json.JSONDecodeError):
            logger.warning("Could not read settings from %s", SETTINGS_PATH)
            return {"adb_path": ""}


def save_settings(values: dict[str, str]) -> dict[str, str]:
    with SETTINGS_LOCK:
        TOOLS_DIR.mkdir(parents=True, exist_ok=True)
        current = load_settings()
        current.update({key: str(value or "") for key, value in values.items()})
        temporary = SETTINGS_PATH.with_suffix(".json.tmp")
        temporary.write_text(json.dumps(current, indent=2) + "\n", encoding="utf-8")
        os.replace(temporary, SETTINGS_PATH)
        return current


def _candidate_custom_adb() -> tuple[Path | None, list[str]]:
    notes: list[str] = []
    values = [("settings", load_settings().get("adb_path", "")), ("environment", os.environ.get("ADB_PATH", ""))]
    for source, raw in values:
        raw = (raw or "").strip().strip('"').strip("'")
        if not raw:
            continue
        expanded = os.path.expandvars(os.path.expanduser(raw))
        candidate = Path(expanded)
        if candidate.is_file() and (IS_WINDOWS or os.access(candidate, os.X_OK)):
            return candidate.resolve(), notes
        if not candidate.is_absolute() and (found := shutil.which(expanded)):
            return Path(found).resolve(), notes
        notes.append(f"Ignored invalid ADB_PATH from {source}: {raw}")
    return None, notes


def resolve_adb() -> dict[str, Any]:
    """Resolution order: portable -> saved/env override -> system PATH."""
    portable = portable_adb_path()
    if _is_executable_file(portable):
        return {"path": portable.resolve(), "source": "portable", "notes": []}

    custom, notes = _candidate_custom_adb()
    if custom is not None:
        return {"path": custom, "source": "custom", "notes": notes}

    system = shutil.which("adb")
    if system:
        return {"path": Path(system).resolve(), "source": "system", "notes": notes}

    return {"path": None, "source": None, "notes": notes}


def _adb_version_of(path: Path) -> tuple[str | None, str | None]:
    try:
        proc = subprocess.run(
            [str(path), "version"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
            **_subprocess_flags(),
        )
        output = (proc.stdout or proc.stderr or "").strip()
        if proc.returncode != 0:
            return None, _trim(output or f"adb exited with {proc.returncode}")
        first = next((line.strip() for line in output.splitlines() if line.strip()), "")
        return first or "adb responded", None
    except (OSError, subprocess.SubprocessError) as exc:
        return None, str(exc)


def adb_status() -> dict[str, Any]:
    resolved = resolve_adb()
    path: Path | None = resolved["path"]
    notes = list(resolved.get("notes") or [])
    version: str | None = None
    error: str | None = None
    if path is not None:
        version, error = _adb_version_of(path)

    source = resolved["source"] if version else None
    if path is None:
        label = "Not Downloaded"
    elif version is None:
        label = "Portable ADB Broken" if resolved["source"] == "portable" else "ADB Unavailable"
    elif resolved["source"] == "portable":
        label = "Portable ADB Ready"
    elif resolved["source"] == "custom":
        label = "Custom ADB Ready"
    else:
        label = "System ADB Fallback"

    return {
        "ready": bool(path and version),
        "portable_ready": bool(path and version and resolved["source"] == "portable"),
        "portable_present": portable_adb_path().is_file(),
        "path": str(path) if path else None,
        "source": source,
        "label": label,
        "version": version,
        "error": error,
        "notes": notes,
        "host_os": host_os_key(),
        "host_arch": host_arch(),
        "download_url": platform_tools_url(),
        "custom_path": load_settings().get("adb_path", ""),
        "env_adb_path": os.environ.get("ADB_PATH", ""),
        "portable_path": str(portable_adb_path()),
    }


def _download_file(url: str, destination: Path, timeout: int = 180) -> int:
    request = urllib.request.Request(url, headers={"User-Agent": f"{APP_NAME}/{APP_VERSION}"})
    temporary = destination.with_name(destination.name + ".part")
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response, temporary.open("wb") as handle:
            shutil.copyfileobj(response, handle, length=1024 * 256)
        size = temporary.stat().st_size
        if size < 1024:
            raise RuntimeError(f"Downloaded file is unexpectedly small ({size} bytes)")
        os.replace(temporary, destination)
        return size
    finally:
        temporary.unlink(missing_ok=True)


def _safe_extract_zip(archive: Path, destination: Path) -> None:
    destination.mkdir(parents=True, exist_ok=True)
    base = destination.resolve()
    with zipfile.ZipFile(archive) as bundle:
        bad = bundle.testzip()
        if bad:
            raise RuntimeError(f"Corrupt zip member: {bad}")
        for member in bundle.infolist():
            target = (destination / member.filename).resolve()
            if target != base and base not in target.parents:
                raise RuntimeError(f"Unsafe path in zip: {member.filename}")
            bundle.extract(member, destination)


def _replace_directory(source: Path, target: Path) -> Path | None:
    target.parent.mkdir(parents=True, exist_ok=True)
    backup: Path | None = None
    if target.exists():
        backup = target.with_name(f".{target.name}.old-{int(time.time() * 1000)}")
        os.replace(target, backup)
    try:
        shutil.move(str(source), str(target))
    except Exception:
        if backup and backup.exists() and not target.exists():
            os.replace(backup, target)
        raise
    return backup


def install_portable_adb(force: bool = True) -> dict[str, Any]:
    steps: list[str] = []

    def note(message: str) -> None:
        steps.append(message)
        logger.info("[adb] %s", message)

    url = platform_tools_url()
    if not url:
        raise RuntimeError(f"Unsupported host OS: {platform.system()}")

    existing = portable_adb_path()
    if existing.exists() and not force:
        version, _ = _adb_version_of(existing)
        if version:
            note("Portable ADB already present; force was not requested")
            return {
                "ok": True,
                "url": url,
                "steps": steps,
                "status": adb_status(),
                "already_present": True,
            }

    TOOLS_DIR.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix=".adb-install-", dir=TOOLS_DIR))
    try:
        note(f"Host detected: {host_os_key()} / {host_arch()}")
        note(f"Downloading official Google platform-tools: {url}")
        archive = staging / "platform-tools.zip"
        size = _download_file(url, archive)
        note(f"Downloaded {size / (1024 * 1024):.1f} MiB")

        extract_root = staging / "extract"
        _safe_extract_zip(archive, extract_root)
        note("Verified and extracted platform-tools zip")

        adb_candidates = sorted(
            (p for p in extract_root.rglob(ADB_BINARY_NAME) if p.is_file()),
            key=lambda p: (p.parent.name != "platform-tools", len(p.parts)),
        )
        if not adb_candidates:
            raise RuntimeError(f"{ADB_BINARY_NAME} was not found inside the downloaded archive")
        source_dir = adb_candidates[0].parent
        note(f"Located {ADB_BINARY_NAME} in {source_dir.relative_to(extract_root)}")

        backup = _replace_directory(source_dir, PLATFORM_TOOLS_DIR)
        try:
            target_adb = portable_adb_path()
            if not target_adb.is_file():
                raise RuntimeError("Installed platform-tools does not contain adb")
            if not IS_WINDOWS:
                for item in PLATFORM_TOOLS_DIR.iterdir():
                    if item.is_file():
                        item.chmod(item.stat().st_mode | 0o755)
            note("Installed portable platform-tools into ./tools/platform-tools")

            version, error = _adb_version_of(target_adb)
            if not version:
                raise RuntimeError(f"Portable ADB failed its version check: {error or 'unknown error'}")
            note(f"Verified: {version}")
        except Exception:
            if backup and backup.exists():
                shutil.rmtree(PLATFORM_TOOLS_DIR, ignore_errors=True)
                os.replace(backup, PLATFORM_TOOLS_DIR)
            raise
        else:
            if backup and backup.exists():
                shutil.rmtree(backup, ignore_errors=True)

        return {
            "ok": True,
            "url": url,
            "steps": steps,
            "status": adb_status(),
            "already_present": False,
        }
    finally:
        shutil.rmtree(staging, ignore_errors=True)


# ---------------------------------------------------------------------------
# ADB commands and devices
# ---------------------------------------------------------------------------


def run_adb(
    args: Iterable[str],
    serial: str | None = None,
    timeout: int = 30,
    check: bool = False,
) -> subprocess.CompletedProcess[str]:
    resolved = resolve_adb()
    adb_path = resolved["path"]
    if not adb_path:
        raise AdbError("ADB is unavailable. Download portable ADB or install platform-tools.")
    command = [str(adb_path)]
    if serial:
        command.extend(["-s", serial])
    command.extend(str(arg) for arg in args)
    try:
        proc = subprocess.run(
            command,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            **_subprocess_flags(),
        )
    except subprocess.TimeoutExpired as exc:
        raise AdbError(f"ADB command timed out after {timeout}s: {' '.join(args)}") from exc
    except OSError as exc:
        raise AdbError(f"Could not run ADB: {exc}") from exc
    if check and proc.returncode != 0:
        raise AdbError(_trim(proc.stderr or proc.stdout or f"ADB exited with {proc.returncode}"))
    return proc


def adb_shell(serial: str, command: str, timeout: int = 30, check: bool = False) -> subprocess.CompletedProcess[str]:
    return run_adb(["shell", command], serial=serial, timeout=timeout, check=check)


def pkill_speedtest(serial: str) -> None:
    try:
        adb_shell(serial, f"pkill -f {DEVICE_BINARY}", timeout=10)
    except AdbError:
        pass


def list_devices() -> dict[str, Any]:
    adb = adb_status()
    if not adb["ready"]:
        return {"devices": [], "error": "ADB is not ready", "adb": adb}
    try:
        proc = run_adb(["devices", "-l"], timeout=25)
    except AdbError as exc:
        return {"devices": [], "error": str(exc), "adb": adb}
    if proc.returncode != 0:
        return {
            "devices": [],
            "error": _trim(proc.stderr or proc.stdout or "adb devices failed"),
            "adb": adb,
        }

    devices: list[dict[str, Any]] = []
    for line in (proc.stdout or "").splitlines():
        line = line.strip()
        if not line or line.startswith("List of devices") or line.startswith("*"):
            continue
        match = re.match(r"^(\S+)\s+(\S+)(?:\s+(.*))?$", line)
        if not match:
            continue
        serial, state, tail = match.group(1), match.group(2), match.group(3) or ""
        attrs: dict[str, str] = {}
        for item in tail.split():
            if ":" in item:
                key, value = item.split(":", 1)
                attrs[key] = value
        device = {
            "serial": serial,
            "state": state,
            "model": (attrs.get("model") or "").replace("_", " "),
            "product": attrs.get("product", ""),
            "device": attrs.get("device", ""),
            "transport_id": attrs.get("transport_id", ""),
            "android": "",
            "abi": "",
            "authorized": state == "device",
        }
        if state == "device":
            try:
                props = adb_shell(
                    serial,
                    "getprop ro.product.model; getprop ro.build.version.release; getprop ro.product.cpu.abi",
                    timeout=10,
                )
                lines = [item.strip() for item in (props.stdout or "").splitlines()]
                if len(lines) >= 1 and lines[0]:
                    device["model"] = lines[0]
                if len(lines) >= 2:
                    device["android"] = lines[1]
                if len(lines) >= 3:
                    device["abi"] = lines[2]
            except AdbError:
                pass
        devices.append(device)

    devices.sort(key=lambda item: (not item["authorized"], item["model"].lower(), item["serial"]))
    unauthorized = [d for d in devices if not d["authorized"]]
    warning = None
    if unauthorized and not any(d["authorized"] for d in devices):
        warning = "Devices found but not authorized. Accept the USB debugging prompt on the phone."
    return {"devices": devices, "error": warning, "adb": adb}


# ---------------------------------------------------------------------------
# Ookla binary provisioning
# ---------------------------------------------------------------------------

OOKLA_ARCHES = {"aarch64", "armhf", "x86_64", "i386"}
ARCH_ALIASES = {
    "aarch64": "aarch64",
    "arm64": "aarch64",
    "arm64-v8a": "aarch64",
    "armhf": "armhf",
    "armv8l": "armhf",
    "armv7l": "armhf",
    "armv7": "armhf",
    "arm": "armhf",
    "armeabi-v7a": "armhf",
    "x86_64": "x86_64",
    "x86-64": "x86_64",
    "i686": "i386",
    "i386": "i386",
    "x86": "i386",
}
ELF_MACHINES = {"aarch64": 183, "armhf": 40, "x86_64": 62, "i386": 3}


def normalize_android_arch(raw: str) -> str:
    key = (raw or "").strip().lower()
    arch = ARCH_ALIASES.get(key)
    if arch not in OOKLA_ARCHES:
        raise RuntimeError(
            f"Unsupported Android CPU architecture '{raw or 'unknown'}'. "
            "Supported: aarch64 / armv7l / x86_64 / i386."
        )
    return arch


def device_architecture(serial: str) -> tuple[str, str]:
    proc = adb_shell(serial, "uname -m", timeout=10, check=False)
    raw = ""
    for line in (proc.stdout or "").splitlines():
        if line.strip():
            raw = line.strip()
    if proc.returncode != 0 or not raw:
        raise RuntimeError(_trim(proc.stderr or "Could not detect phone architecture with uname -m"))
    return raw, normalize_android_arch(raw)


def _elf_machine(path: Path) -> int | None:
    try:
        with path.open("rb") as handle:
            header = handle.read(20)
    except OSError:
        return None
    if len(header) < 20 or header[:4] != b"\x7fELF":
        return None
    endian = "little" if header[5] == 1 else "big"
    return int.from_bytes(header[18:20], endian)


def _verify_cached_binary(path: Path, arch: str) -> bool:
    if not path.is_file() or path.stat().st_size < 100_000:
        return False
    expected = ELF_MACHINES.get(arch)
    return expected is None or _elf_machine(path) == expected


def _extract_ookla_binary(archive: Path, binary: Path, arch: str) -> None:
    with tarfile.open(archive, "r:gz") as bundle:
        member = next(
            (item for item in bundle.getmembers() if item.isfile() and Path(item.name).name == "speedtest"),
            None,
        )
        if member is None:
            archive.unlink(missing_ok=True)
            raise RuntimeError("The Ookla archive did not contain a speedtest binary")
        extracted = bundle.extractfile(member)
        if extracted is None:
            raise RuntimeError("Could not read speedtest binary from archive")
        temporary = binary.with_name(binary.name + ".part")
        try:
            with temporary.open("wb") as handle:
                shutil.copyfileobj(extracted, handle, length=1024 * 256)
            if not IS_WINDOWS:
                temporary.chmod(0o755)
            if not _verify_cached_binary(temporary, arch):
                raise RuntimeError("Extracted Ookla binary failed its ELF architecture check")
            os.replace(temporary, binary)
        finally:
            temporary.unlink(missing_ok=True)


def ensure_ookla_binary(arch: str, force: bool = False) -> dict[str, Any]:
    arch = normalize_android_arch(arch)
    OOKLA_CACHE_DIR.mkdir(parents=True, exist_ok=True)
    binary = OOKLA_CACHE_DIR / f"speedtest-{arch}"
    archive = OOKLA_CACHE_DIR / f"ookla-speedtest-{OOKLA_CLI_VERSION}-linux-{arch}.tgz"
    url = OOKLA_URL_TEMPLATE.format(version=OOKLA_CLI_VERSION, arch=arch)

    if not force and _verify_cached_binary(binary, arch):
        return {"path": binary, "archive": archive if archive.exists() else None, "url": url, "downloaded": False, "arch": arch}

    binary.unlink(missing_ok=True)
    if force:
        archive.unlink(missing_ok=True)

    if not archive.exists():
        _download_file(url, archive, timeout=180)
        logger.info("Downloaded Ookla CLI archive: %s", archive.name)

    try:
        _extract_ookla_binary(archive, binary, arch)
    except (tarfile.TarError, EOFError):
        archive.unlink(missing_ok=True)
        _download_file(url, archive, timeout=180)
        logger.info("Re-downloaded corrupt Ookla CLI archive: %s", archive.name)
        _extract_ookla_binary(archive, binary, arch)

    return {"path": binary, "archive": archive, "url": url, "downloaded": True, "arch": arch}


def _patch_android_resolver(source: Path, destination: Path, arch: str) -> Path:
    """Point the static CLI at a resolv.conf path Android can actually use."""
    data = source.read_bytes()
    replacement = DEVICE_RESOLV_CONF.encode("utf-8")
    if len(replacement) != len(OOKLA_RESOLV_PATH):
        raise RuntimeError("Android resolver path must be the same length as /etc/resolv.conf")
    if data.count(OOKLA_RESOLV_PATH) < 1:
        raise RuntimeError(
            "This Ookla build has no /etc/resolv.conf reference to patch. "
            "Use a supported CLI version or update the Android DNS patch."
        )
    temporary = destination.with_name(destination.name + ".part")
    try:
        temporary.write_bytes(data.replace(OOKLA_RESOLV_PATH, replacement))
        if not IS_WINDOWS:
            temporary.chmod(0o755)
        if not _verify_cached_binary(temporary, arch):
            raise RuntimeError("Patched Ookla binary failed its ELF architecture check")
        os.replace(temporary, destination)
    finally:
        temporary.unlink(missing_ok=True)
    return destination


def ensure_android_binary(arch: str, force: bool = False) -> dict[str, Any]:
    cached = ensure_ookla_binary(arch, force=force)
    source = Path(cached["path"])
    patched = source.with_name(source.name + "-android")
    stale = force or not patched.is_file() or patched.stat().st_mtime < source.stat().st_mtime
    if stale or not _verify_cached_binary(patched, arch):
        _patch_android_resolver(source, patched, arch)
        logger.info("Prepared Android-patched Ookla binary: %s", patched.name)
    return {**cached, "path": patched, "source_path": source}


def _device_android_support(serial: str) -> bool:
    """True when the deployed binary and its Android DNS/CA files are current."""
    token = f"v1 {DEVICE_RESOLV_CONF} {DEVICE_CA_BUNDLE}"
    command = (
        f"test -s {DEVICE_RESOLV_CONF} && test -s {DEVICE_CA_BUNDLE} "
        f'&& test "$(cat {DEVICE_SUPPORT_MARKER} 2>/dev/null)" = "{token}"'
    )
    try:
        return adb_shell(serial, command, timeout=15).returncode == 0
    except AdbError:
        return False


def _write_device_file(serial: str, path: str, content: str) -> None:
    proc = adb_shell(serial, f"printf '%s' '{content}' > {path}", timeout=15)
    if proc.returncode != 0:
        raise RuntimeError(_trim(proc.stderr or proc.stdout or f"Could not write {path}"))


def prepare_android_support(serial: str) -> list[str]:
    """Write the resolv.conf and CA bundle the patched CLI needs on Android."""
    steps: list[str] = []
    resolv = "".join(f"nameserver {server}\n" for server in ANDROID_NAMESERVERS)
    _write_device_file(serial, DEVICE_RESOLV_CONF, resolv)
    steps.append(f"Wrote Android resolver config to {DEVICE_RESOLV_CONF}")

    dirs = " ".join(ANDROID_CA_DIRS)
    command = (
        f"rm -f {DEVICE_CA_BUNDLE}; "
        f'for d in {dirs}; do [ -d "$d" ] && cat "$d"/* >> {DEVICE_CA_BUNDLE}; done; '
        f"test -s {DEVICE_CA_BUNDLE}"
    )
    proc = adb_shell(serial, command, timeout=30)
    if proc.returncode != 0:
        raise RuntimeError(
            "Could not build the phone CA bundle from the Android trust store. "
            + _trim(proc.stderr or proc.stdout or "")
        )
    steps.append(f"Built CA bundle at {DEVICE_CA_BUNDLE}")

    _write_device_file(
        serial,
        DEVICE_SUPPORT_MARKER,
        f"v1 {DEVICE_RESOLV_CONF} {DEVICE_CA_BUNDLE}",
    )
    steps.append("Recorded Android support marker")
    return steps


def device_binary_status(serial: str, verify: bool = True) -> dict[str, Any]:
    arch_raw, arch = device_architecture(serial)
    exists_proc = adb_shell(serial, f"test -x {DEVICE_BINARY}", timeout=10)
    exists = exists_proc.returncode == 0
    support = _device_android_support(serial) if exists else False
    version = None
    error = None
    if exists and not support:
        error = "Android DNS/CA support files are missing or outdated. Provision the phone binary again."
    if exists and verify and not error:
        try:
            proc = adb_shell(serial, f"{DEVICE_BINARY} --version", timeout=35)
            output = (proc.stdout or proc.stderr or "").strip()
            if proc.returncode == 0 and output:
                version = next((line.strip() for line in output.splitlines() if line.strip()), "")
            else:
                error = _trim(output or f"speedtest --version exited with {proc.returncode}")
        except AdbError as exc:
            error = str(exc)
    return {
        "serial": serial,
        "ready": bool(exists and support and (version or not verify)),
        "exists": exists,
        "version": version,
        "error": error,
        "arch": arch,
        "arch_raw": arch_raw,
        "path": DEVICE_BINARY,
        "android_support": support,
        "resolv_conf": DEVICE_RESOLV_CONF,
        "ca_bundle": DEVICE_CA_BUNDLE,
        "cached_binary": str(OOKLA_CACHE_DIR / f"speedtest-{arch}-android"),
    }


def provision_device(serial: str, force: bool = False) -> dict[str, Any]:
    steps: list[str] = []

    def note(message: str) -> None:
        steps.append(message)
        logger.info("[%s] %s", serial, message)

    arch_raw, arch = device_architecture(serial)
    note(f"Phone architecture: {arch_raw} -> {arch}")

    if not force:
        current = device_binary_status(serial, verify=True)
        if current["ready"]:
            note(f"Binary already ready: {current['version'] or DEVICE_BINARY}")
            return {**current, "provisioned": False, "steps": steps}

    cached = ensure_android_binary(arch)
    note(
        f"Ookla CLI cache ready ({'downloaded' if cached['downloaded'] else 'cached'}): "
        f"{cached['path']}"
    )
    push = run_adb(["push", str(cached["path"]), DEVICE_BINARY], serial=serial, timeout=180)
    if push.returncode != 0:
        raise RuntimeError(_trim(push.stderr or push.stdout or "adb push failed"))
    note("Pushed Android-patched binary to " + DEVICE_BINARY)
    chmod = adb_shell(serial, f"chmod 755 {DEVICE_BINARY}", timeout=20)
    if chmod.returncode != 0:
        raise RuntimeError(_trim(chmod.stderr or chmod.stdout or "chmod failed"))
    note("Applied chmod 755")
    for step in prepare_android_support(serial):
        note(step)

    status = device_binary_status(serial, verify=True)
    if not status["ready"]:
        raise RuntimeError(status.get("error") or "Binary is present but did not run")
    note(f"Verified on phone: {status['version']}")
    return {**status, "provisioned": True, "steps": steps}


# ---------------------------------------------------------------------------
# Parsing helpers
# ---------------------------------------------------------------------------


def parse_json_payload(text: str) -> Any:
    """Parse normal JSON, JSON lines, or a JSON value embedded in chatter."""
    text = (text or "").strip()
    if not text:
        return None
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        pass

    parsed_lines: list[Any] = []
    for line in text.splitlines():
        line = line.strip().rstrip(",")
        if not line or line[0] not in "[{":
            continue
        try:
            parsed_lines.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    if len(parsed_lines) == 1:
        return parsed_lines[0]
    if parsed_lines:
        return parsed_lines

    decoder = json.JSONDecoder()
    found: list[Any] = []
    cursor = 0
    while cursor < len(text):
        positions = [pos for pos in (text.find("{", cursor), text.find("[", cursor)) if pos >= 0]
        if not positions:
            break
        start = min(positions)
        try:
            value, end = decoder.raw_decode(text[start:])
        except json.JSONDecodeError:
            cursor = start + 1
            continue
        found.append(value)
        cursor = start + max(end, 1)
    if len(found) == 1:
        return found[0]
    return found or None


def normalize_server(item: dict[str, Any]) -> dict[str, Any]:
    distance = _safe_float(item.get("distance"))
    return {
        "id": str(item.get("id") or item.get("serverId") or ""),
        "sponsor": str(item.get("sponsor") or ""),
        "name": str(item.get("name") or item.get("location") or ""),
        "country": str(item.get("country") or ""),
        "host": str(item.get("host") or ""),
        "distance": round(distance, 1) if distance is not None else None,
        "url": str(item.get("url") or ""),
    }


OOKLA_NETWORK_MARKERS = (
    "couldn't resolve host name",
    "hostnotfoundexception",
    "non-initialized socket",
)


def _ookla_failure_detail(raw: str) -> str:
    text = re.sub(r"\[\d{4}-\d{2}-\d{2}[^\]]*\]", "\n", raw or "")
    text = text.split('{"type"', 1)[0]
    lines: list[str] = []
    for line in text.splitlines():
        line = re.sub(r"\[\s*(?:error|warning|info|debug)\s*\]", "", line, flags=re.IGNORECASE)
        line = line.strip(" -")
        if not line or line in lines:
            continue
        lines.append(line if len(line) <= 180 else line[:177].rstrip() + "...")
    for line in lines:
        lowered = line.lower()
        if "resolve" in lowered or "configuration" in lowered:
            return line
    return lines[-1] if lines else ""


def describe_ookla_failure(raw: str) -> str:
    """Turn Ookla's noisy multi-line output into an actionable message."""
    text = _trim(raw, 4000)
    lowered = text.lower()
    if "ssl ca cert" in lowered or "ca-certificate" in lowered:
        message = (
            "The phone CA bundle is missing or unreadable. Click 'Provision Phone Binary' "
            "to rebuild it from the Android trust store."
        )
    elif any(marker in lowered for marker in OOKLA_NETWORK_MARKERS):
        message = (
            "The phone binary could not resolve Ookla's host. Re-provision it with "
            "'Provision Phone Binary' to install the Android DNS fix, then check the phone's "
            "internet connection, VPN, Private DNS, or captive portal."
        )
    elif "permission denied" in lowered:
        message = "The phone refused to execute the Ookla binary. Provision it again with 'Provision Phone Binary'."
    elif "no such file" in lowered or "not found" in lowered:
        message = "The Ookla binary is missing on the phone. Provision it first."
    else:
        return text or "Ookla failed without an error message"
    detail = _ookla_failure_detail(text)
    return f"{message} ({detail})" if detail and detail.lower() not in message.lower() else message


def fetch_nearby_servers(serial: str) -> dict[str, Any]:
    binary = device_binary_status(serial, verify=False)
    if not binary["exists"]:
        raise RuntimeError("Phone binary is not provisioned. Use 'Provision Phone Binary' first.")
    if not binary["android_support"]:
        raise RuntimeError(
            "Android DNS/CA support files are missing or outdated. "
            "Use 'Provision Phone Binary' first."
        )
    proc = adb_shell(
        serial,
        f"{DEVICE_BINARY} --accept-license --accept-gdpr --ca-certificate={DEVICE_CA_BUNDLE} "
        "--servers --format=json",
        timeout=90,
    )
    if proc.returncode != 0:
        raw = proc.stderr or proc.stdout or "speedtest --servers failed"
        logger.warning("%s: speedtest --servers failed: %s", serial, _trim(raw, 2000))
        raise RuntimeError(describe_ookla_failure(raw))
    payload = parse_json_payload(proc.stdout or "")
    if isinstance(payload, dict):
        payload = payload.get("servers") or payload.get("result") or []
    if not isinstance(payload, list):
        raise RuntimeError("Could not parse the nearby server list returned by Ookla")

    servers: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in payload:
        if not isinstance(item, dict):
            continue
        server = normalize_server(item)
        if not server["id"] or server["id"] in seen:
            continue
        seen.add(server["id"])
        servers.append(server)
    servers.sort(key=lambda item: (item["distance"] is None, item["distance"] or 0, item["sponsor"]))
    return {"serial": serial, "servers": servers, "count": len(servers), "arch": binary["arch"]}


def _parse_ssid_rssi(text: str) -> tuple[str | None, float | None, str | None]:
    ssid = None
    rssi = None
    link = None
    ssid_match = re.search(r"SSID:\s*(?:\"([^\"]*)\"|([^,\r\n]+))", text, re.IGNORECASE)
    if ssid_match:
        value = (ssid_match.group(1) if ssid_match.group(1) is not None else ssid_match.group(2) or "").strip()
        if value and "<unknown" not in value.lower() and value.lower() not in {"none", "null", "0x"}:
            ssid = value
    rssi_match = re.search(r"RSSI:\s*(-?\d+)", text, re.IGNORECASE)
    if rssi_match:
        rssi = _safe_float(rssi_match.group(1))
    link_match = re.search(r"Link speed:\s*([0-9.]+)\s*Mbps", text, re.IGNORECASE)
    if link_match:
        link = f"{link_match.group(1)} Mbps"
    return ssid, rssi, link


def capture_network_context(serial: str) -> dict[str, Any]:
    wifi_text = ""
    wifi_proc = adb_shell(serial, "cmd wifi status", timeout=15)
    if wifi_proc.returncode == 0:
        wifi_text = wifi_proc.stdout or ""
    dump_proc = None
    if not wifi_text or "SSID:" not in wifi_text:
        dump_proc = adb_shell(serial, "dumpsys wifi", timeout=25)
        if dump_proc.returncode == 0:
            wifi_text = (wifi_text + "\n" + (dump_proc.stdout or "")) if wifi_text else (dump_proc.stdout or "")

    connect_proc = adb_shell(serial, "dumpsys connectivity", timeout=25)
    connectivity = (connect_proc.stdout or "") if connect_proc.returncode == 0 else ""

    if all(proc is not None and proc.returncode != 0 for proc in (wifi_proc, dump_proc, connect_proc)):
        raise RuntimeError(
            _trim(
                wifi_proc.stderr
                or connect_proc.stderr
                or (dump_proc.stderr if dump_proc else "")
                or "The phone did not respond to ADB network queries"
            )
        )

    ssid, rssi, link_speed = _parse_ssid_rssi(wifi_text)
    network_type = None
    cellular_type = None
    transport_match = re.search(r"Transports:\s*([^\r\n]+)", connectivity)
    if transport_match:
        transports = transport_match.group(1).upper()
        if "WIFI" in transports:
            network_type = "Wi-Fi"
        elif "CELLULAR" in transports:
            network_type = "Cellular"
        elif "ETHERNET" in transports:
            network_type = "Ethernet"
        elif "VPN" in transports:
            network_type = "VPN"
    network_info = re.search(r"NetworkInfo:\s*type:\s*([A-Z]+)(?:\[([^\]]+)\])?", connectivity)
    if network_info:
        if network_info.group(2):
            cellular_type = network_info.group(2)
        if network_type is None:
            value = network_info.group(1).upper()
            network_type = {"WIFI": "Wi-Fi", "MOBILE": "Cellular", "ETHERNET": "Ethernet"}.get(value, value.title())
    if network_type is None:
        if ssid:
            network_type = "Wi-Fi"
        elif cellular_type:
            network_type = "Cellular"

    cell_proc = adb_shell(serial, "getprop gsm.network.type", timeout=10)
    cell_prop = (cell_proc.stdout or "").strip()
    if cell_proc.returncode == 0 and cell_prop and cell_prop.lower() not in {"unknown", "none", ""}:
        cellular_type = cellular_type or cell_prop

    pieces: list[str] = []
    if network_type:
        pieces.append(network_type)
    if cellular_type:
        pieces.append(cellular_type)
    if ssid:
        pieces.append(ssid)
    if rssi is not None:
        pieces.append(f"{rssi:g} dBm")
    display = " · ".join(pieces) if pieces else "Network context unavailable"

    return {
        "serial": serial,
        "network_type": network_type or "",
        "ssid": ssid or "",
        "rssi_dbm": rssi,
        "link_speed": link_speed or "",
        "cellular_type": cellular_type or "",
        "display": display,
        "captured_at": utc_now(),
    }


def _normalize_result_server(server: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": str(server.get("id") or ""),
        "sponsor": str(server.get("sponsor") or server.get("name") or ""),
        "name": str(server.get("name") or server.get("location") or ""),
        "country": str(server.get("country") or ""),
        "host": str(server.get("host") or ""),
        "ip": str(server.get("ip") or ""),
        "port": str(server.get("port") or ""),
        "url": str(server.get("url") or ""),
    }


def _parse_speedtest_message(message: dict[str, Any]) -> dict[str, Any] | None:
    kind = str(message.get("type") or "").lower()
    if kind == "result" or (not kind and "result" in message and "download" in message):
        ping = message.get("ping") or {}
        download = message.get("download") or {}
        upload = message.get("upload") or {}
        result = message.get("result") or {}
        server = message.get("server") or {}
        url = ""
        if isinstance(result, dict):
            url = str(result.get("url") or "")
        elif isinstance(result, str):
            url = result
        return {
            "final": True,
            "phase": "result",
            "download_mbps": _round((_safe_float(download.get("bandwidth")) or 0) * 8 / 1_000_000),
            "upload_mbps": _round((_safe_float(upload.get("bandwidth")) or 0) * 8 / 1_000_000),
            "ping_ms": _round(ping.get("latency")),
            "jitter_ms": _round(ping.get("jitter")),
            "packet_loss": _round(message.get("packetLoss")),
            "download_bytes": int(_safe_float(download.get("bytes")) or 0),
            "upload_bytes": int(_safe_float(upload.get("bytes")) or 0),
            "server": _normalize_result_server(server) if isinstance(server, dict) else {},
            "result_url": url,
            "raw": message,
        }

    if kind == "ping":
        ping = message.get("ping") or {}
        return {
            "final": False,
            "phase": "ping",
            "progress": _safe_float(ping.get("progress")),
            "ping_ms": _round(ping.get("latency")),
            "jitter_ms": _round(ping.get("jitter")),
        }
    if kind in {"download", "upload"}:
        data = message.get(kind) or {}
        bandwidth = _safe_float(data.get("bandwidth")) or 0
        payload: dict[str, Any] = {
            "final": False,
            "phase": kind,
            "progress": _safe_float(data.get("progress")),
            "bandwidth_bps": int(bandwidth),
            f"{kind}_mbps": _round(bandwidth * 8 / 1_000_000),
            f"{kind}_bytes": int(_safe_float(data.get("bytes")) or 0),
        }
        if isinstance(message.get("server"), dict):
            payload["server"] = _normalize_result_server(message["server"])
        return payload
    return None


# ---------------------------------------------------------------------------
# SQLite persistence
# ---------------------------------------------------------------------------

PUBLIC_COLUMNS = [
    "id",
    "batch_id",
    "serial",
    "device_model",
    "started_at",
    "finished_at",
    "iteration",
    "status",
    "error",
    "server_id",
    "server_name",
    "server_sponsor",
    "server_country",
    "server_host",
    "server_url",
    "ping_ms",
    "jitter_ms",
    "packet_loss",
    "download_mbps",
    "upload_mbps",
    "download_bytes",
    "upload_bytes",
    "network_label",
    "network_type",
    "ssid",
    "rssi_dbm",
    "link_speed",
    "cellular_type",
    "result_url",
]

INSERT_COLUMNS = PUBLIC_COLUMNS[1:] + ["raw_json"]

SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_id TEXT,
    serial TEXT,
    device_model TEXT,
    started_at TEXT,
    finished_at TEXT,
    iteration INTEGER,
    status TEXT,
    error TEXT,
    server_id TEXT,
    server_name TEXT,
    server_sponsor TEXT,
    server_country TEXT,
    server_host TEXT,
    server_url TEXT,
    ping_ms REAL,
    jitter_ms REAL,
    packet_loss REAL,
    download_mbps REAL,
    upload_mbps REAL,
    download_bytes INTEGER,
    upload_bytes INTEGER,
    network_label TEXT,
    network_type TEXT,
    ssid TEXT,
    rssi_dbm REAL,
    link_speed TEXT,
    cellular_type TEXT,
    result_url TEXT,
    raw_json TEXT
);
CREATE INDEX IF NOT EXISTS idx_runs_batch ON runs(batch_id);
CREATE INDEX IF NOT EXISTS idx_runs_created ON runs(id DESC);
"""


def db_connect() -> sqlite3.Connection:
    connection = sqlite3.connect(DB_PATH, timeout=20)
    connection.row_factory = sqlite3.Row
    return connection


def init_db() -> None:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    with db_connect() as connection:
        connection.execute("PRAGMA journal_mode=WAL")
        connection.executescript(SCHEMA)


def insert_run(record: dict[str, Any]) -> dict[str, Any]:
    payload = {column: record.get(column) for column in INSERT_COLUMNS}
    placeholders = ", ".join("?" for _ in INSERT_COLUMNS)
    with db_connect() as connection:
        cursor = connection.execute(
            f"INSERT INTO runs ({', '.join(INSERT_COLUMNS)}) VALUES ({placeholders})",
            [payload[column] for column in INSERT_COLUMNS],
        )
        record = dict(record)
        record["id"] = cursor.lastrowid
        connection.commit()
    return {column: record.get(column) for column in PUBLIC_COLUMNS}


def get_runs(limit: int | None = 200, batch_id: str | None = None) -> list[dict[str, Any]]:
    query = f"SELECT {', '.join(PUBLIC_COLUMNS)} FROM runs"
    params: list[Any] = []
    if batch_id:
        query += " WHERE batch_id = ?"
        params.append(batch_id)
    query += " ORDER BY id DESC"
    if limit:
        query += " LIMIT ?"
        params.append(int(limit))
    with db_connect() as connection:
        rows = connection.execute(query, params).fetchall()
    return [dict(row) for row in rows]


def count_runs() -> int:
    with db_connect() as connection:
        row = connection.execute("SELECT COUNT(*) AS total FROM runs").fetchone()
    return int(row["total"] if row else 0)


def delete_runs() -> int:
    with db_connect() as connection:
        row = connection.execute("SELECT COUNT(*) AS total FROM runs").fetchone()
        total = int(row["total"] if row else 0)
        connection.execute("DELETE FROM runs")
        connection.execute("DELETE FROM sqlite_sequence WHERE name = 'runs'")
        connection.commit()
    return total


def compute_stats(rows: list[dict[str, Any]]) -> dict[str, Any]:
    ok_rows = [row for row in rows if row.get("status") == "ok"]
    payload: dict[str, Any] = {"count": len(ok_rows)}
    for key in ("download_mbps", "upload_mbps", "ping_ms", "jitter_ms"):
        values = [float(row[key]) for row in ok_rows if _safe_float(row.get(key)) is not None]
        if values:
            payload[key] = {
                "min": round(min(values), 2),
                "avg": round(sum(values) / len(values), 2),
                "max": round(max(values), 2),
            }
        else:
            payload[key] = {"min": None, "avg": None, "max": None}
    return payload


# ---------------------------------------------------------------------------
# Event bus and batch state
# ---------------------------------------------------------------------------


class EventBus:
    def __init__(self) -> None:
        self._subscribers: set[asyncio.Queue[dict[str, Any]]] = set()
        self._lock = asyncio.Lock()

    async def publish(self, event: dict[str, Any]) -> None:
        async with self._lock:
            subscribers = list(self._subscribers)
        for queue in subscribers:
            try:
                queue.put_nowait(event)
            except asyncio.QueueFull:
                try:
                    queue.get_nowait()
                    queue.put_nowait(event)
                except (asyncio.QueueEmpty, asyncio.QueueFull):
                    pass

    async def subscribe(self) -> asyncio.Queue[dict[str, Any]]:
        queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=500)
        async with self._lock:
            self._subscribers.add(queue)
        return queue

    async def unsubscribe(self, queue: asyncio.Queue[dict[str, Any]]) -> None:
        async with self._lock:
            self._subscribers.discard(queue)


BUS = EventBus()


class AppState:
    def __init__(self) -> None:
        self.running = False
        self.stopping = False
        self.batch_id: str | None = None
        self.total_runs = 1
        self.iteration = 0
        self.delay_seconds = 0
        self.started_at: str | None = None
        self.finished_at: str | None = None
        self.config: dict[str, Any] = {}
        self.devices: dict[str, dict[str, Any]] = {}
        self.stop_event: asyncio.Event | None = None
        self.task: asyncio.Task[Any] | None = None
        self.last_message = "Idle"

    def reset(self, config: dict[str, Any], models: dict[str, str]) -> None:
        self.running = True
        self.stopping = False
        self.batch_id = time.strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:6]
        self.total_runs = int(config["runs"])
        self.iteration = 0
        self.delay_seconds = int(config["delay_seconds"])
        self.started_at = utc_now()
        self.finished_at = None
        self.config = {
            "serials": list(config["serials"]),
            "runs": int(config["runs"]),
            "delay_seconds": int(config["delay_seconds"]),
            "server_id": config.get("server_id"),
            "network_label": config.get("network_label", ""),
            "auto_network_capture": bool(config.get("auto_network_capture", True)),
        }
        self.devices = {
            serial: {
                "serial": serial,
                "model": models.get(serial, serial),
                "status": "idle",
                "phase": "waiting",
                "progress": 0,
                "live": {},
                "error": "",
            }
            for serial in config["serials"]
        }
        self.stop_event = asyncio.Event()
        self.task = None
        self.last_message = "Starting batch"

    def snapshot(self) -> dict[str, Any]:
        return {
            "running": self.running,
            "stopping": self.stopping,
            "batch_id": self.batch_id,
            "total_runs": self.total_runs,
            "iteration": self.iteration,
            "delay_seconds": self.delay_seconds,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "config": dict(self.config),
            "devices": {
                serial: {
                    **{key: value for key, value in device.items() if key != "live"},
                    "live": dict(device.get("live") or {}),
                }
                for serial, device in self.devices.items()
            },
            "last_message": self.last_message,
        }


STATE = AppState()


async def app_log(message: str, level: str = "info") -> None:
    entry = {"ts": utc_now(), "level": level, "message": message}
    LOG_BUFFER.append(entry)
    log_method = getattr(logger, level, logger.info)
    log_method(message)
    await BUS.publish({"type": "log", **entry})


# ---------------------------------------------------------------------------
# Speedtest execution
# ---------------------------------------------------------------------------


def build_speedtest_command(serial: str, server_id: str | None) -> list[str]:
    resolved = resolve_adb()
    if not resolved["path"]:
        raise AdbError("ADB is unavailable. Download portable ADB first.")
    command = [
        str(resolved["path"]),
        "-s",
        serial,
        "shell",
        DEVICE_BINARY,
        "--accept-license",
        "--accept-gdpr",
        f"--ca-certificate={DEVICE_CA_BUNDLE}",
        "--format=json",
        "--progress=yes",
    ]
    if server_id:
        command.append(f"--server-id={server_id}")
    return command


async def _collect_stderr(stream: asyncio.StreamReader) -> str:
    chunks: list[str] = []
    total = 0
    try:
        while True:
            data = await stream.read(4096)
            if not data:
                break
            text = _decode(data)
            chunks.append(text)
            total += len(text)
            if total > 16000:
                break
    except (asyncio.CancelledError, OSError):
        pass
    return _trim("".join(chunks), 4000)


def _base_record(
    *,
    batch_id: str,
    serial: str,
    model: str,
    iteration: int,
    started_at: str,
    config: dict[str, Any],
    network: dict[str, Any],
) -> dict[str, Any]:
    user_label = str(config.get("network_label") or "").strip()
    auto_display = str(network.get("display") or "").strip()
    return {
        "batch_id": batch_id,
        "serial": serial,
        "device_model": model,
        "started_at": started_at,
        "finished_at": None,
        "iteration": iteration,
        "status": "ok",
        "error": "",
        "server_id": "",
        "server_name": "",
        "server_sponsor": "",
        "server_country": "",
        "server_host": "",
        "server_url": "",
        "ping_ms": None,
        "jitter_ms": None,
        "packet_loss": None,
        "download_mbps": None,
        "upload_mbps": None,
        "download_bytes": None,
        "upload_bytes": None,
        "network_label": user_label or auto_display,
        "network_type": str(network.get("network_type") or ""),
        "ssid": str(network.get("ssid") or ""),
        "rssi_dbm": _round(network.get("rssi_dbm")),
        "link_speed": str(network.get("link_speed") or ""),
        "cellular_type": str(network.get("cellular_type") or ""),
        "result_url": "",
        "raw_json": "",
    }


async def _run_one(
    serial: str,
    model: str,
    iteration: int,
    config: dict[str, Any],
    batch_id: str,
) -> dict[str, Any]:
    run_key = f"{batch_id}:{iteration}:{serial}"
    started_at = utc_now()
    network: dict[str, Any] = {}
    device_state = STATE.devices.setdefault(serial, {})
    device_state.update({"status": "running", "phase": "context", "progress": 0, "error": "", "live": {}})

    if config.get("auto_network_capture"):
        try:
            network = await asyncio.to_thread(capture_network_context, serial)
        except Exception as exc:  # best effort context, never fatal
            await app_log(f"{model}: network context capture failed: {exc}", "warning")

    record = _base_record(
        batch_id=batch_id,
        serial=serial,
        model=model,
        iteration=iteration,
        started_at=started_at,
        config=config,
        network=network,
    )
    await BUS.publish(
        {
            "type": "run_start",
            "run_key": run_key,
            "serial": serial,
            "model": model,
            "iteration": iteration,
            "batch_id": batch_id,
            "started_at": started_at,
            "network": network,
            "server_id": config.get("server_id"),
        }
    )
    await app_log(
        f"Run {iteration if config['runs'] else '∞'} started on {model} ({serial})"
        + (f" · {record['network_label']}" if record["network_label"] else "")
    )

    stop_event = STATE.stop_event or asyncio.Event()
    if stop_event.is_set():
        record.update({"status": "aborted", "error": "Stopped by user", "finished_at": utc_now()})
        saved = await asyncio.to_thread(insert_run, record)
        device_state.update({"status": "aborted", "phase": "stopped"})
        await BUS.publish({"type": "run_complete", "record": saved})
        return saved

    partial: dict[str, Any] = {}
    final: dict[str, Any] | None = None
    error = ""
    status = "ok"
    stderr_text = ""
    proc: asyncio.subprocess.Process | None = None
    stderr_task: asyncio.Task[str] | None = None
    last_output = time.monotonic()
    deadline = last_output + 600
    pkill_sent = False

    try:
        command = build_speedtest_command(serial, config.get("server_id"))
        proc = await asyncio.create_subprocess_exec(
            *command,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            **_subprocess_flags(),
        )
        ACTIVE_PROCS[serial] = proc
        assert proc.stderr is not None
        stderr_task = asyncio.create_task(_collect_stderr(proc.stderr))

        assert proc.stdout is not None
        while True:
            if stop_event.is_set() and not pkill_sent:
                pkill_sent = True
                await asyncio.to_thread(pkill_speedtest, serial)
                await asyncio.sleep(0.4)
                if proc.returncode is None:
                    proc.kill()

            try:
                chunk = await asyncio.wait_for(proc.stdout.readline(), timeout=1.0)
            except asyncio.TimeoutError:
                now = time.monotonic()
                if now > deadline:
                    raise TimeoutError("Speedtest produced no output for 10 minutes")
                if now - last_output > 120:
                    raise TimeoutError("Speedtest stalled for 120 seconds with no progress output")
                if stop_event.is_set() and pkill_sent and proc.returncode is None:
                    proc.kill()
                continue

            if not chunk:
                break
            last_output = time.monotonic()
            text = _decode(chunk).replace("\r", "\n")
            for line in text.splitlines():
                line = line.strip()
                if not line:
                    continue
                try:
                    message = json.loads(line)
                except json.JSONDecodeError:
                    if len(line) < 500:
                        await app_log(f"{model}: {line}", "debug")
                    continue
                if not isinstance(message, dict):
                    continue
                parsed = _parse_speedtest_message(message)
                if parsed is None:
                    continue
                if parsed.get("final"):
                    final = parsed
                    partial.update(parsed)
                    continue
                for key in (
                    "phase",
                    "progress",
                    "ping_ms",
                    "jitter_ms",
                    "packet_loss",
                    "download_mbps",
                    "upload_mbps",
                    "download_bytes",
                    "upload_bytes",
                    "server",
                ):
                    if key in parsed and parsed[key] is not None:
                        partial[key] = parsed[key]
                live = {
                    "download_mbps": partial.get("download_mbps"),
                    "upload_mbps": partial.get("upload_mbps"),
                    "ping_ms": partial.get("ping_ms"),
                    "jitter_ms": partial.get("jitter_ms"),
                    "packet_loss": partial.get("packet_loss"),
                    "server": partial.get("server"),
                }
                device_state.update(
                    {
                        "phase": parsed.get("phase", "running"),
                        "progress": _safe_float(parsed.get("progress")) or 0,
                        "live": live,
                    }
                )
                await BUS.publish(
                    {
                        "type": "progress",
                        "run_key": run_key,
                        "serial": serial,
                        "model": model,
                        "iteration": iteration,
                        "phase": parsed.get("phase", "running"),
                        "progress": _safe_float(parsed.get("progress")),
                        "download_mbps": partial.get("download_mbps"),
                        "upload_mbps": partial.get("upload_mbps"),
                        "ping_ms": partial.get("ping_ms"),
                        "jitter_ms": partial.get("jitter_ms"),
                        "packet_loss": partial.get("packet_loss"),
                        "server": partial.get("server"),
                    }
                )

        return_code = await proc.wait()
        if stderr_task is not None:
            stderr_text = await stderr_task

        if final is None:
            if stop_event.is_set():
                status = "aborted"
                error = "Stopped by user"
            elif return_code != 0:
                status = "error"
                error = stderr_text or f"speedtest exited with code {return_code}"
            else:
                status = "error"
                error = stderr_text or "Speedtest finished without a result payload"
        else:
            status = "ok"
            error = ""
    except asyncio.CancelledError:
        status = "aborted"
        error = "Server shutting down"
        raise
    except Exception as exc:
        status = "error"
        error = str(exc)
    finally:
        if proc is not None and proc.returncode is None:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
            try:
                await asyncio.wait_for(proc.wait(), timeout=5)
            except (asyncio.TimeoutError, ProcessLookupError):
                pass
        if stderr_task is not None:
            try:
                stderr_text = await asyncio.wait_for(stderr_task, timeout=3)
            except (asyncio.TimeoutError, asyncio.CancelledError):
                stderr_task.cancel()
        ACTIVE_PROCS.pop(serial, None)

    if final:
        record.update(
            {
                "ping_ms": final.get("ping_ms"),
                "jitter_ms": final.get("jitter_ms"),
                "packet_loss": final.get("packet_loss"),
                "download_mbps": final.get("download_mbps"),
                "upload_mbps": final.get("upload_mbps"),
                "download_bytes": final.get("download_bytes"),
                "upload_bytes": final.get("upload_bytes"),
                "result_url": final.get("result_url", ""),
                "raw_json": json.dumps(final.get("raw") or {}, ensure_ascii=False),
            }
        )
        server = final.get("server") or {}
        record.update(
            {
                "server_id": server.get("id", ""),
                "server_name": server.get("name", ""),
                "server_sponsor": server.get("sponsor", ""),
                "server_country": server.get("country", ""),
                "server_host": server.get("host", ""),
                "server_url": server.get("url", ""),
            }
        )
    else:
        for key in ("ping_ms", "jitter_ms", "packet_loss", "download_mbps", "upload_mbps", "download_bytes", "upload_bytes"):
            record[key] = partial.get(key)

    if status == "error":
        raw_error = error or stderr_text or "Speedtest failed"
        logger.warning("%s: speedtest failed: %s", serial, _trim(raw_error, 2000))
        error = describe_ookla_failure(raw_error)
    record.update(
        {
            "status": status,
            "error": _trim(error or stderr_text, 2000),
            "finished_at": utc_now(),
        }
    )
    saved = await asyncio.to_thread(insert_run, record)

    if status == "ok":
        device_state.update({"status": "ok", "phase": "complete", "progress": 1, "live": {
            "download_mbps": saved.get("download_mbps"),
            "upload_mbps": saved.get("upload_mbps"),
            "ping_ms": saved.get("ping_ms"),
            "jitter_ms": saved.get("jitter_ms"),
            "packet_loss": saved.get("packet_loss"),
            "server": {"id": saved.get("server_id"), "name": saved.get("server_name"),
                       "sponsor": saved.get("server_sponsor"), "country": saved.get("server_country"),
                       "host": saved.get("server_host")},
        }})
        await app_log(
            f"{model} · run {iteration}: ↓ {saved.get('download_mbps')} Mbps · "
            f"↑ {saved.get('upload_mbps')} Mbps · {saved.get('ping_ms')} ms"
        )
    else:
        device_state.update({"status": status, "phase": "stopped" if status == "aborted" else "error",
                             "error": record["error"]})
        await app_log(f"{model} · run {iteration} {status}: {record['error']}", "warning" if status == "aborted" else "error")

    await BUS.publish({"type": "run_complete", "record": saved})
    return saved


async def _countdown(seconds: int, iteration: int, total_runs: int) -> None:
    stop_event = STATE.stop_event or asyncio.Event()
    remaining = max(0, int(seconds))
    STATE.last_message = f"Cooldown before next run: {remaining}s"
    while remaining > 0 and not stop_event.is_set():
        await BUS.publish(
            {
                "type": "countdown",
                "seconds": remaining,
                "iteration": iteration,
                "next_iteration": iteration + 1,
                "total_runs": total_runs,
            }
        )
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=1)
            break
        except asyncio.TimeoutError:
            remaining -= 1
    if not stop_event.is_set():
        await BUS.publish(
            {
                "type": "countdown",
                "seconds": 0,
                "iteration": iteration,
                "next_iteration": iteration + 1,
                "total_runs": total_runs,
            }
        )


async def _run_batch(config: dict[str, Any], models: dict[str, str], batch_id: str) -> None:
    stop_event = STATE.stop_event or asyncio.Event()
    serials = list(config["serials"])
    total_runs = int(config["runs"])
    try:
        iteration = 1
        while not stop_event.is_set():
            STATE.iteration = iteration
            STATE.last_message = f"Running iteration {iteration}" + (f" of {total_runs}" if total_runs else " (continuous)")
            await BUS.publish({"type": "batch", "batch": STATE.snapshot()})
            await asyncio.gather(
                *(
                    _run_one(serial, models.get(serial, serial), iteration, config, batch_id)
                    for serial in serials
                ),
                return_exceptions=True,
            )

            if stop_event.is_set():
                break
            if total_runs and iteration >= total_runs:
                break
            await _countdown(int(config["delay_seconds"]), iteration, total_runs)
            iteration += 1

        if stop_event.is_set():
            STATE.last_message = "Batch stopped by user"
        else:
            STATE.last_message = f"Batch complete · {iteration} iteration(s)"
    except asyncio.CancelledError:
        STATE.last_message = "Batch cancelled"
        raise
    except Exception as exc:
        STATE.last_message = f"Batch failed: {exc}"
        await app_log(f"Batch failed: {exc}", "error")
    finally:
        STATE.running = False
        STATE.stopping = False
        STATE.finished_at = utc_now()
        STATE.task = None
        for serial in list(ACTIVE_PROCS):
            proc = ACTIVE_PROCS.pop(serial, None)
            if proc and proc.returncode is None:
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass
        await BUS.publish({"type": "batch", "batch": STATE.snapshot()})
        await app_log(STATE.last_message)


async def _preflight(config: dict[str, Any]) -> dict[str, str]:
    adb = await asyncio.to_thread(adb_status)
    if not adb["ready"]:
        raise RuntimeError("ADB is not ready. Download portable ADB first.")
    payload = await asyncio.to_thread(list_devices)
    available = {device["serial"]: device for device in payload["devices"] if device["state"] == "device"}
    missing = [serial for serial in config["serials"] if serial not in available]
    if missing:
        raise RuntimeError(
            "These devices are not connected/authorized: " + ", ".join(missing)
            + ". Accept the USB debugging prompt and refresh devices."
        )
    models: dict[str, str] = {}
    for serial in config["serials"]:
        status = await asyncio.to_thread(device_binary_status, serial, True)
        if not status["ready"]:
            raise RuntimeError(
                f"Phone binary is not ready on {available[serial]['model']} ({serial}): "
                f"{status.get('error') or 'not provisioned'}. "
                "Click 'Provision Phone Binary'."
            )
        models[serial] = available[serial]["model"] or serial
    return models


# ---------------------------------------------------------------------------
# API models
# ---------------------------------------------------------------------------


class InstallRequest(BaseModel):
    force: bool = True


class SettingsRequest(BaseModel):
    adb_path: str = Field(default="", max_length=1000)


class ProvisionRequest(BaseModel):
    serial: str | None = Field(default=None, max_length=200)
    serials: list[str] = Field(default_factory=list)
    force: bool = False


class BatchRequest(BaseModel):
    serials: list[str] = Field(min_length=1, max_length=16)
    runs: int = Field(default=1, ge=0, le=10000)
    delay_seconds: int = Field(default=0, ge=0, le=300)
    server_id: str | None = Field(default=None, max_length=24)
    network_label: str = Field(default="", max_length=120)
    auto_network_capture: bool = True

    @field_validator("serials")
    @classmethod
    def clean_serials(cls, value: list[str]) -> list[str]:
        cleaned: list[str] = []
        for item in value:
            serial = str(item).strip()
            if serial and serial not in cleaned:
                cleaned.append(serial)
        if not cleaned:
            raise ValueError("Select at least one device")
        return cleaned

    @field_validator("server_id")
    @classmethod
    def clean_server_id(cls, value: str | None) -> str | None:
        value = (value or "").strip()
        if not value:
            return None
        if not value.isdigit():
            raise ValueError("Server ID must contain only digits")
        return value

    @field_validator("network_label")
    @classmethod
    def clean_label(cls, value: str) -> str:
        return (value or "").strip()


# ---------------------------------------------------------------------------
# FastAPI app
# ---------------------------------------------------------------------------


@asynccontextmanager
async def lifespan(_: FastAPI):
    init_db()
    adb = await asyncio.to_thread(adb_status)
    logger.info("%s v%s", APP_NAME, APP_VERSION)
    logger.info("ADB: %s · %s", adb["label"], adb["path"] or "no executable")
    if not adb["ready"]:
        logger.warning("No ADB available. Use the web UI to download portable platform-tools.")
    elif not adb["portable_ready"]:
        logger.info("Portable ADB is not installed; currently using %s", adb["source"])
    logger.info("Dashboard: http://localhost:%s  ·  database: %s", BIND_PORT, DB_PATH)
    yield
    if STATE.task is not None and not STATE.task.done():
        if STATE.stop_event:
            STATE.stop_event.set()
        for serial in list(ACTIVE_PROCS):
            await asyncio.to_thread(pkill_speedtest, serial)
            proc = ACTIVE_PROCS.get(serial)
            if proc and proc.returncode is None:
                proc.kill()
        try:
            await asyncio.wait_for(STATE.task, timeout=8)
        except (asyncio.TimeoutError, asyncio.CancelledError):
            STATE.task.cancel()


app = FastAPI(title=APP_NAME, version=APP_VERSION, lifespan=lifespan)


@app.get("/api/health")
async def api_health() -> dict[str, Any]:
    return {
        "ok": True,
        "app": APP_NAME,
        "version": APP_VERSION,
        "time": utc_now(),
        "database": str(DB_PATH),
        "runs": await asyncio.to_thread(count_runs),
    }


@app.get("/api/status")
async def api_status() -> dict[str, Any]:
    adb = await asyncio.to_thread(adb_status)
    return {
        "app": APP_NAME,
        "version": APP_VERSION,
        "time": utc_now(),
        "host": {
            "os": host_os_key(),
            "arch": host_arch(),
            "platform": platform.platform(),
            "download_url": platform_tools_url(),
        },
        "adb": adb,
        "settings": load_settings(),
        "ookla": {
            "version": OOKLA_CLI_VERSION,
            "cache_dir": str(OOKLA_CACHE_DIR),
            "device_path": DEVICE_BINARY,
        },
        "batch": STATE.snapshot(),
        "results_total": await asyncio.to_thread(count_runs),
        "database": str(DB_PATH),
    }


@app.get("/api/adb/status")
async def api_adb_status() -> dict[str, Any]:
    return await asyncio.to_thread(adb_status)


@app.post("/api/adb/install")
async def api_adb_install(payload: InstallRequest | None = None) -> dict[str, Any]:
    force = payload.force if payload else True
    try:
        result = await asyncio.to_thread(install_portable_adb, force)
    except Exception as exc:
        logger.exception("Portable ADB install failed")
        raise HTTPException(status_code=500, detail=str(exc)) from exc
    await BUS.publish({"type": "adb_status", "status": result["status"]})
    await app_log(f"Portable ADB ready: {result['status']['version']}")
    return result


@app.get("/api/settings")
async def api_settings() -> dict[str, str]:
    return load_settings()


@app.post("/api/settings")
async def api_save_settings(payload: SettingsRequest) -> dict[str, Any]:
    save_settings({"adb_path": payload.adb_path.strip()})
    adb = await asyncio.to_thread(adb_status)
    await BUS.publish({"type": "adb_status", "status": adb})
    return {"ok": True, "settings": load_settings(), "adb": adb}


@app.get("/api/devices")
async def api_devices() -> dict[str, Any]:
    return await asyncio.to_thread(list_devices)


@app.get("/api/device/binary")
async def api_device_binary(serial: str) -> dict[str, Any]:
    serial = serial.strip()
    if not serial:
        raise HTTPException(status_code=400, detail="serial is required")
    try:
        return await asyncio.to_thread(device_binary_status, serial, True)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/device/provision")
async def api_device_provision(payload: ProvisionRequest | None = None) -> dict[str, Any]:
    payload = payload or ProvisionRequest()
    requested: list[str] = []
    if payload.serial:
        requested.append(payload.serial.strip())
    requested.extend(serial.strip() for serial in payload.serials)
    requested = list(dict.fromkeys(serial for serial in requested if serial))

    devices_payload = await asyncio.to_thread(list_devices)
    available = {device["serial"]: device for device in devices_payload["devices"] if device["state"] == "device"}
    if not requested:
        requested = list(available)
    if not requested:
        raise HTTPException(status_code=400, detail=devices_payload.get("error") or "No authorized Android devices found")

    results: list[dict[str, Any]] = []
    for serial in requested:
        if serial not in available:
            results.append({"serial": serial, "ok": False, "error": "Device is not connected/authorized"})
            continue
        try:
            status = await asyncio.to_thread(provision_device, serial, payload.force)
            status["model"] = available[serial]["model"]
            status["ok"] = True
            results.append(status)
        except Exception as exc:
            logger.exception("Provisioning failed for %s", serial)
            results.append({"serial": serial, "model": available[serial]["model"], "ok": False, "error": str(exc)})

    return {"ok": all(item.get("ok") for item in results), "results": results}


@app.get("/api/servers")
async def api_servers(serial: str) -> dict[str, Any]:
    serial = serial.strip()
    if not serial:
        raise HTTPException(status_code=400, detail="serial is required")
    try:
        return await asyncio.to_thread(fetch_nearby_servers, serial)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.get("/api/network-context")
async def api_network_context(serial: str) -> dict[str, Any]:
    serial = serial.strip()
    if not serial:
        raise HTTPException(status_code=400, detail="serial is required")
    try:
        return await asyncio.to_thread(capture_network_context, serial)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/batch/start")
async def api_batch_start(payload: BatchRequest) -> dict[str, Any]:
    async with START_LOCK:
        if STATE.running:
            raise HTTPException(status_code=409, detail="A batch is already running")
        config = payload.model_dump()
        try:
            models = await _preflight(config)
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        STATE.reset(config, models)
        await BUS.publish({"type": "batch", "batch": STATE.snapshot()})
        await app_log(
            f"Batch {STATE.batch_id} started · {len(config['serials'])} device(s) · "
            f"{'continuous' if not config['runs'] else str(config['runs']) + ' run(s)'} · "
            f"delay {config['delay_seconds']}s"
        )
        STATE.task = asyncio.create_task(_run_batch(config, models, STATE.batch_id or ""))
        return {"ok": True, "batch_id": STATE.batch_id, "batch": STATE.snapshot()}


@app.post("/api/batch/stop")
async def api_batch_stop() -> dict[str, Any]:
    if not STATE.running:
        return {"ok": True, "running": False, "message": "No batch is running"}
    STATE.stopping = True
    STATE.last_message = "Stopping batch"
    if STATE.stop_event:
        STATE.stop_event.set()
    serials = list(STATE.devices)
    for serial in serials:
        await asyncio.to_thread(pkill_speedtest, serial)
    for process in list(ACTIVE_PROCS.values()):
        if process.returncode is None:
            try:
                process.kill()
            except ProcessLookupError:
                pass
    await BUS.publish({"type": "batch", "batch": STATE.snapshot()})
    await app_log("Stop requested; killed phone speedtest processes", "warning")
    return {"ok": True, "running": True, "stopping": True}


@app.get("/api/results")
async def api_results(limit: int = 200, batch_id: str | None = None) -> dict[str, Any]:
    limit = max(1, min(int(limit), 1000))
    rows = await asyncio.to_thread(get_runs, limit, batch_id)
    return {
        "runs": rows,
        "stats": compute_stats(rows),
        "total": await asyncio.to_thread(count_runs),
    }


@app.delete("/api/results")
async def api_clear_results() -> dict[str, Any]:
    if STATE.running:
        raise HTTPException(status_code=409, detail="Stop the running batch before clearing results")
    deleted = await asyncio.to_thread(delete_runs)
    await BUS.publish({"type": "results_cleared", "deleted": deleted})
    await app_log(f"Cleared {deleted} saved run(s)", "warning")
    return {"ok": True, "deleted": deleted}


def _export_rows() -> list[dict[str, Any]]:
    return list(reversed(get_runs(limit=None)))


@app.get("/api/export/csv")
async def api_export_csv() -> Response:
    rows = await asyncio.to_thread(_export_rows)
    buffer = io.StringIO(newline="")
    writer = csv.DictWriter(buffer, fieldnames=PUBLIC_COLUMNS, extrasaction="ignore")
    writer.writeheader()
    writer.writerows(rows)
    filename = f"ookla-results-{datetime.now().strftime('%Y%m%d-%H%M%S')}.csv"
    return Response(
        buffer.getvalue(),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@app.get("/api/export/json")
async def api_export_json() -> Response:
    rows = await asyncio.to_thread(_export_rows)
    payload = {
        "app": APP_NAME,
        "version": APP_VERSION,
        "exported_at": utc_now(),
        "count": len(rows),
        "runs": rows,
    }
    filename = f"ookla-results-{datetime.now().strftime('%Y%m%d-%H%M%S')}.json"
    return Response(
        json.dumps(payload, indent=2, ensure_ascii=False),
        media_type="application/json; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


def _sse(event: dict[str, Any]) -> str:
    return f"data: {json.dumps(event, ensure_ascii=False, default=str)}\n\n"


@app.get("/api/events")
async def api_events(request: Request) -> StreamingResponse:
    async def stream():
        queue = await BUS.subscribe()
        try:
            adb = await asyncio.to_thread(adb_status)
            yield _sse(
                {
                    "type": "snapshot",
                    "adb": adb,
                    "batch": STATE.snapshot(),
                    "logs": list(LOG_BUFFER)[-60:],
                    "time": utc_now(),
                }
            )
            while True:
                if await request.is_disconnected():
                    break
                try:
                    event = await asyncio.wait_for(queue.get(), timeout=15)
                except asyncio.TimeoutError:
                    yield ": keep-alive\n\n"
                    continue
                yield _sse(event)
        except asyncio.CancelledError:
            pass
        finally:
            await BUS.unsubscribe(queue)

    return StreamingResponse(
        stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache, no-transform",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@app.get("/")
async def index() -> FileResponse:
    return FileResponse(STATIC_DIR / "index.html")


if STATIC_DIR.exists():
    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def main() -> None:
    global BIND_HOST, BIND_PORT
    parser = argparse.ArgumentParser(description=APP_NAME)
    parser.add_argument("--host", default="127.0.0.1", help="Bind address (default: 127.0.0.1)")
    parser.add_argument("--port", type=int, default=8080, help="Port (default: 8080)")
    parser.add_argument("--open", action="store_true", help="Open the dashboard in a browser")
    args = parser.parse_args()
    BIND_HOST = args.host
    BIND_PORT = args.port
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass
    if args.open:
        threading.Timer(1.2, lambda: webbrowser.open(f"http://localhost:{args.port}")).start()
    uvicorn.run(app, host=args.host, port=args.port)


if __name__ == "__main__":
    main()
