#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""迁移包安全处理与恢复编排的回归测试。"""
from __future__ import annotations

import hashlib
import json
import zipfile
from pathlib import Path

import pytest

from lib import confirm, pkg, pkg_restore as pr, ui


def _zip(path: Path, entries: dict[str, bytes | str]) -> Path:
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, data in entries.items():
            zf.writestr(name, data)
    return path


def _manifest(extra: dict | None = None) -> str:
    m = {"schema_version": 2, "tool_version": "test", "checksums": {}}
    if extra:
        m.update(extra)
    return json.dumps(m, ensure_ascii=False)


def _main_zip(p: Path, *, checksum_ok: bool = True) -> Path:
    db = b"fake-workbuddy-db"
    sha = hashlib.sha256(db).hexdigest()
    manifest = _manifest({"checksums": {"db/workbuddy.db": f"sha256:{sha}"}})
    if not checksum_ok:
        manifest = _manifest({"checksums": {"db/workbuddy.db": "sha256:" + "0" * 64}})
    return _zip(p, {
        "manifest.json": manifest,
        "db/workbuddy.db": db,
        "projects/p1/a.jsonl": json.dumps({"sessionId": "aaaa"}) + "\n",
        "skills/foo/SKILL.md": "---\nname: foo\n---\n",
        "skills/foo/scripts/run.sh": "#!/bin/sh\n",
    })


def test_inspect_rejects_path_traversal(tmp_path):
    z = _zip(tmp_path / "bad.zip", {"../evil.txt": "x"})
    with pytest.raises(pkg.PackageError):
        pkg.inspect_package(z)


def test_inspect_duplicates_and_checksums(tmp_path):
    z = tmp_path / "dup.zip"
    with zipfile.ZipFile(z, "w") as zf:
        zf.writestr("manifest.json", _manifest({"checksums": {}}))
        zf.writestr("a.txt", "first")
        zf.writestr("a.txt", "second")
        zf.writestr("b.txt", "same")
        zf.writestr("b.txt", "same")
    insp = pkg.inspect_package(z)
    assert insp.duplicate_files == 2
    assert insp.conflicting_duplicates == 1
    assert insp.files == 5 and insp.unique_files == 3

    good = _main_zip(tmp_path / "good.zip")
    i = pkg.inspect_package(good)
    assert pkg.verify_checksums(i)["mismatches"] == []
    bad = _main_zip(tmp_path / "badcs.zip", checksum_ok=False)
    j = pkg.inspect_package(bad)
    assert pkg.verify_checksums(j)["mismatches"]


def test_extract_first_wins_and_prefix(tmp_path):
    # writestr 的字典不能重复键，这里手动追加两条同名条目
    z = tmp_path / "dup.zip"
    with zipfile.ZipFile(z, "w") as zf:
        zf.writestr("skills/foo/SKILL.md", "first")
        zf.writestr("skills/foo/SKILL.md", "second")
        zf.writestr("other/x.txt", "nope")
        zf.writestr("manifest.json", "{}")
    with pytest.raises(pkg.PackageError):
        pkg.extract_package(z, tmp_path / "reject", prefixes=["skills"])
    out = tmp_path / "out"
    stats = pkg.extract_package(z, out, prefixes=["skills"],
                                 allow_conflicting_duplicates=True)
    assert stats["files"] == 1
    assert (out / "skills/foo/SKILL.md").read_text() == "first"
    assert not (out / "other").exists()
    with pytest.raises(pkg.PackageError):
        pkg.extract_package(z, out, prefixes=["skills"])


def test_plan_dsh_and_skills_collision(tmp_path):
    main = _main_zip(tmp_path / "wb.zip")
    target = tmp_path / "dsh"
    (target / "sessions").mkdir(parents=True)
    ws = tmp_path / "workspace"
    ws.mkdir()
    plan = pr.build_plan("dsh", str(main), str(target),
                         workspace_path=str(ws), with_skills=True)
    assert not plan["blockers"], plan["blockers"]
    assert plan["dsh"]["source_session_ids"] == 1
    assert plan["dsh"]["skills_to_add"] == ["foo"]
    assert plan["dsh"]["collisions"] == 0

    # 目标已有同名 skill -> 计划里跳过，不覆盖
    (target / "skills" / "foo").mkdir(parents=True)
    (target / "skills" / "foo" / "SKILL.md").write_text("keep", encoding="utf-8")
    plan2 = pr.build_plan("dsh", str(main), str(target),
                          workspace_path=str(ws), with_skills=True)
    assert "foo" in plan2["dsh"]["skills_to_skip"]
    assert plan2["dsh"]["skills_to_add"] == []


def test_plan_workbuddy_uses_importer_dry_run(tmp_path):
    main = _main_zip(tmp_path / "wb.zip")
    target = tmp_path / "wb"
    target.mkdir()
    fake = tmp_path / "fake_import.py"
    fake.write_text("import sys\nprint('fake-importer', sys.argv[1:])\n", encoding="utf-8")
    plan = pr.build_plan("workbuddy", str(main), str(target),
                         importer=str(fake))
    assert not plan["blockers"], plan["blockers"]
    assert plan["workbuddy"]["dry_run"]["rc"] == 0
    assert "--dry-run" in plan["workbuddy"]["dry_run"]["cmd"]


def test_plan_checksum_mismatch_is_blocker(tmp_path):
    main = _main_zip(tmp_path / "wb.zip", checksum_ok=False)
    target = tmp_path / "dsh"
    (target / "sessions").mkdir(parents=True)
    ws = tmp_path / "ws"
    ws.mkdir()
    plan = pr.build_plan("dsh", str(main), str(target), workspace_path=str(ws))
    assert any("checksums" in b for b in plan["blockers"])


def test_apply_dsh_with_fake_converter(tmp_path, monkeypatch):
    main = _main_zip(tmp_path / "wb.zip")
    target = tmp_path / "dsh"
    (target / "sessions").mkdir(parents=True)
    ws = tmp_path / "workspace"
    ws.mkdir()
    state = tmp_path / "state"
    state.mkdir()
    monkeypatch.setattr(ui, "STATE", state)
    monkeypatch.setattr(ui, "is_tty", lambda: True)

    fake_conv = tmp_path / "fake_conv.py"
    fake_conv.write_text("import sys\nprint('fake-converter', sys.argv[1:])\n", encoding="utf-8")
    monkeypatch.setattr(pr, "CONVERTER", fake_conv)
    plan = pr.build_plan("dsh", str(main), str(target),
                         workspace_path=str(ws), with_skills=True)
    assert not plan["blockers"], plan["blockers"]
    confirm.write(Path(pr.PKG_CONFIRM), payload=plan,
                  ws_root=plan["target"]["root"])
    res = pr.apply_plan(plan)
    assert res["ok"] is True
    assert (state / pr.PKG_APPLY).is_file()
    assert (target / "skills" / "foo" / "SKILL.md").is_file()


def test_workspaces_manifest_mapping(tmp_path):
    w = _zip(tmp_path / "ws.zip", {
        "manifest.json": json.dumps({"workspaces": [
            {"project_id": "p-one", "source_path": "C:\\Users\\a\\Work",
             "files_kept": 2, "bytes_uncompressed": 12},
        ]}),
        "workspaces/p-one/a.txt": "hi",
    })
    insp = pkg.inspect_package(w)
    maps = pr._workspaces_from_manifest(insp, tmp_path / "restore")
    assert maps[0]["source_path"] == "C:\\Users\\a\\Work"
    assert maps[0]["path_map"].endswith("restore/workspaces/p-one")


def test_bad_package_is_restore_error(tmp_path):
    target = tmp_path / "dsh"
    (target / "sessions").mkdir(parents=True)
    ws = tmp_path / "ws"
    ws.mkdir()
    with pytest.raises(pr.RestoreError):
        pr.build_plan("dsh", str(tmp_path / "missing.zip"), str(target),
                      workspace_path=str(ws))


def test_destination_became_nonempty(tmp_path):
    dest = tmp_path / "restore"
    dest.mkdir()
    plan = {"workspace_destination": {"path": str(dest)}}
    pr._check_destinations_empty(plan)  # 空目录通过
    (dest / "late.txt").write_text("late", encoding="utf-8")
    with pytest.raises(pr.RestoreError):
        pr._check_destinations_empty(plan)
