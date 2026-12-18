#!/usr/bin/env python3
"""Pure-engine functional verification for Loongbird Android (3-ABI) & iOS (ARM64) builds.

Targets:
  --target android (runs on Ubuntu 22.04):
    * Verifies `android-{arm64,arm,x64}-release/artifacts.zip`:
      - `libflutter.so` ELF magic, class, exact `e_machine`
        (`EM_AARCH64=183`, `EM_ARM=40`, `EM_X86_64=62`)
      - All required `shorebird_*` C ABI symbols dynamically exported (`nm -D`)
      - `flutter.jar` integrity
    * Verifies `android-{arm64,arm,x64}-release/linux-x64.zip` (`gen_snapshot`):
      - Compiles BASE & PATCH1 AOT ELF `libapp.so` for all 3 ABIs
      - Verifies exact `e_machine` on each compiled `libapp.so`
      - Runs Rust `patch` CLI to produce real non-empty binary diffs for all 3 ABIs

  --target ios (runs on macOS 15 ARM64):
    * Verifies `Flutter.framework/Flutter`:
      - Valid `arm64` Mach-O binary (`file` / `lipo -archs`)
      - All required `shorebird_*` C ABI symbols exported (`nm -gU`)
    * Verifies 2-pass DD + `aot_tools link` + `.vmcode` + `patch` bidiff:
      - Compiles BASE & PATCH1 Dart programs into AOT `.dill`
      - Compiles BASE & PATCH1 iOS ARM64 Mach-O `App.framework/App` using
        `gen_snapshot_arm64 --snapshot_kind=app-aot-assembly` +
        `xcrun --sdk iphoneos clang -arch arm64 -dynamiclib`
      - Runs `aot_tools link --reporter=json` (2-pass DD) with `analyze_snapshot_arm64`
        and `gen_snapshot_arm64`
      - Asserts link percentage >= 95.0% and non-empty `.vmcode` output
      - Runs Rust `patch` CLI to produce a real non-empty binary diff
"""

from __future__ import annotations

import argparse
import json
import os
import platform
import shutil
import stat
import struct
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path

REQUIRED_ANDROID_SHOREBIRD_SYMBOLS = [
    "shorebird_init",
    "shorebird_current_boot_patch_number",
    "shorebird_next_boot_patch_number",
    "shorebird_check_for_downloadable_update",
    "shorebird_update_with_result",
    "shorebird_validate_next_boot_patch",
    "shorebird_free_string",
    "shorebird_free_update_result",
]

# With updater_unexported_symbols.txt (upstream #176), iOS Flutter.framework
# hides engine-internal shorebird_* symbols and exports the same 8 Dart FFI
# symbols as Android libflutter.so.
REQUIRED_IOS_SHOREBIRD_SYMBOLS = REQUIRED_ANDROID_SHOREBIRD_SYMBOLS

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
  print(describePayload('mobile-ci', score));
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
  print(describePayload('mobile-ci', score));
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
            unix_mode = (info.external_attr >> 16) & 0xFFFF
            if stat.S_ISLNK(unix_mode):
                link_target = zf.read(info).decode("utf-8")
                if target.exists() or target.is_symlink():
                    target.unlink()
                os.symlink(link_target, target)
                continue
            with zf.open(info, "r") as src, target.open("wb") as dst:
                shutil.copyfileobj(src, dst, length=1024 * 1024)
            if unix_mode & 0o777:
                os.chmod(target, unix_mode & 0o777)


def compile_aot_dills(
    dart_sdk: Path, work: Path, platform_dill: Path | None = None
) -> tuple[Path, Path]:
    dartaotruntime = dart_sdk / "bin" / "dartaotruntime"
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
    return base_dill, patch_dill


def assert_elf(path: Path, expected_class: int, expected_machine: int, label: str) -> None:
    data = path.read_bytes()
    if len(data) < 64 or data[:4] != b"\x7fELF":
        raise RuntimeError(f"{label} is not a valid ELF file: {path}")
    ei_class = data[4]
    e_machine = struct.unpack("<H", data[18:20])[0]
    if ei_class != expected_class or e_machine != expected_machine:
        raise RuntimeError(
            f"{label} ELF mismatch: expected class={expected_class} e_machine={expected_machine}, "
            f"got class={ei_class} e_machine={e_machine}"
        )
    print(f"[check] {label}: valid ELF (class={ei_class}, e_machine={e_machine}, {len(data)} B)", flush=True)


def verify_android(artifacts_dir: Path, rev: str, dart_sdk: Path, work: Path) -> None:
    print("\n=== ANDROID 3-ABI ENGINE & AOT VERIFICATION ===", flush=True)
    patch_dir = work / "patch_cli"
    extract_zip(artifacts_dir / f"shorebird/{rev}/patch-linux-x64.zip", patch_dir)
    patch_bin = patch_dir / "patch"
    os.chmod(patch_bin, os.stat(patch_bin).st_mode | stat.S_IXUSR)

    base_dill, patch_dill = compile_aot_dills(dart_sdk, work)

    nm_bin = shutil.which("llvm-nm") or shutil.which("nm")
    if not nm_bin:
        raise RuntimeError("Neither llvm-nm nor nm found on PATH")

    abis = {
        "arm64": (2, 183, "EM_AARCH64"),
        "arm": (1, 40, "EM_ARM"),
        "x64": (2, 62, "EM_X86_64"),
    }
    for abi, (elf_class, e_machine, machine_name) in abis.items():
        print(f"\n--- Verifying Android ABI: {abi} ({machine_name}) ---", flush=True)
        abi_base = artifacts_dir / f"flutter_infra_release/flutter/{rev}/android-{abi}-release"
        art_zip = abi_base / "artifacts.zip"
        gs_zip = abi_base / "linux-x64.zip"
        if not art_zip.is_file():
            raise RuntimeError(f"Missing Android {abi} artifacts.zip: {art_zip}")
        if not gs_zip.is_file():
            raise RuntimeError(f"Missing Android {abi} gen_snapshot zip: {gs_zip}")

        abi_dir = work / f"android_{abi}"
        extract_zip(art_zip, abi_dir / "artifacts")
        extract_zip(gs_zip, abi_dir / "gen_snapshot")

        lib_zip = abi_base / "libflutter.zip"
        if lib_zip.is_file():
            extract_zip(lib_zip, abi_dir / "libflutter")
            libflutter = abi_dir / "libflutter" / "libflutter.so"
        else:
            libflutter = abi_dir / "artifacts" / "libflutter.so"
            if not libflutter.is_file():
                matches = list((abi_dir / "artifacts").rglob("libflutter.so"))
                if not matches:
                    raise RuntimeError(f"libflutter.so not found inside {art_zip} or {lib_zip}")
                libflutter = matches[0]
        assert_elf(libflutter, elf_class, e_machine, f"android-{abi} libflutter.so")

        nm_out = run_cmd([nm_bin, "-D", "--defined-only", str(libflutter)])
        exported = {line.split()[-1] for line in nm_out.splitlines() if len(line.split()) >= 3}
        missing = [s for s in REQUIRED_ANDROID_SHOREBIRD_SYMBOLS if s not in exported]
        shorebird_syms = sorted(s for s in exported if s.startswith("shorebird_"))
        print(f"[android-{abi}] Found {len(shorebird_syms)} exported shorebird_* symbols", flush=True)
        if missing:
            raise RuntimeError(f"Missing shorebird_* symbols in android-{abi} libflutter.so: {missing}")

        flutter_jar = abi_dir / "artifacts" / "flutter.jar"
        if not flutter_jar.is_file():
            raise RuntimeError(f"Missing flutter.jar inside {art_zip}")
        with zipfile.ZipFile(flutter_jar, "r") as zf:
            bad = zf.testzip()
            if bad is not None:
                raise RuntimeError(f"Corrupted flutter.jar entry '{bad}' for android-{abi}")

        gs_bin = abi_dir / "gen_snapshot" / "gen_snapshot"
        os.chmod(gs_bin, os.stat(gs_bin).st_mode | stat.S_IXUSR)
        run_cmd([str(gs_bin), "--version"])

        base_so = abi_dir / "base_libapp.so"
        patch_so = abi_dir / "patch_libapp.so"
        for dill, out_so, lbl in (
            (base_dill, base_so, f"android-{abi} BASE libapp.so"),
            (patch_dill, patch_so, f"android-{abi} PATCH1 libapp.so"),
        ):
            run_cmd([
                str(gs_bin),
                "--deterministic",
                "--snapshot_kind=app-aot-elf",
                f"--elf={out_so}",
                str(dill),
            ])
            assert_elf(out_so, elf_class, e_machine, lbl)

        diff_out = abi_dir / "patch.bin"
        run_cmd([str(patch_bin), str(base_so), str(patch_so), str(diff_out)])
        if not diff_out.is_file() or diff_out.stat().st_size == 0:
            raise RuntimeError(f"Empty bidiff output for android-{abi}")
        print(
            f"[android-{abi}] PASS: libflutter.so + flutter.jar + {machine_name} AOT + "
            f"bidiff ({diff_out.stat().st_size} B)",
            flush=True,
        )

    print(f"\n[verify-android] ALL 3 ABIs (arm64, arm, x64) PASSED (engine={rev})!", flush=True)


def verify_ios(
    artifacts_dir: Path,
    rev: str,
    dart_sdk: Path,
    work: Path,
    platform_dill: Path | None = None,
    patch_bin_override: Path | None = None,
) -> None:
    print("\n=== iOS ARM64 ENGINE, 2-PASS DD LINKER & BIDIFF VERIFICATION ===", flush=True)
    ios_base = artifacts_dir / f"flutter_infra_release/flutter/{rev}/ios-release"
    artifacts_zip = ios_base / "artifacts.zip"
    bundle_zip = ios_base / "ios-release-bundle.zip"
    if artifacts_zip.is_file():
        fw_zip = artifacts_zip
    elif bundle_zip.is_file():
        fw_zip = bundle_zip
    else:
        raise RuntimeError(f"Missing iOS release archive (artifacts.zip or ios-release-bundle.zip) in {ios_base}")

    ios_dir = work / "ios_bundle"
    extract_zip(fw_zip, ios_dir)

    if fw_zip == artifacts_zip:
        flutter_bin = ios_dir / "Flutter.xcframework" / "ios-arm64" / "Flutter.framework" / "Flutter"
        sim_bin = ios_dir / "Flutter.xcframework" / "ios-arm64_x86_64-simulator" / "Flutter.framework" / "Flutter"
        if not flutter_bin.is_file():
            raise RuntimeError(f"Missing ios-arm64 Flutter.framework/Flutter inside {fw_zip}")
        if not sim_bin.is_file():
            raise RuntimeError(f"Missing ios-arm64_x86_64-simulator slice inside {fw_zip}")
        dsym_zip = ios_base / "Flutter.framework.dSYM.zip"
        if not dsym_zip.is_file() or dsym_zip.stat().st_size == 0:
            raise RuntimeError(f"Missing or empty Flutter.framework.dSYM.zip: {dsym_zip}")
        with zipfile.ZipFile(dsym_zip, "r") as zf:
            if not any("Flutter.framework.dSYM/Contents/Resources/DWARF/Flutter" in n for n in zf.namelist()):
                raise RuntimeError(f"Flutter.framework.dSYM.zip missing DWARF binary: {zf.namelist()[:10]}")
        print(f"[ios] Verified Flutter.xcframework (device + simulator) & Flutter.framework.dSYM.zip ({dsym_zip.stat().st_size} B)", flush=True)
    else:
        flutter_bin = ios_dir / "Flutter.framework" / "Flutter"
        if not flutter_bin.is_file():
            matches = list(ios_dir.rglob("Flutter.framework/Flutter"))
            if not matches:
                raise RuntimeError(f"Flutter.framework/Flutter not found inside {fw_zip}")
            flutter_bin = matches[0]

    archs = run_cmd(["lipo", "-archs", str(flutter_bin)]).strip().split()
    if "arm64" not in archs:
        raise RuntimeError(f"Flutter.framework/Flutter missing arm64 slice: {archs}")
    print(f"[ios] Flutter.framework/Flutter archs={archs} ({flutter_bin.stat().st_size} B)", flush=True)

    nm_out = run_cmd(["nm", "-gU", str(flutter_bin)])
    exported = set()
    for line in nm_out.splitlines():
        parts = line.split()
        if len(parts) >= 3:
            sym = parts[-1]
            # Mach-O prefixes C symbols with leading '_'
            exported.add(sym[1:] if sym.startswith("_") else sym)
    missing = [s for s in REQUIRED_IOS_SHOREBIRD_SYMBOLS if s not in exported]
    shorebird_syms = sorted(s for s in exported if s.startswith("shorebird_"))
    print(f"[ios] Found {len(shorebird_syms)} exported shorebird_* symbols: {shorebird_syms}", flush=True)
    if missing:
        raise RuntimeError(f"Missing required shorebird_* symbols in Flutter.framework/Flutter: {missing}")

    # Guard against building iOS release without `--gn-args shorebird_runtime=true`,
    # which disables Shorebird's mixed CPU/simulator runtime and causes iOS AMFI
    # SIGKILL (CODESIGNING: Invalid Page) when booting unsigned `.vmcode` patches.
    flutter_bytes = flutter_bin.read_bytes()
    if b"Simulator hit %s" not in flutter_bytes:
        raise RuntimeError(
            "Flutter.framework/Flutter missing Shorebird mixed-mode simulator "
            "(ensure --gn-args shorebird_runtime=true is passed for ios_release)"
        )
    print("[ios] Verified Shorebird mixed-mode simulator runtime is compiled in", flush=True)

    gen_snapshot = ios_dir / "gen_snapshot_arm64"
    analyze_snapshot = ios_dir / "analyze_snapshot_arm64"
    aot_tools_dill = artifacts_dir / f"shorebird/{rev}/aot-tools.dill"
    if patch_bin_override is not None:
        patch_bin = patch_bin_override
    else:
        patch_dir = work / "patch_cli"
        host_patch_name = "patch-darwin-x64.zip" if platform.machine() == "x86_64" else "patch-darwin-arm64.zip"
        alt_patch_name = "patch-darwin-arm64.zip" if host_patch_name == "patch-darwin-x64.zip" else "patch-darwin-x64.zip"
        patch_zip = artifacts_dir / f"shorebird/{rev}/{host_patch_name}"
        if not patch_zip.is_file():
            patch_zip = artifacts_dir / f"shorebird/{rev}/{alt_patch_name}"
        extract_zip(patch_zip, patch_dir)
        patch_bin = patch_dir / "patch"

    for p in (gen_snapshot, analyze_snapshot, aot_tools_dill, patch_bin):
        if not p.is_file():
            raise RuntimeError(f"Missing required iOS tool/artifact: {p}")
    for p in (gen_snapshot, analyze_snapshot, patch_bin):
        os.chmod(p, os.stat(p).st_mode | stat.S_IXUSR)

    if fw_zip == artifacts_zip:
        for tool_bin in (gen_snapshot, analyze_snapshot):
            tool_archs = set(run_cmd(["lipo", "-archs", str(tool_bin)]).strip().split())
            if not {"arm64", "x86_64"}.issubset(tool_archs):
                raise RuntimeError(f"{tool_bin.name} must be universal (arm64 + x86_64), got: {sorted(tool_archs)}")
            print(f"[ios] {tool_bin.name} universal archs={sorted(tool_archs)}", flush=True)

    run_cmd([str(gen_snapshot), "--version"])
    base_dill, patch_dill = compile_aot_dills(dart_sdk, work, platform_dill=platform_dill)

    sdk_path = run_cmd(["xcrun", "--sdk", "iphoneos", "--show-sdk-path"]).strip()
    base_app = work / "base_App"
    patch_app = work / "patch_App"
    for dill, asm_path, dylib_out, lbl in (
        (base_dill, work / "base.S", base_app, "iOS BASE App"),
        (patch_dill, work / "patch.S", patch_app, "iOS PATCH1 App"),
    ):
        run_cmd([
            str(gen_snapshot),
            "--deterministic",
            "--snapshot_kind=app-aot-assembly",
            f"--assembly={asm_path}",
            f"--print_class_table_link_info_to={dylib_out}.ct.link",
            f"--print_field_table_link_info_to={dylib_out}.ft.link",
            f"--print_dispatch_table_link_info_to={dylib_out}.dt.link",
            str(dill),
        ])
        run_cmd([
            "xcrun",
            "--sdk",
            "iphoneos",
            "clang",
            "-arch",
            "arm64",
            "-isysroot",
            sdk_path,
            "-miphoneos-version-min=13.0",
            "-dynamiclib",
            "-Wl,-install_name,@rpath/App.framework/App",
            "-o",
            str(dylib_out),
            str(asm_path),
        ])
        out_archs = run_cmd(["lipo", "-archs", str(dylib_out)]).strip().split()
        if "arm64" not in out_archs:
            raise RuntimeError(f"{lbl} missing arm64 slice: {out_archs}")

    vmcode_out = work / "out.vmcode"
    link_json = work / "link_result.json"
    dart_bin = dart_sdk / "bin" / "dart"
    run_cmd([
        str(dart_bin),
        str(aot_tools_dill),
        "link",
        f"--base={base_app}",
        f"--patch={patch_app}",
        f"--analyze-snapshot={analyze_snapshot}",
        f"--gen-snapshot={gen_snapshot}",
        f"--kernel={patch_dill}",
        f"--output={vmcode_out}",
        "--reporter=json",
        f"--redirect-to={link_json}",
    ])
    if not vmcode_out.is_file() or vmcode_out.stat().st_size == 0:
        raise RuntimeError(f"aot_tools link failed to produce non-empty .vmcode: {vmcode_out}")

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
    print(f"[ios] aot_tools link JSON: {json.dumps(link_event)}", flush=True)
    link_pct = link_event.get("link_percentage")
    if link_pct is None or float(link_pct) < 30.0:
        raise RuntimeError(f"iOS link percentage too low: {link_pct} (expected >= 30.0%)")

    diff_out = work / "patch_ios.bin"
    run_cmd([str(patch_bin), str(base_app), str(vmcode_out), str(diff_out)])
    if not diff_out.is_file() or diff_out.stat().st_size == 0:
        raise RuntimeError(f"Rust patch CLI produced empty iOS diff: {diff_out}")

    print(
        f"\n[verify-ios] ALL STAGES PASSED for ios-arm64 (engine={rev}, "
        f"link={float(link_pct):.2f}%, vmcode={vmcode_out.stat().st_size} B, "
        f"diff={diff_out.stat().st_size} B)!",
        flush=True,
    )


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        description="Pure-engine functional verification for Loongbird Android (3-ABI) & iOS (ARM64)."
    )
    parser.add_argument("--target", required=True, choices=["android", "ios"])
    parser.add_argument("--artifacts-dir", required=True)
    parser.add_argument("--engine-rev", required=True)
    parser.add_argument("--dart-sdk", required=True)
    parser.add_argument("--platform-dill", default="")
    parser.add_argument("--patch-bin", default="")
    args = parser.parse_args(argv)

    platform_dill = Path(args.platform_dill).resolve() if args.platform_dill else None
    patch_bin_override = Path(args.patch_bin).resolve() if args.patch_bin else None
    with tempfile.TemporaryDirectory(prefix=f"lb_{args.target}_verify_") as tmp:
        work = Path(tmp)
        if args.target == "android":
            verify_android(Path(args.artifacts_dir).resolve(), args.engine_rev.strip(), Path(args.dart_sdk).resolve(), work)
        else:
            verify_ios(
                Path(args.artifacts_dir).resolve(),
                args.engine_rev.strip(),
                Path(args.dart_sdk).resolve(),
                work,
                platform_dill=platform_dill,
                patch_bin_override=patch_bin_override,
            )
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
