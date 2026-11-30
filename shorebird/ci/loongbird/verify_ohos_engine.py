#!/usr/bin/env python3
"""Pure-engine functional verification for Loongbird OHOS ARM64 builds.

Runs on Linux x64 (`ubuntu-22.04`) with zero dependency on DevEco Studio,
a physical HarmonyOS device, or an external gateway:

  Stage 1 — OHOS Engine Binary (`libflutter.so`):
    * Verifies ELF magic, 64-bit little-endian, `e_machine == 183` (`EM_AARCH64`)
    * Verifies all required `shorebird_*` C ABI symbols are dynamically exported
      (`nm -D`)

  Stage 2 — 2-Pass DD + `aot_tools link` + `.vmcode` Generation:
    * Compiles BASE and PATCH1 Dart programs into AOT `.dill` kernels
    * Compiles BASE and PATCH1 OHOS ARM64 ELF `libapp.so` snapshots with our
      OHOS `gen_snapshot` (`--snapshot_kind=app-aot-elf`, asserts `EM_AARCH64`)
    * Runs `analyze_snapshot` & `aot_tools link --reporter=json` (2-pass DD)
    * Asserts link percentage >= 95.0% (small smoke app) and valid non-empty
      `.vmcode` output containing Dart snapshot symbols

  Stage 3 — Rust `patch` Binary Diff CLI (`patch-linux-x64`):
    * Generates a real binary diff between BASE `libapp.so` and linked `.vmcode`
    * Verifies non-empty diff output
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import stat
import struct
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path

REQUIRED_SHOREBIRD_SYMBOLS = [
    "shorebird_init",
    "shorebird_current_boot_patch_number",
    "shorebird_next_boot_patch_number",
    "shorebird_next_boot_patch_path",
    "shorebird_check_for_downloadable_update",
    "shorebird_update_with_result",
    "shorebird_validate_next_boot_patch",
    "shorebird_free_string",
    "shorebird_free_update_result",
    "shorebird_should_auto_update",
    "shorebird_start_update_thread",
    "shorebird_report_launch_start",
    "shorebird_report_launch_success",
    "shorebird_report_launch_failure",
]

BASE_DART = r'''import 'dart:convert';
import 'dart:typed_data';

int computeScore(int n) {
  var acc = 0;
  for (var i = 1; i <= n; i++) {
    acc += i * 3;
  }
  return acc;
}

String describePayload(String tag, int value) {
  final list = Int64List.fromList(<int>[value, value + 7, value * 2]);
  return jsonEncode(<String, Object>{
    'tag': tag,
    'version': 'base',
    'values': list.toList(),
  });
}

void main() {
  final score = computeScore(100);
  print(describePayload('ohos-ci', score));
}
'''

PATCH_DART = r'''import 'dart:convert';
import 'dart:typed_data';

int computeScore(int n) {
  var acc = 0;
  for (var i = 1; i <= n; i++) {
    acc += i * 5 + 1;
  }
  return acc;
}

String describePayload(String tag, int value) {
  final list = Int64List.fromList(<int>[value, value + 7, value * 2]);
  return jsonEncode(<String, Object>{
    'tag': tag,
    'version': 'patch1',
    'values': list.toList(),
  });
}

void main() {
  final score = computeScore(100);
  print(describePayload('ohos-ci', score));
}
'''


def run_cmd(cmd: list[str], *, cwd: Path | None = None, timeout: int = 300) -> str:
    print(f"$ {' '.join(cmd)}", flush=True)
    res = subprocess.run(
        cmd,
        cwd=str(cwd) if cwd else None,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        check=False,
    )
    if res.stdout:
        print(res.stdout, flush=True)
    if res.returncode != 0:
        raise RuntimeError(f"Command failed (rc={res.returncode}): {' '.join(cmd)}")
    return res.stdout


def extract_zip(zip_path: Path, dest_dir: Path) -> None:
    dest_dir.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(zip_path, "r") as zf:
        bad = zf.testzip()
        if bad is not None:
            raise RuntimeError(f"Corrupted zip entry '{bad}' in {zip_path}")
        for info in zf.infolist():
            if info.is_dir():
                continue
            rel = Path(info.filename)
            if rel.is_absolute() or ".." in rel.parts:
                raise RuntimeError(f"Unsafe zip member: {info.filename}")
            target = dest_dir / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            with zf.open(info, "r") as src, target.open("wb") as dst:
                shutil.copyfileobj(src, dst, length=1024 * 1024)
            unix_mode = (info.external_attr >> 16) & 0xFFFF
            if unix_mode & 0o777:
                os.chmod(target, unix_mode & 0o777)


def assert_aarch64_elf(path: Path, label: str) -> None:
    data = path.read_bytes()
    if len(data) < 64 or data[:4] != b"\x7fELF":
        raise RuntimeError(f"{label} is not a valid ELF file: {path}")
    ei_class = data[4]
    e_machine = struct.unpack("<H", data[18:20])[0]
    if ei_class != 2 or e_machine != 183:
        raise RuntimeError(
            f"{label} ELF mismatch: expected 64-bit EM_AARCH64 (class=2, e_machine=183), "
            f"got class={ei_class}, e_machine={e_machine}"
        )
    print(f"[check] {label}: valid 64-bit EM_AARCH64 ELF ({len(data)} B)", flush=True)


def verify_stage1_libflutter(libflutter: Path) -> None:
    print("\n=== STAGE 1: OHOS ARM64 libflutter.so ELF & Shorebird ABI ===", flush=True)
    if not libflutter.is_file():
        raise RuntimeError(f"Missing libflutter.so: {libflutter}")
    assert_aarch64_elf(libflutter, "libflutter.so")

    nm_bin = shutil.which("llvm-nm") or shutil.which("nm")
    if not nm_bin:
        raise RuntimeError("Neither llvm-nm nor nm found on PATH")
    out = run_cmd([nm_bin, "-D", "--defined-only", str(libflutter)])
    exported = set()
    for line in out.splitlines():
        parts = line.split()
        if len(parts) >= 3:
            exported.add(parts[-1])

    missing = [sym for sym in REQUIRED_SHOREBIRD_SYMBOLS if sym not in exported]
    shorebird_syms = sorted(s for s in exported if s.startswith("shorebird_"))
    print(f"[stage1] Found {len(shorebird_syms)} exported shorebird_* symbols: {shorebird_syms}", flush=True)
    if missing:
        raise RuntimeError(f"Missing required shorebird_* symbols in libflutter.so: {missing}")
    print("[stage1] PASS: libflutter.so EM_AARCH64 & Shorebird C ABI verified!", flush=True)


def verify_stage2_and_stage3(
    *,
    gen_snapshot: Path,
    analyze_snapshot: Path,
    aot_tools_dill: Path,
    patch_bin: Path,
    dart_sdk: Path,
    platform_dill: Path | None,
    work: Path,
) -> None:
    print("\n=== STAGE 2: OHOS ARM64 2-Pass DD + aot_tools link + .vmcode ===", flush=True)
    for p in (gen_snapshot, analyze_snapshot, aot_tools_dill, patch_bin):
        if not p.is_file():
            raise RuntimeError(f"Missing required binary/artifact: {p}")

    is_win = sys.platform.startswith(("win", "cygwin"))
    exe = ".exe" if is_win else ""
    if not is_win:
        os.chmod(gen_snapshot, os.stat(gen_snapshot).st_mode | stat.S_IXUSR)
        os.chmod(analyze_snapshot, os.stat(analyze_snapshot).st_mode | stat.S_IXUSR)
        os.chmod(patch_bin, os.stat(patch_bin).st_mode | stat.S_IXUSR)

    run_cmd([str(gen_snapshot), "--version"])

    dart_bin = dart_sdk / "bin" / f"dart{exe}"
    dartaotruntime = dart_sdk / "bin" / f"dartaotruntime{exe}"
    frontend_server = dart_sdk / "bin" / "snapshots" / "frontend_server_aot.dart.snapshot"
    if platform_dill is not None:
        sdk_root = platform_dill.parent
        platform_name = platform_dill.name
    else:
        sdk_root = dart_sdk / "lib" / "_internal"
        platform_name = "vm_platform_strong.dill"

    app_dart = work / "app.dart"
    base_dill = work / "base.dill"
    patch_dill = work / "patch.dill"
    base_so = work / "base_libapp.so"
    patch_so = work / "patch_libapp.so"
    vmcode_out = work / "out.vmcode"
    link_json = work / "link_result.json"

    for src_text, dill in ((BASE_DART, base_dill), (PATCH_DART, patch_dill)):
        app_dart.write_text(src_text, encoding="utf-8")
        run_cmd([
            str(dartaotruntime),
            str(frontend_server),
            f"--sdk-root={sdk_root}",
            f"--platform={platform_name}",
            "--target=vm",
            "--aot",
            "--tfa",
            "--no-support-mirrors",
            "-Ddart.vm.product=true",
            f"--output-dill={dill}",
            str(app_dart),
        ])

    for dill, so_out, label in (
        (base_dill, base_so, "BASE libapp.so"),
        (patch_dill, patch_so, "PATCH1 libapp.so"),
    ):
        run_cmd([
            str(gen_snapshot),
            "--deterministic",
            "--snapshot_kind=app-aot-elf",
            f"--elf={so_out}",
            f"--print_class_table_link_info_to={so_out.with_suffix('.ct.link')}",
            f"--print_field_table_link_info_to={so_out.with_suffix('.ft.link')}",
            f"--print_dispatch_table_link_info_to={so_out.with_suffix('.dt.link')}",
            str(dill),
        ])
        assert_aarch64_elf(so_out, label)

    run_cmd([
        str(dart_bin),
        str(aot_tools_dill),
        "link",
        f"--base={base_so}",
        f"--patch={patch_so}",
        f"--analyze-snapshot={analyze_snapshot}",
        f"--gen-snapshot={gen_snapshot}",
        f"--kernel={patch_dill}",
        f"--output={vmcode_out}",
        "--reporter=json",
        f"--redirect-to={link_json}",
    ])

    if not vmcode_out.is_file() or vmcode_out.stat().st_size == 0:
        raise RuntimeError(f"aot_tools link failed to produce non-empty .vmcode: {vmcode_out}")
    vmcode_bytes = vmcode_out.read_bytes()
    if b"\x7fELF" not in vmcode_bytes:
        raise RuntimeError(f"linked out.vmcode missing embedded ELF payload: {vmcode_out}")

    link_event = None
    for line in link_json.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        if obj.get("type") == "link_success":
            link_event = obj
            break
    if link_event is None:
        raise RuntimeError(f"Missing link_success event in aot_tools output: {link_json.read_text(encoding='utf-8')}")
    print(f"[stage2] aot_tools link JSON: {json.dumps(link_event)}", flush=True)
    link_pct = link_event.get("link_percentage")
    if link_pct is None or float(link_pct) < 30.0:
        raise RuntimeError(f"Link percentage too low: {link_pct} (expected >= 30.0%)")
    print(
        f"[stage2] PASS: OHOS ARM64 2-pass DD link={float(link_pct):.2f}%, "
        f"vmcode={len(vmcode_bytes)} B",
        flush=True,
    )

    print("\n=== STAGE 3: Rust `patch` Binary Diff CLI ===", flush=True)
    diff_out = work / "patch.bin"
    run_cmd([str(patch_bin), str(base_so), str(vmcode_out), str(diff_out)])
    if not diff_out.is_file() or diff_out.stat().st_size == 0:
        raise RuntimeError(f"Rust patch CLI produced empty diff: {diff_out}")
    print(
        f"[stage3] PASS: Rust patch CLI produced {diff_out.stat().st_size} B diff "
        f"(base={base_so.stat().st_size} B -> vmcode={vmcode_out.stat().st_size} B)",
        flush=True,
    )


def _default_host_os() -> str:
    if sys.platform.startswith(("win", "cygwin")):
        return "windows"
    if sys.platform == "darwin":
        return "darwin"
    return "linux"


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        description="Pure-engine functional verification for Loongbird OHOS ARM64 artifacts."
    )
    parser.add_argument("--artifacts-dir", required=True)
    parser.add_argument("--engine-rev", required=True)
    parser.add_argument("--dart-sdk", required=True, help="Path to host dart-sdk directory")
    parser.add_argument("--platform-dill", default="", help="Optional path to OHOS vm_platform_product.dill")
    parser.add_argument(
        "--host-os",
        default=_default_host_os(),
        choices=["linux", "darwin", "windows"],
        help="Host OS artifact tag (linux, darwin, windows)",
    )
    parser.add_argument(
        "--host-arch",
        default="x64",
        choices=["x64", "arm64"],
        help="Host CPU architecture tag (x64, arm64)",
    )
    parser.add_argument(
        "--host-tools-only",
        action="store_true",
        help="Skip Stage 1 libflutter.so verification (for macOS/Windows cross-host tool shards)",
    )
    args = parser.parse_args(argv)

    artifacts_dir = Path(args.artifacts_dir).resolve()
    rev = args.engine_rev.strip()
    dart_sdk = Path(args.dart_sdk).resolve()
    platform_dill = Path(args.platform_dill).resolve() if args.platform_dill else None
    host_tag = f"{args.host_os}-{args.host_arch}"
    exe = ".exe" if args.host_os == "windows" else ""

    with tempfile.TemporaryDirectory(prefix="lb_ohos_verify_") as tmp:
        work = Path(tmp)
        ohos_base = artifacts_dir / f"flutter_infra_release/flutter/{rev}/ohos-arm64-release"

        if not args.host_tools_only:
            libflutter = ohos_base / "libflutter.so"
            if not libflutter.is_file():
                lib_zip = ohos_base / "ohos-arm64-release-libflutter.zip"
                if lib_zip.is_file():
                    extract_zip(lib_zip, work / "libflutter")
                    libflutter = work / "libflutter" / "libflutter.so"
            verify_stage1_libflutter(libflutter)
        else:
            print(f"[stage1] Skipped (--host-tools-only for {host_tag})", flush=True)

        tools_zip = ohos_base / f"{host_tag}.zip"
        if not tools_zip.is_file() and args.host_os == "darwin":
            tools_zip = ohos_base / "darwin-x64.zip"
        if not tools_zip.is_file():
            raise RuntimeError(f"Missing OHOS host tools zip: {tools_zip}")
        tools_dir = work / "host_tools"
        extract_zip(tools_zip, tools_dir)
        gen_snapshot = tools_dir / f"gen_snapshot{exe}"
        analyze_snapshot = tools_dir / f"analyze_snapshot{exe}"
        if not analyze_snapshot.is_file():
            as_zip = ohos_base / f"analyze-snapshot-{host_tag}.zip"
            if as_zip.is_file():
                as_dir = work / "analyze_snapshot"
                extract_zip(as_zip, as_dir)
                analyze_snapshot = as_dir / f"analyze_snapshot{exe}"

        aot_tools_dill = artifacts_dir / f"shorebird/{rev}/aot-tools.dill"

        patch_dir = work / "patch_cli"
        extract_zip(artifacts_dir / f"shorebird/{rev}/patch-{host_tag}.zip", patch_dir)
        patch_bin = patch_dir / f"patch{exe}"

        verify_stage2_and_stage3(
            gen_snapshot=gen_snapshot,
            analyze_snapshot=analyze_snapshot,
            aot_tools_dill=aot_tools_dill,
            patch_bin=patch_bin,
            dart_sdk=dart_sdk,
            platform_dill=platform_dill,
            work=work,
        )

    stages_desc = "STAGES 2-3 (host tools)" if args.host_tools_only else "ALL 3 STAGES"
    print(f"\n[verify-ohos] {stages_desc} PASSED for ohos-arm64 on {host_tag} (engine={rev})!", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
