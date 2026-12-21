#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""agent-migrate · 迁移包恢复编排

现有 `stages/20_plan.py`→`50_dsh.py` 面向的是**两个正在运行的运行时之间**的
迁移。本模块补的是另一条入口：**把一个 WorkBuddy 迁移包 zip（+ 工作区包）
恢复到本机 DSH 或本机 WorkBuddy**。

设计原则沿用 `lib/confirm.py` 与 `lib/pkg.py`：
  · 计划阶段只读；不写目标、不创建工作区；
  · 确认闸绑定计划指纹与目标根目录；
  · WorkBuddy 侧复用官方迁移助手（外部可选组件）做导入，不 vendor；
  · DSH 侧复用 `lib/wb2dsh.py` 做会话转换；
  · 工作区/Claw 大包由本模块安全解压（重名首写 wins、越界拒绝）；
  · 默认不覆盖已有数据，默认不迁移凭据。
"""
from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
import zipfile
from datetime import datetime, timezone
from pathlib import Path

from . import collide, confirm, paths, pkg, sessionlog, ui


PKG_PLAN = "package_plan.json"
PKG_CONFIRM = "package_confirm.json"
PKG_APPLY = "package_apply.json"
CONVERTER = Path(__file__).resolve().parent / "wb2dsh.py"
IMPORTER_REL = Path("skills") / "workbuddy-migration-assistant" / "scripts" / "import.py"


class RestoreError(RuntimeError):
    pass


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _abs(p: str | Path) -> str:
    return str(Path(p).expanduser().resolve())


def _state_path(name: str) -> Path:
    return ui.STATE / name


def find_importer(explicit: str | None = None) -> Path | None:
    """找官方迁移助手的 scripts/import.py。

    它不是本仓库的代码（没有 LICENSE），这里只做“可发现的依赖”，不复制。
    """
    if explicit:
        p = Path(explicit).expanduser()
        return p if p.is_file() else None
    env = os.environ.get("WORKBUDDY_IMPORTER")
    if env:
        p = Path(env).expanduser()
        if p.is_file():
            return p
    home = Path.home()
    for base in (home, home / "agent-assets"):
        p = base / IMPORTER_REL
        if p.is_file():
            return p
    return None


def workbuddy_running() -> str | None:
    """判断 WorkBuddy 主进程是否在运行（宁误报，不放过）。"""
    try:
        r = subprocess.run(["pgrep", "-af", "workbuddy"], capture_output=True,
                           text=True, errors="replace", timeout=5)
    except Exception:
        return None
    if r.returncode != 0:
        return None
    for line in r.stdout.splitlines():
        low = line.lower()
        if "workbuddy --no-sandbox" in low or "/opt/workbuddy/workbuddy" in low \
                or "daemon-app-server-entry" in low:
            return line.strip()
    return None


def _wb_db_counts(root: Path) -> dict:
    """只读 WorkBuddy 库的三张主表；找不到库返回 exists=False。"""
    db = root / "workbuddy.db"
    if not db.is_file():
        return {"exists": False}
    import sqlite3
    try:
        con = sqlite3.connect(db.absolute().as_uri() + "?mode=ro", uri=True)
        try:
            out = {"exists": True, "path": str(db)}
            for t in ("sessions", "automations", "workspaces", "automation_runs"):
                try:
                    out[t] = con.execute(f'SELECT count(*) FROM "{t}"').fetchone()[0]
                except Exception:
                    out[t] = None
            out["integrity"] = (con.execute("PRAGMA integrity_check").fetchone() or [""])[0]
            return out
        finally:
            con.close()
    except Exception as e:
        return {"exists": True, "path": str(db), "error": str(e)}


def _dsh_session_count(root: Path) -> int:
    try:
        return len(sessionlog.scan_sessions(root / "sessions"))
    except Exception as e:
        raise RestoreError(f"读取 DSH 目标会话失败：{e}") from e


def _skill_names_in_package(package: Path) -> list[str]:
    if package.is_dir():
        root = package / "skills"
        if not root.is_dir():
            return []
        return sorted(p.name for p in root.iterdir()
                      if p.is_dir() and not p.is_symlink())
    names: set[str] = set()
    with zipfile.ZipFile(package) as zf:
        for info in zf.infolist():
            n = pkg._norm_member(info.filename)
            if not n or not n.startswith("skills/"):
                continue
            parts = n.split("/")
            if len(parts) >= 2 and parts[1]:
                names.add(parts[1])
    return sorted(names)


def _target_skill_names(root: Path) -> set[str]:
    p = root / "skills"
    if not p.is_dir():
        return set()
    return {x.name for x in p.iterdir() if x.is_dir() and not x.is_symlink()}


def _dir_nonempty(p: Path) -> bool:
    try:
        return p.is_dir() and any(p.iterdir())
    except OSError:
        return True


def _dest_info(p: str | Path | None) -> dict | None:
    if not p:
        return None
    q = Path(p).expanduser()
    return {"path": _abs(q), "exists": q.exists(),
            "is_dir": q.is_dir(), "nonempty": _dir_nonempty(q),
            "mountpoint": paths.is_mountpoint(q)}


def _session_id_record(name: str, raw: bytes) -> tuple[str | None, bool]:
    try:
        obj = json.loads(raw.decode("utf-8", errors="replace").splitlines()[0])
        sid = obj.get("sessionId") if isinstance(obj, dict) else None
        if not sid:
            return None, False
        s = str(sid)
        return (s if s.startswith("session-") else f"session-{s}"), True
    except Exception:
        return None, False


def _scan_package_sessions(package: Path) -> dict:
    """从主包 projects/*/*.jsonl 的首行读出 sessionId（不落盘）。"""
    ids: set[str] = set()
    files = 0
    invalid = 0
    seen: set[str] = set()
    if package.is_dir():
        for f in sorted((package / "projects").glob("*/*.jsonl")):
            files += 1
            try:
                raw = f.read_bytes()
            except Exception:
                invalid += 1
                continue
            sid, ok = _session_id_record(f.name, raw)
            if ok and sid:
                ids.add(sid)
            else:
                invalid += 1
        return {"files": files, "ids": sorted(ids), "invalid": invalid}
    with zipfile.ZipFile(package) as zf:
        for info in zf.infolist():
            if info.is_dir():
                continue
            n = pkg._norm_member(info.filename)
            if not n or not re.match(r"^projects/[^/]+/[^/]+\.jsonl$", n):
                continue
            if n in seen:
                continue
            seen.add(n)
            files += 1
            try:
                with zf.open(info) as fh:
                    raw = fh.readline()
                sid, ok = _session_id_record(n, raw)
                if ok and sid:
                    ids.add(sid)
                else:
                    invalid += 1
            except Exception:
                invalid += 1
    return {"files": files, "ids": sorted(ids), "invalid": invalid}


def _workspaces_from_manifest(wsp: pkg.PackageInspect, ws_dest: Path) -> list[dict]:
    m = wsp.manifest or {}
    wss = m.get("workspaces")
    if not isinstance(wss, list):
        raise RestoreError("workspace 包 manifest.json 缺少 workspaces 数组")
    out: list[dict] = []
    seen_pid: set[str] = set()
    for w in wss:
        if not isinstance(w, dict):
            raise RestoreError("workspace manifest 条目不是对象")
        sp = w.get("source_path")
        pid = w.get("project_id")
        if not isinstance(sp, str) or not sp.strip():
            raise RestoreError("workspace manifest 条目缺少 source_path")
        if not isinstance(pid, str) or not pid or pid in (".", "..") \
                or any(c in pid for c in ("/", "\\")):
            raise RestoreError(f"workspace project_id 非法：{pid!r}")
        if pid in seen_pid:
            raise RestoreError(f"workspace project_id 重复：{pid}")
        seen_pid.add(pid)
        dest = ws_dest / "workspaces" / pid
        out.append({
            "source_path": sp,
            "project_id": pid,
            "destination": _abs(dest),
            "path_map": f"{sp}={_abs(dest)}",
            "files_kept": w.get("files_kept"),
            "bytes_uncompressed": w.get("bytes_uncompressed"),
        })
    return out


def _inspect_record(package: Path) -> dict:
    try:
        insp = pkg.inspect_package(package)
    except pkg.PackageError as e:
        raise RestoreError(f"迁移包体检失败：{package}：{e}") from e
    rec = insp.to_dict()
    rec["identity"] = pkg.package_identity(package)
    return rec, insp


def _package_checksum_info(insp: pkg.PackageInspect) -> dict:
    try:
        r = pkg.verify_checksums(insp)
    except pkg.PackageError as e:
        raise RestoreError(f"checksums/manifest 校验失败：{e}") from e
    return {"checked": r["checked"], "mismatches": r["mismatches"],
            "missing": r["missing"]}


def _import_cmd(importer: Path, package: Path, target: Path, *,
                dry_run: bool, auto_map: bool, include_credentials: bool,
                path_maps: list[str]) -> list[str]:
    cmd = [sys.executable, str(importer), "--package", str(package),
           "--target", str(target)]
    if dry_run:
        cmd.append("--dry-run")
    if auto_map:
        cmd.append("--auto-map")
    if not include_credentials:
        cmd.append("--no-credentials")
    for pm in path_maps:
        cmd.extend(["--path-map", pm])
    return cmd


def _run_logged(cmd: list[str], log_path: Path, *, max_echo: int = 80) -> tuple[int, list[str]]:
    """运行外部工具，完整输出落盘，屏幕只回显前 max_echo 行 + 末尾摘要。"""
    log_path = Path(log_path)
    log_path.parent.mkdir(parents=True, exist_ok=True)
    tail: list[str] = []
    echo = 0
    ui.log("  $ " + shlex.join(cmd))
    try:
        with log_path.open("w", encoding="utf-8") as fh:
            proc = subprocess.Popen(cmd, stdout=subprocess.PIPE,
                                    stderr=subprocess.STDOUT, text=True,
                                    errors="replace")
            assert proc.stdout is not None
            for line in proc.stdout:
                fh.write(line)
                fh.flush()
                tail.append(line.rstrip("\n"))
                if len(tail) > 80:
                    tail = tail[-80:]
                if echo < max_echo:
                    ui.log("    " + line.rstrip("\n"))
                    echo += 1
            rc = proc.wait()
    except OSError as e:
        raise RestoreError(f"无法执行 {cmd[0]}: {e}") from e
    if echo >= max_echo:
        ui.log(f"    … 输出较长，完整日志：{log_path}")
    return rc, tail


def build_plan(product: str, package: str, target: str, *,
               workspace_package: str | None = None,
               workspace_destination: str | None = None,
               claw_package: str | None = None,
               claw_destination: str | None = None,
               workspace_path: str | None = None,
               importer: str | None = None,
               with_skills: bool = False,
               include_credentials: bool = False,
               auto_map: bool = True,
               path_maps: list[str] | None = None,
               allow_skipped: bool = False) -> dict:
    """只读体检并生成计划（不写目标、不创建工作区）。"""
    if product not in ("dsh", "workbuddy"):
        raise RestoreError(f"未知 product：{product}")
    main_p = Path(package).expanduser()
    target_p = Path(target).expanduser()
    blockers: list[str] = []
    warnings: list[str] = []
    user_maps = list(path_maps or [])
    for pm in user_maps:
        if "=" not in pm or not pm.split("=", 1)[0].strip():
            blockers.append(f"--path-map 格式应为 SRC=DST：{pm!r}")

    if not target_p.is_dir():
        blockers.append(f"目标根目录不存在或不是目录：{target_p}")

    main, main_insp = _inspect_record(main_p)
    main_cs = _package_checksum_info(main_insp)
    if main_insp.manifest is None:
        blockers.append("主包缺少 manifest.json（不是 WorkBuddy 迁移包）")
    elif main_insp.manifest_error:
        blockers.append(f"主包 manifest.json 不可读：{main_insp.manifest_error}")
    if main_insp.conflicting_duplicates:
        blockers.append(f"主包存在 CRC 冲突的重名条目：{main_insp.conflicting_duplicates}")
    if main_insp.symlinks:
        blockers.append(f"主包包含 symlink 条目：{main_insp.symlinks}")
    if main_insp.duplicate_files:
        warnings.append(f"主包含 {main_insp.duplicate_files} 个重名文件条目（按首次出现内容解压）")
    if main_cs["mismatches"] or main_cs["missing"]:
        blockers.append(f"主包 checksums 校验失败：mismatch={len(main_cs['mismatches'])}, missing={len(main_cs['missing'])}")

    plan: dict = {
        "kind": "package-restore",
        "version": 1,
        "created_at": _now(),
        "product": product,
        "target": {"root": _abs(target_p),
                   "exists": target_p.is_dir(),
                   "nonempty": _dir_nonempty(target_p)},
        "packages": {"main": main},
        "checksums": {"main": main_cs},
        "workspace_maps": [],
        "warnings": warnings,
        "blockers": blockers,
        "options": {
            "package": _abs(main_p),
            "workspace_package": _abs(workspace_package) if workspace_package else None,
            "workspace_destination": _abs(workspace_destination) if workspace_destination else None,
            "claw_package": _abs(claw_package) if claw_package else None,
            "claw_destination": _abs(claw_destination) if claw_destination else None,
            "workspace_path": _abs(workspace_path) if workspace_path else None,
            "importer": _abs(importer) if importer else None,
            "with_skills": bool(with_skills),
            "include_credentials": bool(include_credentials),
            "auto_map": bool(auto_map),
            "user_path_maps": user_maps,
            "allow_skipped": bool(allow_skipped),
        },
    }

    wsp = None
    if workspace_package:
        wpath = Path(workspace_package).expanduser()
        if not workspace_destination:
            blockers.append("指定 --workspace-package 时必须同时给 --workspace-destination")
        wsp, wsp_insp = _inspect_record(wpath)
        plan["packages"]["workspaces"] = wsp
        plan["checksums"]["workspaces"] = _package_checksum_info(wsp_insp)
        if wsp_insp.conflicting_duplicates:
            blockers.append(f"workspace 包存在 CRC 冲突的重名条目：{wsp_insp.conflicting_duplicates}")
        if wsp_insp.symlinks:
            blockers.append(f"workspace 包包含 symlink：{wsp_insp.symlinks}")
        if wsp_insp.duplicate_files:
            warnings.append(
                f"workspace 包含 {wsp_insp.duplicate_files} 个重名文件条目；"
                "按首次出现内容解压（需确认冲突为 0）"
            )
        if wsp_insp.manifest is None:
            blockers.append("workspace 包缺少 manifest.json（无法建立 source_path 映射）")
        elif wsp_insp.manifest_error:
            blockers.append(f"workspace manifest 不可读：{wsp_insp.manifest_error}")
        elif workspace_destination:
            try:
                plan["workspace_maps"] = _workspaces_from_manifest(
                    wsp_insp, Path(workspace_destination).expanduser())
            except RestoreError as e:
                blockers.append(str(e))
        plan["workspace_destination"] = _dest_info(workspace_destination)
        if workspace_destination:
            d = Path(workspace_destination).expanduser()
            if d.exists() and (not d.is_dir() or _dir_nonempty(d)):
                blockers.append(f"workspace 目标非空或不是目录：{d}")
            if paths.is_mountpoint(d):
                warnings.append(f"workspace 目标在挂载点上（可能很慢/断连）：{d}")

    clawp = None
    if claw_package:
        cpath = Path(claw_package).expanduser()
        if not claw_destination:
            blockers.append("指定 --claw-package 时必须同时给 --claw-destination")
        clawp, claw_insp = _inspect_record(cpath)
        plan["packages"]["claw"] = clawp
        plan["checksums"]["claw"] = _package_checksum_info(claw_insp)
        if claw_insp.conflicting_duplicates:
            blockers.append(f"claw 包存在 CRC 冲突的重名条目：{claw_insp.conflicting_duplicates}")
        if claw_insp.symlinks:
            blockers.append(f"claw 包包含 symlink：{claw_insp.symlinks}")
        if claw_insp.duplicate_files:
            warnings.append(f"claw 包含 {claw_insp.duplicate_files} 个重名文件条目（按首次出现内容解压）")
        if claw_destination:
            d = Path(claw_destination).expanduser()
            if d.exists() and (not d.is_dir() or _dir_nonempty(d)):
                blockers.append(f"claw 目标非空或不是目录：{d}")
            if paths.is_mountpoint(d):
                warnings.append(f"claw 目标在挂载点上（可能很慢/断连）：{d}")
        plan["claw_destination"] = _dest_info(claw_destination)

    if product == "dsh":
        if not workspace_path:
            blockers.append("DSH 恢复必须指定 --workspace-path（目标工作区目录）")
        else:
            wp = Path(workspace_path).expanduser()
            if not wp.is_dir():
                blockers.append(f"--workspace-path 不存在或不是目录：{wp}")
        scans = _scan_package_sessions(main_p)
        plan["dsh"] = {
            "source_session_files": scans["files"],
            "source_session_ids": len(scans["ids"]),
            "invalid_session_headers": scans["invalid"],
            "target_sessions_before": None,
            "collisions": 0,
            "collision_sample": [],
            "skills_in_package": _skill_names_in_package(main_p),
            "with_skills": bool(with_skills),
            "converter": str(CONVERTER),
            "allow_skipped": bool(allow_skipped),
        }
        if not CONVERTER.is_file():
            blockers.append(f"缺少 DSH 转换器：{CONVERTER}")
        if scans["invalid"]:
            warnings.append(f"主包里有 {scans['invalid']} 个会话文件首行无法解析")
        try:
            coll = collide.check(source_ids=set(scans["ids"]), target_root=target_p / "sessions")
            plan["dsh"]["target_sessions_before"] = coll["target_total"]
            plan["dsh"]["collisions"] = len(coll["collisions"])
            plan["dsh"]["collision_sample"] = coll["collisions"][:20]
            if coll["collisions"]:
                blockers.append(
                    f"目标 DSH 已有 {len(coll['collisions'])} 个同 id 会话；本阶段不做覆盖"
                )
        except Exception as e:
            blockers.append(f"目标 DSH 会话扫描失败：{e}")
        if with_skills:
            have = _target_skill_names(target_p)
            new = [s for s in plan["dsh"]["skills_in_package"] if s not in have]
            skipped = sorted(set(plan["dsh"]["skills_in_package"]) & have)
            plan["dsh"]["skills_to_add"] = new
            plan["dsh"]["skills_to_skip"] = skipped
            if skipped:
                warnings.append(f"有 {len(skipped)} 个同名 skill 已存在，将跳过不覆盖")
        else:
            plan["dsh"]["skills_to_add"] = []
            plan["dsh"]["skills_to_skip"] = []
            if plan["dsh"]["skills_in_package"]:
                warnings.append(
                    f"主包含 {len(plan['dsh']['skills_in_package'])} 个 skills；"
                    "本次未加 --with-skills，不会导入技能"
                )
    else:
        imp = find_importer(importer)
        maps = [m["path_map"] for m in plan["workspace_maps"]] + user_maps
        plan["workbuddy"] = {
            "importer": str(imp) if imp else None,
            "path_maps": maps,
            "dry_run": None,
            "target_before": _wb_db_counts(target_p),
            "target_skills_before": len(_target_skill_names(target_p)),
            "running": workbuddy_running(),
        }
        if imp is None:
            blockers.append(
                "找不到 WorkBuddy 迁移助手 scripts/import.py；"
                "请用 --importer 指定，或安装 workbuddy-migration-assistant"
            )
        if plan["workbuddy"]["running"]:
            warnings.append("WorkBuddy 正在运行；apply 前必须完全退出（计划阶段不写目标）")
        if imp is not None and not blockers:
            cmd = _import_cmd(imp, main_p, target_p, dry_run=True,
                              auto_map=auto_map,
                              include_credentials=include_credentials,
                              path_maps=maps)
            log = _state_path("package_plan_importer.log")
            try:
                rc, tail = _run_logged(cmd, log, max_echo=60)
                plan["workbuddy"]["dry_run"] = {
                    "rc": rc, "log": str(log), "tail": tail,
                    "cmd": shlex.join(cmd),
                }
                if rc != 0:
                    blockers.append(f"迁移助手计划(dry-run)失败，退出码 {rc}；见 {log}")
            except RestoreError as e:
                blockers.append(str(e))
    plan["blockers"] = blockers
    plan["warnings"] = warnings
    plan["_fingerprint"] = confirm.fingerprint(plan)
    return plan


def render_plan(plan: dict) -> list[str]:
    out: list[str] = []
    out.append(f"产品            {plan['product']}")
    out.append(f"目标根目录      {plan['target']['root']}")
    out.append(f"主包            {plan['packages']['main']['path']}")
    out.append(f"  files={plan['packages']['main']['files']:,}  "
               f"size={paths.human(plan['packages']['main']['archive_bytes'])}  "
               f"duplicates={plan['packages']['main']['duplicate_files']}")
    if plan.get("workspace_maps"):
        out.append(f"工作区映射      {len(plan['workspace_maps'])} 个（{plan['options']['workspace_destination']}）")
    if "dsh" in plan:
        d = plan["dsh"]
        out.append(f"源会话文件      {d['source_session_files']}（可读首行 {d['source_session_ids']}）")
        out.append(f"目标已有会话    {d['target_sessions_before']}")
        out.append(f"撞车            {d['collisions']}")
        if d["with_skills"]:
            out.append(f"技能新增/跳过   {len(d['skills_to_add'])} / {len(d['skills_to_skip'])}")
    if "workbuddy" in plan:
        w = plan["workbuddy"]
        out.append(f"迁移助手        {w['importer'] or '（未找到）'}")
        out.append(f"目标库(before)  {w['target_before']}")
        if w.get("dry_run"):
            out.append(f"dry-run         rc={w['dry_run']['rc']}  {w['dry_run']['log']}")
        if w.get("running"):
            out.append("WorkBuddy       运行中（apply 前需退出）")
    for w in plan.get("warnings", []):
        out.append("WARN  " + w)
    for b in plan.get("blockers", []):
        out.append("BLOCK " + b)
    out.append(f"fingerprint     {plan.get('_fingerprint')}")
    return out


def write_plan(plan: dict) -> None:
    ui.save_json(PKG_PLAN, plan)


def load_plan() -> dict:
    plan = ui.load_json(PKG_PLAN)
    if not isinstance(plan, dict) or plan.get("kind") != "package-restore":
        raise RestoreError("没有有效的 package_plan.json；请先运行 plan 子命令")
    return plan


def confirm_plan(plan: dict) -> None:
    if plan.get("blockers"):
        raise RestoreError("计划存在拦截项，不能确认")
    ui.hr("确认迁移包恢复")
    for line in render_plan(plan):
        ui.log(line)
    ui.log("")
    ans = ui.read_input(" 输入 YES（大写）确认：").strip()
    if ans != "YES":
        raise RestoreError("已取消，未写确认记录")
    confirm.write(Path(PKG_CONFIRM), payload=plan,
                  ws_root=plan["target"]["root"])
    ui.ok(f"已写入 {ui.STATE / PKG_CONFIRM}")


def _verify_identity(plan: dict) -> None:
    for key in ("main", "workspaces", "claw"):
        rec = plan.get("packages", {}).get(key)
        if not rec:
            continue
        p = Path(rec["path"])
        if not p.exists():
            raise RestoreError(f"包不存在：{p}")
        try:
            cur = pkg.package_identity(p)
        except OSError as e:
            raise RestoreError(f"无法读取包身份：{p}：{e}") from e
        if cur != rec.get("identity"):
            raise RestoreError(
                f"{key} 包在计划后发生变化：{p}；请重新规划与确认"
            )
    # 主包有 checksums 时再校验一次；对 1GB 包也只是一两个文件
    try:
        insp = pkg.inspect_package(Path(plan["packages"]["main"]["path"]))
        cs = pkg.verify_checksums(insp)
    except pkg.PackageError as e:
        raise RestoreError(f"计划后主包体检失败：{e}") from e
    if cs["mismatches"] or cs["missing"]:
        raise RestoreError("主包 checksums 校验失败")


def _check_destinations_empty(plan: dict) -> None:
    """计划后再次确认大包解压目标仍为空（防止 plan 之后被别的进程写入）。"""
    for key in ("workspace_destination", "claw_destination"):
        d = plan.get(key)
        if not d:
            continue
        p = Path(d["path"])
        if p.exists():
            if not p.is_dir():
                raise RestoreError(f"{key} 在计划后变成非目录：{p}")
            if any(p.iterdir()):
                raise RestoreError(f"{key} 在计划后变为非空：{p}")


def _check_workbuddy_apply_state(plan: dict) -> None:
    if workbuddy_running():
        raise RestoreError("WorkBuddy 仍在运行；请完全退出后再 apply")
    target = Path(plan["target"]["root"])
    if not target.is_dir():
        raise RestoreError(f"目标根目录不存在：{target}")
    imp = plan["workbuddy"].get("importer")
    if not imp or not Path(imp).is_file():
        raise RestoreError("WorkBuddy 迁移助手不存在；请重新 plan 或安装助手")
    _check_destinations_empty(plan)


def _verify_apply_plan(plan: dict) -> None:
    if plan.get("blockers"):
        raise RestoreError("计划存在拦截项，需重新 plan")
    _verify_identity(plan)
    confirm.require(Path(PKG_CONFIRM), payload=plan,
                    ws_root=plan["target"]["root"], label="迁移包写入")
    if plan["product"] == "workbuddy":
        _check_workbuddy_apply_state(plan)
    else:
        target = Path(plan["target"]["root"])
        wp = plan["options"].get("workspace_path")
        if not wp or not Path(wp).is_dir():
            raise RestoreError(f"--workspace-path 不存在：{wp}")
        _check_destinations_empty(plan)
        scans = _scan_package_sessions(Path(plan["packages"]["main"]["path"]))
        coll = collide.check(source_ids=set(scans["ids"]), target_root=target / "sessions")
        if coll["collisions"]:
            raise RestoreError(f"目标 DSH 出现同 id 会话撞车：{len(coll['collisions'])} 个")


def _extract_workspaces(plan: dict) -> dict | None:
    if not plan["options"].get("workspace_package"):
        return None
    wp = plan["packages"]["workspaces"]
    dest = Path(plan["options"]["workspace_destination"])
    return pkg.extract_package(wp["path"], dest, prefixes=["workspaces"],
                               progress=lambda i, n, name: ui.log(
                                   f"  workspace {i:,}/{n:,} {name[:100]}"))


def _extract_claw(plan: dict) -> dict | None:
    if not plan["options"].get("claw_package"):
        return None
    cp = plan["packages"]["claw"]
    dest = Path(plan["options"]["claw_destination"])
    return pkg.extract_package(cp["path"], dest,
                               progress=lambda i, n, name: ui.log(
                                   f"  claw {i:,}/{n:,} {name[:100]}"))


def _copy_skills(src_root: Path, target_root: Path) -> tuple[list[str], list[str]]:
    src = src_root / "skills"
    dst = target_root / "skills"
    added: list[str] = []
    skipped: list[str] = []
    if not src.is_dir():
        return added, skipped
    dst.mkdir(parents=True, exist_ok=True)
    import shutil
    for child in sorted(src.iterdir()):
        if not child.is_dir() or child.is_symlink():
            continue
        out = dst / child.name
        if out.exists():
            skipped.append(child.name)
            continue
        shutil.copytree(child, out, symlinks=False)
        added.append(child.name)
    return added, skipped


def apply_plan(plan: dict) -> dict:
    """按已确认计划执行写入；返回结果并落盘 package_apply.json。"""
    _verify_apply_plan(plan)
    target = Path(plan["target"]["root"])
    result: dict = {
        "kind": "package-restore-apply",
        "version": 1,
        "applied_at": _now(),
        "product": plan["product"],
        "target": str(target),
        "plan_fingerprint": plan.get("_fingerprint"),
        "steps": [],
    }
    if plan["product"] == "workbuddy":
        ws = _extract_workspaces(plan)
        if ws is not None:
            result["steps"].append({"step": "extract-workspaces", "result": ws})
            ui.ok(f"工作区解压完成：{ws['files']:,} 个文件")
        claw = _extract_claw(plan)
        if claw is not None:
            result["steps"].append({"step": "extract-claw", "result": claw})
            ui.ok(f"Claw 解压完成：{claw['files']:,} 个文件")
        imp = Path(plan["workbuddy"]["importer"])
        cmd = _import_cmd(imp, Path(plan["packages"]["main"]["path"]), target,
                          dry_run=False,
                          auto_map=plan["options"]["auto_map"],
                          include_credentials=plan["options"]["include_credentials"],
                          path_maps=plan["workbuddy"]["path_maps"])
        log = _state_path("package_apply_importer.log")
        rc, tail = _run_logged(cmd, log)
        result["steps"].append({"step": "import-workbuddy", "rc": rc,
                                "log": str(log), "tail": tail})
        if rc != 0:
            ui.save_json(PKG_APPLY, result)
            raise RestoreError(f"WorkBuddy 导入失败，退出码 {rc}；见 {log}")
        result["workbuddy_after"] = _wb_db_counts(target)
        result["workbuddy_skills_after"] = len(_target_skill_names(target))
        result["workspace_maps"] = plan.get("workspace_maps", [])
        result["ok"] = True
    else:
        ws = _extract_workspaces(plan)
        if ws is not None:
            result["steps"].append({"step": "extract-workspaces", "result": ws})
            ui.ok(f"工作区解压完成：{ws['files']:,} 个文件")
        claw = _extract_claw(plan)
        if claw is not None:
            result["steps"].append({"step": "extract-claw", "result": claw})
            ui.ok(f"Claw 解压完成：{claw['files']:,} 个文件")
        before = _dsh_session_count(target)
        tmp = Path(tempfile.mkdtemp(prefix="pkg-restore-", dir=str(ui.STATE)))
        try:
            prefixes = ["projects"] + (["skills"] if plan["options"]["with_skills"] else [])
            ui.log("  解压主包项目文件（仅 projects%s）..." % (
                " + skills" if plan["options"]["with_skills"] else ""))
            ext = pkg.extract_package(plan["packages"]["main"]["path"], tmp,
                                      prefixes=prefixes,
                                      progress=lambda i, n, name: ui.log(
                                          f"  main {i:,}/{n:,} {name[:100]}") if i % 5000 == 0 else None)
            result["steps"].append({"step": "extract-main", "result": ext})
            from adapters.workbuddy import source_session_ids
            src_ids = source_session_ids(tmp)
            coll = collide.check(source_ids=src_ids, target_root=target / "sessions")
            if coll["collisions"]:
                raise RestoreError(f"解压后的源会话与目标撞车：{len(coll['collisions'])}")
            cmd = [sys.executable, str(CONVERTER),
                   "--wb-root", str(tmp), "--dsh-root", str(target),
                   "--workspace-path", plan["options"]["workspace_path"],
                   "--days", "0", "--inspect"]
            logi = _state_path("package_apply_inspect.log")
            rc_i, tail_i = _run_logged(cmd, logi)
            result["steps"].append({"step": "inspect-converter", "rc": rc_i,
                                    "log": str(logi), "tail": tail_i})
            if rc_i not in (0, 1):
                raise RestoreError(f"转换器体检失败，退出码 {rc_i}；见 {logi}")
            if rc_i == 1 and not plan["options"]["allow_skipped"]:
                raise RestoreError(
                    f"转换器报告有会话被拒绝写入（退出码 1）；"
                    f"确认可放弃后加 --allow-skipped 重新 plan/confirm。见 {logi}"
                )
            cmd = [sys.executable, str(CONVERTER),
                   "--wb-root", str(tmp), "--dsh-root", str(target),
                   "--workspace-path", plan["options"]["workspace_path"],
                   "--days", "0", "--apply"]
            if plan["options"]["allow_skipped"]:
                cmd.append("--allow-skipped")
            loga = _state_path("package_apply_converter.log")
            rc, tail = _run_logged(cmd, loga)
            result["steps"].append({"step": "convert-dsh", "rc": rc,
                                    "log": str(loga), "tail": tail})
            if rc != 0:
                raise RestoreError(f"DSH 转换失败，退出码 {rc}；见 {loga}")
            if plan["options"]["with_skills"]:
                added, skipped = _copy_skills(tmp, target)
                result["skills_added"] = added
                result["skills_skipped"] = skipped
                result["steps"].append({"step": "copy-skills",
                                        "added": added, "skipped": skipped})
                ui.ok(f"技能复制：新增 {len(added)}，跳过 {len(skipped)}")
        finally:
            import shutil
            shutil.rmtree(tmp, ignore_errors=True)
        after = _dsh_session_count(target)
        result["dsh_sessions_before"] = before
        result["dsh_sessions_after"] = after
        result["dsh_workspace_path"] = plan["options"]["workspace_path"]
        result["workspace_maps"] = plan.get("workspace_maps", [])
        result["ok"] = True
    ui.save_json(PKG_APPLY, result)
    return result


def verify_applied() -> list[tuple[str, str, str]]:
    res = ui.load_json(PKG_APPLY)
    if not isinstance(res, dict) or res.get("kind") != "package-restore-apply":
        raise RestoreError("没有 package_apply.json；请先执行 apply")
    rows: list[tuple[str, str, str]] = []
    target = Path(res["target"])
    if res["product"] == "workbuddy":
        cur = _wb_db_counts(target)
        rows.append(("WorkBuddy DB", "PASS" if cur.get("exists") else "FAIL", cur.get("path", "")))
        if cur.get("exists"):
            if cur.get("integrity") != "ok":
                raise RestoreError(f"WorkBuddy 数据库 integrity_check 失败：{cur.get('integrity')}")
            before = res.get("workbuddy_after", {})
            for t in ("sessions", "automations", "workspaces"):
                if before.get(t) is not None and cur.get(t) is not None:
                    rows.append((f"WorkBuddy {t}", f"{cur[t]:,}", "库内计数"))
        for m in res.get("workspace_maps", []):
            d = Path(m["destination"])
            rows.append(("workspace", "PASS" if d.is_dir() else "FAIL", str(d)))
    else:
        try:
            n = _dsh_session_count(target)
            rows.append(("DSH sessions", f"{n:,}", str(target / "sessions")))
            if n < res.get("dsh_sessions_before", 0):
                raise RestoreError("DSH 恢复后会话数少于恢复前！")
        except RestoreError as e:
            rows.append(("DSH sessions", "FAIL", str(e)))
            raise
        rows.append(("DSH workspace", "PASS" if Path(res.get("dsh_workspace_path", "")).is_dir()
                     else "FAIL", res.get("dsh_workspace_path", "")))
        rows.append(("skills", f"added={len(res.get('skills_added', []))} "
                     f"skipped={len(res.get('skills_skipped', []))}",
                     str(target / "skills")))
        for m in res.get("workspace_maps", []):
            rows.append(("workspace", "PASS" if Path(m["destination"]).is_dir() else "FAIL",
                         m["destination"]))
    rows.append(("apply ok", "PASS" if res.get("ok") else "FAIL",
                 res.get("applied_at", "")))
    return rows
