#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""agent-migrate · 迁移包安全处理

迁移包是“另一个运行时导出的 zip”，里面既有正常文件，也可能有：
  · 重名条目（真实 WorkBuddy 工作区包里有 14949 个重名）
  · Windows 反斜杠 / 盘符路径
  · 指向目标之外的 ../ 或绝对路径
  · symlink 条目
  · 声明了 sha256 的 manifest 清单

本模块只做三件事：**只读体检、组合校验、安全解压**。它不判断产品语义，
也不写任何运行时数据库；产品流程由 `lib/pkg_restore.py` 编排。
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import tempfile
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Iterable


class PackageError(RuntimeError):
    """包本身不安全或不可读。"""


def _norm_member(name: str) -> str | None:
    """把 zip 条目名归一化为 POSIX 相对路径；空目录返回 None。

    🔴 不能只看 `PurePosixPath.is_absolute()`：Linux 上 `C:/x` 不是绝对路径。
       必须显式拒绝盘符、UNC、`..` 和 NUL。
    """
    if "\x00" in name:
        raise PackageError("包内条目名包含 NUL 字节")
    s = str(name).replace("\\", "/")
    while s.startswith("./"):
        s = s[2:]
    if s in ("", "."):
        return None
    if s.startswith("/") or s.startswith("//") or re.match(r"^[A-Za-z]:", s):
        raise PackageError(f"包内条目是绝对路径/盘符路径：{name!r}")
    parts = s.split("/")
    if any(p in ("", ".", "..") for p in parts):
        raise PackageError(f"包内条目路径非法：{name!r}")
    return "/".join(parts)


def _mode(info: zipfile.ZipInfo) -> int:
    return (info.external_attr >> 16) & 0o7777


def _is_symlink(info: zipfile.ZipInfo) -> bool:
    return ((info.external_attr >> 16) & 0o170000) == 0o120000


@dataclass
class PackageInspect:
    path: str
    kind: str
    archive_bytes: int
    mtime_ns: int
    files: int = 0
    dirs: int = 0
    unique_files: int = 0
    duplicate_files: int = 0
    conflicting_duplicates: int = 0
    uncompressed: int = 0
    symlinks: int = 0
    manifest: dict | None = None
    manifest_error: str | None = None
    checksums: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        return {
            "path": self.path, "kind": self.kind,
            "archive_bytes": self.archive_bytes, "mtime_ns": self.mtime_ns,
            "files": self.files, "dirs": self.dirs,
            "unique_files": self.unique_files,
            "duplicate_files": self.duplicate_files,
            "conflicting_duplicates": self.conflicting_duplicates,
            "uncompressed": self.uncompressed, "symlinks": self.symlinks,
            "manifest": self.manifest, "manifest_error": self.manifest_error,
            "checksums": self.checksums,
        }


def _manifest_from_dir(root: Path) -> tuple[dict | None, str | None]:
    p = root / "manifest.json"
    if not p.is_file():
        return None, None
    try:
        obj = json.loads(p.read_text(encoding="utf-8"))
        return (obj, None) if isinstance(obj, dict) else (None, "manifest.json 顶层不是对象")
    except Exception as e:
        return None, f"{e}"


def inspect_package(package: str | Path) -> PackageInspect:
    """只读体检；不创建文件。"""
    p = Path(package).expanduser()
    if not p.exists():
        raise PackageError(f"包不存在：{p}")
    st = p.stat()
    out = PackageInspect(path=str(p.resolve()), kind="zip" if p.is_file() else "dir",
                         archive_bytes=st.st_size, mtime_ns=st.st_mtime_ns)
    if p.is_dir():
        out.files = 0
        out.uncompressed = 0
        for root, dirs, files in os.walk(p):
            dirs[:] = [d for d in dirs if not (Path(root) / d).is_symlink()]
            out.dirs += len(dirs)
            for name in files:
                q = Path(root) / name
                if q.is_symlink():
                    out.symlinks += 1
                    continue
                try:
                    out.files += 1
                    out.uncompressed += q.stat().st_size
                except OSError:
                    continue
        out.unique_files = out.files
        out.manifest, out.manifest_error = _manifest_from_dir(p)
        if isinstance(out.manifest, dict) and isinstance(out.manifest.get("checksums"), dict):
            out.checksums = dict(out.manifest["checksums"])
        return out
    if not zipfile.is_zipfile(p):
        raise PackageError(f"不是合法 zip：{p}")
    try:
        with zipfile.ZipFile(p) as zf:
            seen: dict[str, int] = {}
            for info in zf.infolist():
                name = _norm_member(info.filename)
                if name is None:
                    continue
                if info.is_dir():
                    out.dirs += 1
                    continue
                if _is_symlink(info):
                    out.symlinks += 1
                out.files += 1
                if name in seen:
                    out.duplicate_files += 1
                    if seen[name] != info.CRC:
                        out.conflicting_duplicates += 1
                else:
                    seen[name] = info.CRC
                    out.unique_files += 1
                    out.uncompressed += info.file_size
            for mname in ("manifest.json",):
                info = next((i for i in zf.infolist()
                             if not i.is_dir() and _norm_member(i.filename) == mname), None)
                if info is not None:
                    try:
                        raw = zf.read(info)
                        obj = json.loads(raw.decode("utf-8"))
                        if isinstance(obj, dict):
                            out.manifest = obj
                            if isinstance(obj.get("checksums"), dict):
                                out.checksums = dict(obj["checksums"])
                        else:
                            out.manifest_error = "manifest.json 顶层不是对象"
                    except Exception as e:
                        out.manifest_error = f"{type(e).__name__}: {e}"
                    break
    except (zipfile.BadZipFile, OSError) as e:
        raise PackageError(f"zip 读取失败：{e}") from e
    return out


def _sha256_member(zf: zipfile.ZipFile, name: str) -> str | None:
    want = _norm_member(name)
    for info in zf.infolist():
        if info.is_dir():
            continue
        if _norm_member(info.filename) != want:
            continue
        h = hashlib.sha256()
        with zf.open(info) as fh:
            for chunk in iter(lambda: fh.read(1024 * 1024), b""):
                h.update(chunk)
        return h.hexdigest()
    return None


def verify_checksums(insp: PackageInspect) -> dict:
    """校验 manifest.checksums。返回 {checked, mismatches, missing}。"""
    checked = 0
    mismatches: list[dict] = []
    missing: list[str] = []
    if not insp.checksums:
        return {"checked": 0, "mismatches": [], "missing": []}
    p = Path(insp.path)
    if insp.kind == "zip":
        with zipfile.ZipFile(p) as zf:
            for rel, spec in sorted(insp.checksums.items()):
                want = str(spec)
                if want.startswith("sha256:"):
                    want = want[len("sha256:"):]
                got = _sha256_member(zf, rel)
                if got is None:
                    missing.append(rel)
                else:
                    checked += 1
                    if got.lower() != want.lower():
                        mismatches.append({"path": rel, "expected": want, "actual": got})
    else:
        for rel, spec in sorted(insp.checksums.items()):
            want = str(spec)
            if want.startswith("sha256:"):
                want = want[len("sha256:"):]
            q = p.joinpath(*_norm_member(rel).split("/")) if _norm_member(rel) else p
            if not q.is_file():
                missing.append(rel)
                continue
            h = hashlib.sha256()
            with q.open("rb") as fh:
                for chunk in iter(lambda: fh.read(1024 * 1024), b""):
                    h.update(chunk)
            checked += 1
            if h.hexdigest().lower() != want.lower():
                mismatches.append({"path": rel, "expected": want, "actual": h.hexdigest()})
    return {"checked": checked, "mismatches": mismatches, "missing": missing}


def package_identity(package: str | Path) -> dict:
    """便宜的“包仍是同一个文件”凭据；真正内容由 manifest.checksums 兜底。"""
    p = Path(package).expanduser().resolve()
    st = p.stat()
    return {"path": str(p), "size": st.st_size, "mtime_ns": st.st_mtime_ns}


def _selected(info: zipfile.ZipInfo, name: str, prefixes: Iterable[str] | None) -> bool:
    if prefixes is None:
        return True
    for pref in prefixes:
        p = pref.replace("\\", "/").strip("/")
        if p and (name == p or name.startswith(p + "/")):
            return True
    return False


def _write_atomic_member(zf: zipfile.ZipFile, info: zipfile.ZipInfo,
                         target: Path, mode: int) -> int:
    stat_mode = 0o755 if (mode & 0o111) else 0o644
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = tempfile.NamedTemporaryFile(
        prefix=".pkgtmp-", dir=str(target.parent), delete=False
    )
    tmp_path = Path(tmp.name)
    written = 0
    try:
        with zf.open(info) as src, tmp:
            for chunk in iter(lambda: src.read(1024 * 1024), b""):
                tmp.write(chunk)
                written += len(chunk)
        os.chmod(tmp_path, stat_mode)
        os.replace(tmp_path, target)
    except Exception:
        try:
            tmp.close()
        except Exception:
            pass
        try:
            tmp_path.unlink()
        except OSError:
            pass
        raise
    return written


def extract_package(package: str | Path, dest: str | Path, *,
                    prefixes: Iterable[str] | None = None,
                    resume: bool = False,
                    allow_conflicting_duplicates: bool = False,
                    progress: Callable[[int, int, str], None] | None = None) -> dict:
    """安全解压 zip 到 dest。

    - 空 dest 或不存在时创建；非空必须 resume=True。
    - 重名条目默认“首写 wins”；CRC 冲突默认拒绝（除非显式允许）。
    - 绝不跟随 symlink；不保留 setuid。
    - 每个文件先写同目录临时文件再 os.replace；中断不会留下半截正式文件。
    """
    p = Path(package).expanduser()
    d = Path(dest).expanduser()
    if not p.is_file() or not zipfile.is_zipfile(p):
        raise PackageError(f"不是可解压的 zip：{p}")
    if d.exists() and not d.is_dir():
        raise PackageError(f"解压目标不是目录：{d}")
    nonempty = d.is_dir() and any(d.iterdir())
    if nonempty and not resume:
        raise PackageError(f"解压目标非空：{d}（如确认续解，传 resume=True）")
    d.mkdir(parents=True, exist_ok=True)
    dest_root = d.resolve()
    selected_unique = 0
    seen_crc: dict[str, int] = {}
    with zipfile.ZipFile(p) as zf:
        infos = zf.infolist()
        for info in infos:
            name = _norm_member(info.filename)
            if name is None or info.is_dir():
                continue
            if not _selected(info, name, prefixes):
                continue
            if name in seen_crc:
                if seen_crc[name] != info.CRC and not allow_conflicting_duplicates:
                    raise PackageError(f"重名条目内容冲突：{name}")
                continue
            seen_crc[name] = info.CRC
            selected_unique += info.file_size
        free = shutil.disk_usage(str(dest_root)).free
        if selected_unique and free < selected_unique + 64 * 1024 * 1024:
            raise PackageError(
                f"空间不足：需要约 {selected_unique / 1024**3:.2f} GB，"
                f"剩余 {free / 1024**3:.2f} GB"
            )
        counts = {"files": 0, "duplicates": 0, "dirs": 0, "bytes": 0, "skipped": 0}
        for idx, info in enumerate(infos, 1):
            name = _norm_member(info.filename)
            if name is None:
                continue
            if info.is_dir():
                if prefixes is None or _selected(info, name, prefixes):
                    d.joinpath(*name.split("/")).mkdir(parents=True, exist_ok=True)
                    counts["dirs"] += 1
                continue
            if not _selected(info, name, prefixes):
                continue
            if _is_symlink(info):
                raise PackageError(f"包内包含 symlink：{name}")
            if name in [k for k in ()]:  # pragma: no cover - keep structure clear
                pass
            target = d.joinpath(*name.split("/"))
            target_parent = target.parent.resolve()
            try:
                target_parent.relative_to(dest_root)
            except ValueError as e:
                raise PackageError(f"条目越界：{name}") from e
            if name in counts.get("_seen", set()):
                counts["duplicates"] += 1
                continue
            counts.setdefault("_seen", set()).add(name)
            if resume and target.exists():
                counts["skipped"] += 1
                continue
            try:
                n = _write_atomic_member(zf, info, target, _mode(info))
            except OSError as e:
                raise PackageError(f"写文件失败 {target}: {e}") from e
            counts["files"] += 1
            counts["bytes"] += n
            if progress and (idx % 5000 == 0):
                progress(idx, len(infos), name)
    counts.pop("_seen", None)
    return counts
