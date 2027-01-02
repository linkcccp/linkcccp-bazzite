#!/usr/bin/env python3
"""Generate GitHub Release notes by comparing RPM manifests between builds.

Only Python's standard library is required.
"""

from __future__ import annotations

import argparse
import datetime
import json
import os
import re
import sys
from pathlib import Path

KEY_PACKAGE_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("内核", re.compile(r"^(kernel|kernel-core|kernel-modules|kernel-modules-core|kernel-modules-extra|kernel-devel)$")),
    ("NVIDIA 驱动", re.compile(r"^(kmod-nvidia.*|nvidia-driver.*|xorg-x11-drv-nvidia.*|akmod-nvidia.*|cuda.*)$")),
    ("图形与桌面", re.compile(r"^(mesa-.*|plasma-desktop|plasma-workspace|kwin-wayland|kwin-common|wayland|pipewire|wireplumber)$")),
    ("输入法与中文化", re.compile(r"^(fcitx5.*|langpacks-zh_CN|glibc-langpack-zh|glibc-all-langpacks)$")),
    ("代理工具", re.compile(r"^(clash-verge.*|v2raya.*)$")),
    ("系统与容器", re.compile(r"^(bootc|ostree|rpm-ostree|systemd|podman|docker-ce|code|incus|libvirt)$")),
]

MAX_INLINE_ROWS = 40
MAX_COLLAPSED_ROWS = 300


def parse_manifest(path: Path) -> dict[tuple[str, str], str]:
    """Parse NAME<TAB>EVR<TAB>ARCH lines into {(name, arch): evr}."""
    packages: dict[tuple[str, str], str] = {}
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        parts = line.split("\t")
        if len(parts) < 3:
            continue
        name, evr, arch = parts[0], parts[1], parts[2]
        key = (name, arch)
        if key in packages and packages[key] != evr:
            # Keep deterministic output if a package appears multiple times (e.g. multiple kernels).
            existing = packages[key].split(" | ")
            if evr not in existing:
                existing.append(evr)
                packages[key] = " | ".join(sorted(existing))
        else:
            packages[key] = evr
    return packages


def parse_git_log(path: Path | None) -> list[str]:
    if path is None or not path.exists():
        return []
    return [line.strip() for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def is_key_package(name: str) -> str | None:
    for group, pattern in KEY_PACKAGE_PATTERNS:
        if pattern.match(name):
            return group
    return None


def fmt_pkg(name: str, arch: str) -> str:
    if arch in ("noarch", "x86_64"):
        return f"`{name}`"
    return f"`{name}.{arch}`"


def render_change_table(
    rows: list[tuple[str, str, str]],
    col_headers: tuple[str, str, str],
) -> list[str]:
    lines = [
        f"| {col_headers[0]} | {col_headers[1]} | {col_headers[2]} |",
        "| --- | --- | --- |",
    ]
    for a, b, c in rows:
        lines.append(f"| {a} | {b} | {c} |")
    return lines


def render_section(
    title: str,
    rows: list[tuple[str, str, str]],
    col_headers: tuple[str, str, str],
) -> list[str]:
    if not rows:
        return []
    lines = [f"### {title}（{len(rows)}）", ""]
    truncated = len(rows) > MAX_COLLAPSED_ROWS
    shown = rows[:MAX_COLLAPSED_ROWS]
    table = render_change_table(shown, col_headers)
    if len(rows) > MAX_INLINE_ROWS:
        lines.append(f"<details><summary>展开查看 {len(shown)} 条记录</summary>")
        lines.append("")
        lines.extend(table)
        lines.append("")
        lines.append("</details>")
    else:
        lines.extend(table)
    if truncated:
        lines.append("")
        lines.append(
            f"> 仅展示前 {MAX_COLLAPSED_ROWS} 条，完整清单请对比附件 `rpm-manifest.txt`。"
        )
    lines.append("")
    return lines


def main() -> int:
    parser = argparse.ArgumentParser(description="Generate release notes from RPM manifests.")
    parser.add_argument("--current-manifest", required=True, type=Path)
    parser.add_argument("--previous-manifest", type=Path, default=None)
    parser.add_argument("--output-notes", required=True, type=Path)
    parser.add_argument("--output-meta", required=True, type=Path)
    parser.add_argument("--version", required=True)
    parser.add_argument("--upstream-version", default="")
    parser.add_argument("--own-version", default="")
    parser.add_argument("--digest", default="")
    parser.add_argument("--image-ref", required=True)
    parser.add_argument("--r2-ref", default="")
    parser.add_argument("--prev-tag", default="")
    parser.add_argument("--commit", default="")
    parser.add_argument("--prev-commit", default="")
    parser.add_argument("--git-log-file", type=Path, default=None)
    parser.add_argument("--run-url", default="")
    parser.add_argument("--kernel-version", default="")
    parser.add_argument("--os-pretty-name", default="")
    args = parser.parse_args()

    curr = parse_manifest(args.current_manifest)
    has_prev = args.previous_manifest is not None and args.previous_manifest.is_file()
    prev = parse_manifest(args.previous_manifest) if has_prev else {}

    added: list[tuple[str, str, str]] = []
    removed: list[tuple[str, str, str]] = []
    changed: list[tuple[str, str, str]] = []
    key_changes: list[tuple[str, str, str]] = []

    if has_prev:
        all_keys = sorted(set(prev) | set(curr))
        for key in all_keys:
            name, arch = key
            old_evr = prev.get(key)
            new_evr = curr.get(key)
            if old_evr is None and new_evr is not None:
                added.append((fmt_pkg(name, arch), arch, f"`{new_evr}`"))
                group = is_key_package(name)
                if group:
                    key_changes.append((group, fmt_pkg(name, arch), f"新增 `{new_evr}`"))
            elif new_evr is None and old_evr is not None:
                removed.append((fmt_pkg(name, arch), arch, f"`{old_evr}`"))
                group = is_key_package(name)
                if group:
                    key_changes.append((group, fmt_pkg(name, arch), f"移除 `{old_evr}`"))
            elif old_evr != new_evr:
                changed.append((fmt_pkg(name, arch), f"`{old_evr}`", f"`{new_evr}`"))
                group = is_key_package(name)
                if group:
                    key_changes.append((group, fmt_pkg(name, arch), f"`{old_evr}` → `{new_evr}`"))

    git_commits = parse_git_log(args.git_log_file)
    has_pkg_changes = bool(added or removed or changed)
    now_utc = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")

    lines: list[str] = []
    lines.append(f"## {args.version}")
    lines.append("")

    # Top-level summary banner
    if not has_prev:
        lines.append(
            f"> **首次发布基线**：共记录 **{len(curr)}** 个 RPM 软件包。"
            "后续每次构建都会自动与上一版 Release 的 `rpm-manifest.txt` 对比。"
        )
    elif has_pkg_changes:
        lines.append(
            f"> **有软件变化**（对比 `{args.prev_tag or '上一版'}`）："
            f"变更 **{len(changed)}** · 新增 **{len(added)}** · 移除 **{len(removed)}**"
            f"（当前共 **{len(curr)}** 个 RPM 包）"
        )
    else:
        lines.append(
            f"> **无软件变化**（对比 `{args.prev_tag or '上一版'}`）："
            f"全部 **{len(curr)}** 个 RPM 软件包版本与上一版完全一致。"
        )
    lines.append("")

    # Metadata table
    meta_rows = [
        ("镜像版本", f"`{args.version}`"),
        ("构建时间", now_utc),
    ]
    if args.upstream_version:
        meta_rows.append(("上游基座版本", f"`{args.upstream_version}`"))
    if args.own_version:
        meta_rows.append(("仓库定制版本", f"`v{args.own_version}`"))
    if args.os_pretty_name:
        meta_rows.append(("系统标识", f"`{args.os_pretty_name}`"))
    if args.kernel_version:
        meta_rows.append(("内核版本", f"`{args.kernel_version}`"))
    if args.digest:
        meta_rows.append(("镜像 Digest", f"`{args.digest}`"))
    if args.commit:
        meta_rows.append(("Git 提交", f"`{args.commit[:7]}`"))
    if args.prev_tag:
        meta_rows.append(("对比基准 Release", f"`{args.prev_tag}`"))
    if args.run_url:
        meta_rows.append(("构建日志", f"[GitHub Actions Run]({args.run_url})"))

    lines.append("| 项目 | 值 |")
    lines.append("| --- | --- |")
    for k, v in meta_rows:
        lines.append(f"| {k} | {v} |")
    lines.append("")

    # Git commits
    if git_commits:
        lines.append(f"### 仓库提交变更（{len(git_commits)}）")
        lines.append("")
        for commit_line in git_commits:
            lines.append(f"- {commit_line}")
        lines.append("")
    elif has_prev and args.prev_commit and args.commit and args.prev_commit == args.commit:
        lines.append("### 仓库提交变更")
        lines.append("")
        lines.append("- 与上一版构建相比，本仓库无新增提交（定时或手动重建）。")
        lines.append("")

    # Key packages highlight
    if key_changes:
        lines.append(f"### 关键软件包变化（{len(key_changes)}）")
        lines.append("")
        lines.extend(render_change_table(key_changes, ("分类", "包名", "变化")))
        lines.append("")

    # Detailed RPM diffs
    if has_prev:
        lines.extend(render_section("RPM 版本变更", changed, ("包名", "旧版本", "新版本")))
        lines.extend(render_section("RPM 新增", added, ("包名", "架构", "版本")))
        lines.extend(render_section("RPM 移除", removed, ("包名", "架构", "版本")))

    # Switch / pull commands
    lines.append("### 拉取与切换")
    lines.append("")
    lines.append("```sh")
    lines.append(f"# 切换到此版本（GHCR）")
    lines.append(f"sudo bootc switch {args.image_ref}:{args.version}")
    if args.r2_ref:
        lines.append(f"# 或通过 Cloudflare R2 镜像拉取 latest")
        lines.append(f"sudo bootc switch {args.r2_ref}:latest")
    lines.append("```")
    lines.append("")
    lines.append("---")
    lines.append("附件包含完整的 `rpm-manifest.txt`（格式：`NAME\\tEVR\\tARCH`）与 `release-meta.json`。")
    lines.append("")

    args.output_notes.parent.mkdir(parents=True, exist_ok=True)
    args.output_notes.write_text("\n".join(lines), encoding="utf-8")

    meta = {
        "version": args.version,
        "upstream_version": args.upstream_version,
        "own_version": args.own_version,
        "os_pretty_name": args.os_pretty_name,
        "kernel_version": args.kernel_version,
        "digest": args.digest,
        "commit": args.commit,
        "prev_tag": args.prev_tag,
        "prev_commit": args.prev_commit,
        "has_previous_baseline": has_prev,
        "rpm_total": len(curr),
        "rpm_changed": len(changed),
        "rpm_added": len(added),
        "rpm_removed": len(removed),
        "has_package_changes": has_pkg_changes,
        "git_commits": len(git_commits),
        "generated_at": now_utc,
    }
    args.output_meta.write_text(json.dumps(meta, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    print(
        f"Release notes generated: baseline={'yes' if has_prev else 'no'}, "
        f"total={len(curr)}, changed={len(changed)}, added={len(added)}, removed={len(removed)}, "
        f"git_commits={len(git_commits)}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
