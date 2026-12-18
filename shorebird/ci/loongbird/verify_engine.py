#!/usr/bin/env python3
"""Pure-engine functional verification for Loongbird Linux x64 & Windows x64 builds.

Verifies every engine deliverable produced by `loongbird_flutter` with ZERO
dependency on the Loongbird CLI or external self-hosted gateway:

  Stage 1 — Dart SDK (`dart-sdk-<os>-x64.zip`):
    * Zip integrity, null SDK hash (`0000000000`), `devtools` & `dartdoc` presence
    * `dart --version` (3.12.2)
    * JIT execution (`dartvm`)
    * `dart compile exe` + native AOT executable run
    * `dart compile aot-snapshot` + `dartaotruntime` run

  Stage 2 — Host Debug Tools & Android 3-ABI Cross-Arch `gen_snapshot`:
    * `<os>-x64/artifacts.zip` (`gen_snapshot`, `flutter_tester`, `impellerc`, `icudtl.dat`)
    * Compile AOT kernel `.dill` with our `frontend_server_aot.dart.snapshot`
    * Compile real ARM64 / ARM32 / X64 AOT ELF libraries using all 3 Android
      `android-{arm64,arm,x64}-release/<os>-x64.zip` `gen_snapshot` binaries and
      verify ELF magic + exact `e_machine` (`EM_AARCH64=183`, `EM_ARM=40`, `EM_X86_64=62`)

  Stage 3 — Rust `patch` Binary Diff CLI (`patch-<os>-x64.zip`):
    * Synthetic 64 KiB binary diff generation

  Stage 4 — Full Flutter Desktop Release Build + 5-Run Live RSA-2048 Strict Hot-Update:
    * Local in-process Artifact Proxy on `127.0.0.1` serves our built zips locally
      and 302-redirects untouched upstream assets (fonts, sky_engine, etc.) directly
      to `https://storage.googleapis.com` for the upstream Flutter 3.44.9 commit
    * Local in-process Mock Updater Server on `127.0.0.1` speaks the exact
      Shorebird Rust updater protocol (`/api/v1/patches/check`, `/patches/1.bin`,
      `/api/v1/patches/events`)
    * Builds a real Flutter desktop Release app (BASE) + patched Release (PATCH1)
    * Generates real binary diff with our Rust `patch` tool and signs the
      uncompressed Patch 1 SHA-256 with a fresh RSA-2048 key (`patch_verification: strict`)
    * Executes 5 consecutive launches of the compiled Release desktop binary:
        Run 1: Boots BASE, runs 6/6 Dart stress tests, checks/downloads/verifies
               RSA signature, inflates Patch 1, promotes for next boot
        Run 2: Cold boots directly into Patch 1 (strict boot-time RSA re-verify),
               verifies `marker=PATCH1`, `patch=1`, 6/6 stress tests pass, `upToDate`
        Run 3: Cold re-boots again — confirms Patch 1 stays active with zero rollback
        Run 4: Offers Patch 2 signed with the wrong key; the update must be refused
               (behavioural proof that RSA verification is enforced, not just wired)
        Run 5: Confirms the refused Update left Patch 1 running untouched
"""

from __future__ import annotations

import argparse
import base64
import bisect
import gzip
import hashlib
import http.server
import json
import os
import posixpath
import secrets
import shutil
import socketserver
import stat
import struct
import subprocess
import sys
import tempfile
import threading
import time
import zipfile
from pathlib import Path

UPSTREAM_FLUTTER_3449_REV = "5a2a6a42cce67f965cf540fcecf616faca624aa1"
UPSTREAM_STORAGE_URL = "https://storage.googleapis.com"

SMOKE_DART = r'''import 'dart:async';
import 'dart:convert';
import 'dart:isolate';
import 'dart:typed_data';

Future<void> main() async {
  var sum = 0;
  for (var i = 1; i <= 200; i++) {
    sum += i;
  }
  final isoVal = await Isolate.run(() => 42 * 2);
  var caught = 'none';
  try {
    throw FormatException('expected');
  } on FormatException {
    caught = 'caught';
  }
  final arr = Int64List.fromList(<int>[sum, isoVal]);
  final decoded = jsonDecode(jsonEncode({'sum': arr[0], 'iso': arr[1]})) as Map;
  final re = RegExp(r'^(\d+):(\d+)$');
  final m = re.firstMatch('${decoded['sum']}:${decoded['iso']}');
  if (m == null) {
    throw StateError('regex failed');
  }
  print('SMOKE_OK:${m.group(1)}:${m.group(2)}:$caught');
}
'''

MAIN_DART = r'''import 'dart:async';
import 'dart:convert';
import 'dart:ffi' as ffi;
import 'dart:io';
import 'dart:isolate';
import 'package:flutter/material.dart';
import 'patch_workload.dart';

final class _UpdateResult extends ffi.Struct {
  @ffi.Int32()
  external int status;

  external ffi.Pointer<ffi.Uint8> message;
}

typedef _PatchNumNative = ffi.UintPtr Function();
typedef _PatchNumDart = int Function();
typedef _CheckNative = ffi.Bool Function(ffi.Pointer<ffi.Uint8>);
typedef _CheckDart = bool Function(ffi.Pointer<ffi.Uint8>);
typedef _UpdateNative = ffi.Pointer<_UpdateResult> Function(ffi.Pointer<ffi.Uint8>);
typedef _UpdateDart = ffi.Pointer<_UpdateResult> Function(ffi.Pointer<ffi.Uint8>);
typedef _FreeNative = ffi.Void Function(ffi.Pointer<_UpdateResult>);
typedef _FreeDart = void Function(ffi.Pointer<_UpdateResult>);
typedef _VoidNative = ffi.Void Function();
typedef _VoidDart = void Function();

@pragma('vm:never-inline')
void _loongbirdTriggerDartUncaught() {
  throw StateError('loongbird-verify-uncaught-$workloadMarker');
}

@pragma('vm:never-inline')
void _loongbirdInvokeHostSigsegv() {
  final fn = ffi.DynamicLibrary.executable().lookupFunction<_VoidNative, _VoidDart>(
    'loongbird_verify_trigger_host_sigsegv',
  );
  fn();
}

@pragma('vm:never-inline')
void _loongbirdInvokeHostAbort() {
  final fn = ffi.DynamicLibrary.executable().lookupFunction<_VoidNative, _VoidDart>(
    'loongbird_verify_trigger_host_abort',
  );
  fn();
}

ffi.DynamicLibrary _openEngineLib() {
  if (Platform.isWindows) {
    return ffi.DynamicLibrary.open('flutter_windows.dll');
  }
  final proc = ffi.DynamicLibrary.process();
  if (proc.providesSymbol('shorebird_current_boot_patch_number')) {
    return proc;
  }
  return ffi.DynamicLibrary.open('libflutter_linux_gtk.so');
}

String _readCString(ffi.Pointer<ffi.Uint8> ptr) {
  if (ptr == ffi.nullptr) return '';
  final bytes = <int>[];
  var offset = 0;
  while (true) {
    final b = ptr[offset];
    if (b == 0) break;
    bytes.add(b);
    offset++;
    if (offset > 8192) break;
  }
  return utf8.decode(bytes, allowMalformed: true);
}

int _currentPatchNumber() {
  final lib = _openEngineLib();
  final fn = lib.lookupFunction<_PatchNumNative, _PatchNumDart>(
    'shorebird_current_boot_patch_number',
  );
  return fn();
}

int _nextPatchNumber() {
  final lib = _openEngineLib();
  final fn = lib.lookupFunction<_PatchNumNative, _PatchNumDart>(
    'shorebird_next_boot_patch_number',
  );
  return fn();
}

bool _checkForDownloadableUpdate() {
  final lib = _openEngineLib();
  final fn = lib.lookupFunction<_CheckNative, _CheckDart>(
    'shorebird_check_for_downloadable_update',
  );
  return fn(ffi.nullptr);
}

(int, String) _runNativeUpdate() {
  final lib = _openEngineLib();
  final updateFn = lib.lookupFunction<_UpdateNative, _UpdateDart>(
    'shorebird_update_with_result',
  );
  final freeFn = lib.lookupFunction<_FreeNative, _FreeDart>(
    'shorebird_free_update_result',
  );
  final resPtr = updateFn(ffi.nullptr);
  if (resPtr == ffi.nullptr) {
    return (-1, 'null UpdateResult');
  }
  try {
    final status = resPtr.ref.status;
    final msg = _readCString(resPtr.ref.message);
    return (status, msg);
  } finally {
    freeFn(resPtr);
  }
}

void _emit(String msg) {
  // ignore: avoid_print
  print(msg);
  try {
    stdout.writeln(msg);
  } catch (_) {}
  final logPath = Platform.environment['LOONGBIRD_VERIFY_LOG'];
  if (logPath != null && logPath.isNotEmpty) {
    File(logPath).writeAsStringSync('$msg\n', mode: FileMode.append, flush: true);
  }
}

void main() {
  _emit('[ENGINE-VERIFY] BOOT marker=$workloadMarker');
  runApp(const EngineVerifyApp());
}

class EngineVerifyApp extends StatefulWidget {
  const EngineVerifyApp({super.key});

  @override
  State<EngineVerifyApp> createState() => _EngineVerifyAppState();
}

class _EngineVerifyAppState extends State<EngineVerifyApp> {
  @override
  void initState() {
    super.initState();
    WidgetsBinding.instance.addPostFrameCallback((_) => _run());
  }

  Future<void> _run() async {
    final crashMode = Platform.environment['LOONGBIRD_VERIFY_CRASH_MODE'] ?? '';
    if (crashMode.isNotEmpty) {
      await _runCrashMode(crashMode);
      return;
    }
    try {
      final current = await Isolate.run(_currentPatchNumber);
      final results = await runAllStressTests();
      final passed = results.values.where((v) => v.startsWith('PASS')).length;
      final total = results.length;
      final detail = results.entries.map((e) => '${e.key}=${e.value}').join(' | ');
      _emit(
        '[ENGINE-VERIFY] STRESS_RESULT marker=$workloadMarker '
        'available=true patch=$current '
        'passed=$passed/$total $detail',
      );

      final downloadable = await Isolate.run(_checkForDownloadableUpdate);
      _emit('[ENGINE-VERIFY] CHECK_BEFORE downloadable=$downloadable');

      if (Platform.environment['LOONGBIRD_VERIFY_DO_UPDATE'] == '1') {
        _emit('[ENGINE-VERIFY] UPDATE_START');
        final (status, msg) = await Isolate.run(_runNativeUpdate);
        _emit('[ENGINE-VERIFY] UPDATE_RESULT status=$status msg=$msg');
        var next = 0;
        for (var i = 0; i < 30; i++) {
          next = await Isolate.run(_nextPatchNumber);
          if (next > 0) break;
          await Future<void>.delayed(const Duration(milliseconds: 500));
        }
        _emit('[ENGINE-VERIFY] UPDATE_DONE nextPatch=$next');
      } else {
        await Future<void>.delayed(const Duration(seconds: 1));
      }
    } catch (e, st) {
      _emit('[ENGINE-VERIFY] FATAL err=$e\n$st');
    } finally {
      _emit('[ENGINE-VERIFY] EXITING');
      exit(0);
    }
  }

  Future<void> _runCrashMode(String mode) async {
    final current = await Isolate.run(_currentPatchNumber);
    _emit('[ENGINE-VERIFY] CRASH_MODE mode=$mode marker=$workloadMarker patch=$current');
    if (mode == 'handled') {
      runZonedGuarded(
        () {
          try {
            throw StateError('caught-in-zone-error');
          } on StateError catch (e) {
            _emit('[ENGINE-VERIFY] HANDLED_SYNC ok=$e');
          }
        },
        (error, stack) {
          _emit('[ENGINE-VERIFY] UNEXPECTED_ZONE_ERROR=$error');
        },
      );
      await Future<void>.error(FormatException('handled-future-error')).catchError(
        (Object e) {
          _emit('[ENGINE-VERIFY] HANDLED_FUTURE ok=$e');
        },
      );
      try {
        await Isolate.run(() {
          throw ArgumentError('handled-worker-error');
        });
      } on ArgumentError catch (e) {
        _emit('[ENGINE-VERIFY] HANDLED_WORKER ok=$e');
      }
      await Future<void>.delayed(const Duration(milliseconds: 500));
      _emit('[ENGINE-VERIFY] EXITING');
      exit(0);
    }
    if (mode == 'dart_uncaught') {
      Timer.run(_loongbirdTriggerDartUncaught);
      await Future<void>.delayed(const Duration(milliseconds: 900));
      _emit('[ENGINE-VERIFY] EXITING');
      exit(0);
    }
    if (mode == 'native_sigsegv') {
      await Future<void>.delayed(const Duration(milliseconds: 200));
      _loongbirdInvokeHostSigsegv();
      exit(0);
    }
    if (mode == 'native_abort') {
      await Future<void>.delayed(const Duration(milliseconds: 200));
      _loongbirdInvokeHostAbort();
      exit(0);
    }
    if (mode == 'flush') {
      // Allow launch-success event flush thread to upload any pending_crash.bin.
      await Future<void>.delayed(const Duration(milliseconds: 2500));
      _emit('[ENGINE-VERIFY] FLUSH_DONE patch=$current');
      _emit('[ENGINE-VERIFY] EXITING');
      exit(0);
    }
    _emit('[ENGINE-VERIFY] UNKNOWN_CRASH_MODE=$mode');
    exit(2);
  }

  @override
  Widget build(BuildContext context) {
    return MaterialApp(
      home: Scaffold(body: Center(child: Text(workloadMarker))),
    );
  }
}
'''

WORKLOAD_BASE = r'''const String workloadMarker = 'BASE';

Future<Map<String, String>> runAllStressTests() async {
  final results = <String, String>{};
  var acc = 0;
  for (var i = 1; i <= 100; i++) {
    acc += i * 2;
  }
  results['r1'] = acc == 10100 ? 'PASS($acc)' : 'FAIL($acc)';

  final asyncVal = await Future<int>.delayed(
    const Duration(milliseconds: 20),
    () => 42,
  );
  results['r2'] = asyncVal == 42 ? 'PASS($asyncVal)' : 'FAIL($asyncVal)';

  var caught = false;
  try {
    throw StateError('expected');
  } on StateError {
    caught = true;
  }
  results['r3'] = caught ? 'PASS' : 'FAIL';

  final list = List<int>.generate(10, (i) => i * i);
  results['r4'] = list.last == 81 ? 'PASS(${list.last})' : 'FAIL';

  final re = RegExp(r'^BASE-(\d+)$');
  final m = re.firstMatch('$workloadMarker-123');
  results['r5'] = m?.group(1) == '123' ? 'PASS' : 'FAIL';

  int fib(int n) => n <= 1 ? n : fib(n - 1) + fib(n - 2);
  final f = fib(12);
  results['r6'] = f == 144 ? 'PASS($f)' : 'FAIL($f)';
  return results;
}
'''

WORKLOAD_PATCH1 = r'''const String workloadMarker = 'PATCH1';

Future<Map<String, String>> runAllStressTests() async {
  final results = <String, String>{};
  var acc = 0;
  for (var i = 1; i <= 100; i++) {
    acc += i * 3;
  }
  results['r1'] = acc == 15150 ? 'PASS($acc)' : 'FAIL($acc)';

  final asyncVal = await Future<int>.delayed(
    const Duration(milliseconds: 20),
    () => 84,
  );
  results['r2'] = asyncVal == 84 ? 'PASS($asyncVal)' : 'FAIL($asyncVal)';

  var caught = false;
  try {
    throw StateError('patched-expected');
  } on StateError {
    caught = true;
  }
  results['r3'] = caught ? 'PASS' : 'FAIL';

  final list = List<int>.generate(10, (i) => i * i + 1);
  results['r4'] = list.last == 82 ? 'PASS(${list.last})' : 'FAIL';

  final re = RegExp(r'^PATCH1-(\d+)$');
  final m = re.firstMatch('$workloadMarker-456');
  results['r5'] = m?.group(1) == '456' ? 'PASS' : 'FAIL';

  int fib(int n) => n <= 1 ? n : fib(n - 1) + fib(n - 2);
  final f = fib(13);
  results['r6'] = f == 233 ? 'PASS($f)' : 'FAIL($f)';
  return results;
}
'''


def _safe_print(text: str) -> None:
    try:
        sys.stdout.write(text)
        sys.stdout.flush()
    except UnicodeEncodeError:
        enc = sys.stdout.encoding or "ascii"
        sys.stdout.write(text.encode(enc, errors="replace").decode(enc, errors="replace"))
        sys.stdout.flush()


def _kill_process_tree(proc: subprocess.Popen) -> None:
    if os.name == "nt":
        subprocess.run(
            ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    else:
        try:
            proc.kill()
        except OSError:
            pass


def run_cmd(
    cmd: list[str],
    *,
    cwd: Path | None = None,
    env: dict[str, str] | None = None,
    timeout: int = 600,
    check: bool = True,
    stream: bool = True,
) -> tuple[int, str]:
    _safe_print(f"$ {' '.join(cmd)}\n")
    proc = subprocess.Popen(
        cmd,
        cwd=str(cwd) if cwd else None,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
        bufsize=1,
    )
    chunks: list[str] = []

    def _reader() -> None:
        assert proc.stdout is not None
        for line in proc.stdout:
            chunks.append(line)
            if stream:
                _safe_print(line)

    t = threading.Thread(target=_reader, daemon=True)
    t.start()
    try:
        rc = proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        _safe_print(f"[verify] TIMEOUT after {timeout}s — killing PID {proc.pid}\n")
        _kill_process_tree(proc)
        t.join(timeout=5)
        raise RuntimeError(f"Command timed out ({timeout}s): {' '.join(cmd)}")
    t.join(timeout=10)
    out = "".join(chunks)
    if check and rc != 0:
        if not stream and out:
            _safe_print(out)
        raise RuntimeError(f"Command failed (rc={rc}): {' '.join(cmd)}")
    return rc, out


def extract_zip_preserving_mode(zip_path: Path, dest_dir: Path) -> None:
    dest_dir.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(zip_path, "r") as zf:
        bad = zf.testzip()
        if bad is not None:
            raise RuntimeError(f"Corrupted zip entry '{bad}' in {zip_path}")
        for info in zf.infolist():
            rel = Path(info.filename)
            if rel.is_absolute() or ".." in rel.parts:
                raise RuntimeError(f"Unsafe zip member: {info.filename}")
            target = dest_dir / rel
            if info.is_dir():
                target.mkdir(parents=True, exist_ok=True)
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            unix_mode = (info.external_attr >> 16) & 0xFFFF
            if os.name != "nt" and stat.S_ISLNK(unix_mode):
                link_target = zf.read(info).decode("utf-8")
                if target.exists() or target.is_symlink():
                    target.unlink()
                os.symlink(link_target, target)
                continue
            with zf.open(info, "r") as src, target.open("wb") as dst:
                shutil.copyfileobj(src, dst, length=1024 * 1024)
            if os.name != "nt" and (unix_mode & 0o777):
                os.chmod(target, unix_mode & 0o777)


def find_openssl() -> str:
    found = shutil.which("openssl")
    if found:
        return found
    if os.name == "nt":
        for candidate in [
            r"C:\Program Files\Git\usr\bin\openssl.exe",
            r"C:\Program Files\Git\mingw64\bin\openssl.exe",
            r"C:\msys64\usr\bin\openssl.exe",
        ]:
            if Path(candidate).is_file():
                return candidate
    raise RuntimeError("openssl binary not found in PATH or standard Git-for-Windows locations")


def generate_rsa_keypair(key_dir: Path) -> tuple[Path, str]:
    """Generate an RSA-2048 keypair and return (private_pem, pkcs1_der_pub_b64)."""
    openssl = find_openssl()
    priv_pem = key_dir / "private.pem"
    pub_pem = key_dir / "public.pem"
    pub_der = key_dir / "public_pkcs1.der"
    run_cmd([openssl, "genrsa", "-out", str(priv_pem), "2048"], stream=False)
    run_cmd([openssl, "rsa", "-in", str(priv_pem), "-pubout", "-out", str(pub_pem)], stream=False)
    run_cmd(
        [
            openssl,
            "rsa",
            "-pubin",
            "-in",
            str(pub_pem),
            "-inform",
            "PEM",
            "-RSAPublicKey_out",
            "-outform",
            "DER",
            "-out",
            str(pub_der),
        ],
        stream=False,
    )
    pub_b64 = base64.b64encode(pub_der.read_bytes()).decode("ascii")
    return priv_pem, pub_b64


def sign_sha256_hex(private_pem: Path, sha256_hex: str) -> str:
    """Sign the UTF-8 hex SHA-256 string with RSA PKCS#1 v1.5 + SHA-256."""
    openssl = find_openssl()
    proc = subprocess.run(
        [openssl, "dgst", "-sha256", "-sign", str(private_pem)],
        input=sha256_hex.encode("ascii"),
        capture_output=True,
        check=True,
    )
    return base64.b64encode(proc.stdout).decode("ascii")


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        while True:
            chunk = f.read(1024 * 1024)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


class LocalArtifactProxy:
    """Serves locally staged engine zips and 302-redirects untouched assets upstream."""

    def __init__(
        self,
        artifacts_dir: Path,
        engine_rev: str,
        upstream_rev: str,
        upstream_base_url: str,
    ) -> None:
        self.artifacts_dir = artifacts_dir.resolve()
        self.engine_rev = engine_rev
        self.upstream_rev = upstream_rev
        self.upstream_base_url = upstream_base_url.rstrip("/")
        self.local_hits: dict[str, int] = {}
        self.redirect_hits: list[str] = []
        self._lock = threading.Lock()
        self._server: socketserver.ThreadingTCPServer | None = None
        self._thread: threading.Thread | None = None

    @property
    def base_url(self) -> str:
        assert self._server is not None
        host, port = self._server.server_address
        return f"http://{host}:{port}"

    def start(self) -> None:
        proxy = self

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, fmt: str, *args) -> None:
                pass

            def _resolve(self) -> tuple[str, Path | None]:
                raw_path = self.path.split("?", 1)[0]
                norm = posixpath.normpath(raw_path).lstrip("/")
                if norm.startswith("..") or "/../" in norm:
                    return norm, None
                candidate = (proxy.artifacts_dir / norm).resolve()
                try:
                    candidate.relative_to(proxy.artifacts_dir)
                except ValueError:
                    return norm, None
                if candidate.is_file():
                    return norm, candidate
                return norm, None

            def _handle(self, send_body: bool) -> None:
                norm, local_file = self._resolve()
                if local_file is not None:
                    size = local_file.stat().st_size
                    start = 0
                    end = size - 1
                    status = 200
                    range_hdr = self.headers.get("Range")
                    if range_hdr and range_hdr.startswith("bytes="):
                        spec = range_hdr[len("bytes="):].split(",", 1)[0].strip()
                        s_str, _, e_str = spec.partition("-")
                        if s_str:
                            start = int(s_str)
                            end = int(e_str) if e_str else size - 1
                        elif e_str:
                            suffix = int(e_str)
                            start = max(0, size - suffix)
                            end = size - 1
                        if start >= size or start > end:
                            self.send_response(416)
                            self.send_header("Content-Range", f"bytes */{size}")
                            self.send_header("Content-Length", "0")
                            self.end_headers()
                            return
                        end = min(end, size - 1)
                        status = 206

                    length = end - start + 1
                    self.close_connection = True
                    self.send_response(status)
                    self.send_header("Content-Type", "application/octet-stream")
                    self.send_header("Accept-Ranges", "bytes")
                    self.send_header("Content-Length", str(length))
                    self.send_header("Connection", "close")
                    if status == 206:
                        self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
                    self.end_headers()
                    with proxy._lock:
                        proxy.local_hits[norm] = proxy.local_hits.get(norm, 0) + 1
                    _safe_print(f"[artifact-proxy] LOCAL {status} /{norm} ({length} B)\n")
                    if send_body:
                        with local_file.open("rb") as f:
                            f.seek(start)
                            remaining = length
                            while remaining > 0:
                                chunk = f.read(min(1024 * 1024, remaining))
                                if not chunk:
                                    break
                                self.wfile.write(chunk)
                                remaining -= len(chunk)
                    return

                rewritten = norm.replace(proxy.engine_rev, proxy.upstream_rev)
                target = f"{proxy.upstream_base_url}/{rewritten}"
                with proxy._lock:
                    proxy.redirect_hits.append(norm)
                _safe_print(f"[artifact-proxy] 302 /{norm} -> {target}\n")
                self.close_connection = True
                self.send_response(302)
                self.send_header("Location", target)
                self.send_header("Content-Length", "0")
                self.send_header("Connection", "close")
                self.end_headers()

            def do_GET(self) -> None:
                self._handle(send_body=True)

            def do_HEAD(self) -> None:
                self._handle(send_body=False)

        socketserver.ThreadingTCPServer.allow_reuse_address = True
        self._server = socketserver.ThreadingTCPServer(("127.0.0.1", 0), Handler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None


class MockUpdaterServer:
    """In-process Shorebird updater mock speaking /api/v1/patches/{check,events}."""

    def __init__(self, expected_app_id: str, expected_platform: str) -> None:
        self.expected_app_id = expected_app_id
        self.expected_platform = expected_platform
        self.patch_bytes: bytes | None = None
        self.patch_hash: str | None = None
        self.patch_signature: str | None = None
        self.patch_number: int = 1
        self.check_requests: list[dict] = []
        self.download_count = 0
        self.events: list[dict] = []
        self.crashes: list[dict] = []
        self._lock = threading.Lock()
        self._server: socketserver.ThreadingTCPServer | None = None
        self._thread: threading.Thread | None = None

    @property
    def base_url(self) -> str:
        assert self._server is not None
        host, port = self._server.server_address
        return f"http://{host}:{port}"

    def set_patch(
        self,
        patch_bytes: bytes,
        patch_hash: str,
        patch_signature: str,
        number: int = 1,
    ) -> None:
        with self._lock:
            self.patch_bytes = patch_bytes
            self.patch_hash = patch_hash
            self.patch_signature = patch_signature
            self.patch_number = number

    def start(self) -> None:
        mock = self

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, fmt: str, *args) -> None:
                pass

            def _send_json(self, code: int, payload: dict) -> None:
                body = json.dumps(payload).encode("utf-8")
                self.close_connection = True
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(body)

            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(length) if length > 0 else b"{}"
                payload = json.loads(raw.decode("utf-8"))
                path = self.path.split("?", 1)[0]

                if path == "/api/v1/patches/check":
                    with mock._lock:
                        mock.check_requests.append(payload)
                        patch_bytes = mock.patch_bytes
                        patch_hash = mock.patch_hash
                        patch_sig = mock.patch_signature
                        patch_number = mock.patch_number
                    cur = payload.get("current_patch_number")
                    _safe_print(
                        f"[mock-updater] POST /api/v1/patches/check "
                        f"app={payload.get('app_id')} ver={payload.get('release_version')} "
                        f"platform={payload.get('platform')} arch={payload.get('arch')} "
                        f"current_patch={cur}\n"
                    )
                    if patch_bytes is not None and (
                        cur is None or int(cur) < patch_number
                    ):
                        self._send_json(
                            200,
                            {
                                "patch_available": True,
                                "patch": {
                                    "number": patch_number,
                                    "hash": patch_hash,
                                    "download_url": (
                                        f"{mock.base_url}/patches/{patch_number}.bin"
                                    ),
                                    "hash_signature": patch_sig,
                                },
                            },
                        )
                    else:
                        self._send_json(200, {"patch_available": False})
                    return

                if path == "/api/v1/patches/events":
                    with mock._lock:
                        mock.events.append(payload)
                    _safe_print(f"[mock-updater] POST /api/v1/patches/events {payload}\n")
                    self._send_json(201, {"ok": True})
                    return

                if path == "/api/v1/patches/crashes":
                    with mock._lock:
                        mock.crashes.append(payload)
                    frames = payload.get("frames") or []
                    kinds = [f.get("image_kind") for f in frames]
                    _safe_print(
                        f"[mock-updater] POST /api/v1/patches/crashes "
                        f"patch={payload.get('patch_number')} signal={payload.get('signal')} "
                        f"exc={payload.get('exception_class_id')} frames={len(frames)} kinds={kinds[:12]}\n"
                    )
                    self._send_json(201, {"ok": True})
                    return

                self._send_json(404, {"error": f"unknown path: {path}"})

            def do_GET(self) -> None:
                path = self.path.split("?", 1)[0]
                if path.startswith("/patches/") and path.endswith(".bin"):
                    with mock._lock:
                        data = mock.patch_bytes
                        if data is not None:
                            mock.download_count += 1
                    if data is None:
                        self._send_json(404, {"error": "patch not configured"})
                        return
                    _safe_print(f"[mock-updater] GET {path} ({len(data)} B)\n")
                    self.close_connection = True
                    self.send_response(200)
                    self.send_header("Content-Type", "application/octet-stream")
                    self.send_header("Content-Length", str(len(data)))
                    self.send_header("Connection", "close")
                    self.end_headers()
                    self.wfile.write(data)
                    return
                self._send_json(404, {"error": f"unknown path: {path}"})

        socketserver.ThreadingTCPServer.allow_reuse_address = True
        self._server = socketserver.ThreadingTCPServer(("127.0.0.1", 0), Handler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None


def verify_stage1_dart_sdk(
    artifacts_dir: Path, engine_rev: str, platform: str, work: Path, arch: str = "x64"
) -> Path:
    _safe_print(f"\n=== STAGE 1: Dart SDK ({platform}-{arch}) Functional Verification ===\n")
    artifact_os = "darwin" if platform == "macos" else platform
    sdk_zip = artifacts_dir / f"flutter_infra_release/flutter/{engine_rev}/dart-sdk-{artifact_os}-{arch}.zip"
    if not sdk_zip.is_file():
        raise RuntimeError(f"Missing Dart SDK zip: {sdk_zip}")

    extract_root = work / "stage1_sdk"
    extract_zip_preserving_mode(sdk_zip, extract_root)
    sdk_dir = extract_root / "dart-sdk"
    exe = ".exe" if platform == "windows" else ""
    dart_bin = sdk_dir / "bin" / f"dart{exe}"
    dartvm_bin = sdk_dir / "bin" / f"dartvm{exe}"
    aot_bin = sdk_dir / "bin" / f"dartaotruntime{exe}"

    for p in [
        dart_bin,
        dartvm_bin,
        aot_bin,
        sdk_dir / "bin" / "resources" / "devtools",
        sdk_dir / "bin" / "resources" / "dartdoc",
    ]:
        if not p.exists():
            raise RuntimeError(f"Expected Dart SDK path missing: {p}")

    # Verify null SDK hash (`0000000000`) so Dart VM accepts upstream/patched kernel binaries.
    dartvm_bytes = dartvm_bin.read_bytes()
    null_hash_hits = dartvm_bytes.count(b"0000000000")
    if null_hash_hits == 0:
        raise RuntimeError("dartvm binary does not contain expected null SDK hash 0000000000")
    _safe_print(f"[stage1] dartvm null SDK hash hits: {null_hash_hits}\n")

    _, ver_out = run_cmd([str(dart_bin), "--version"])
    if "3.12.2" not in ver_out:
        raise RuntimeError(f"Expected Dart 3.12.2 in version output, got: {ver_out}")

    smoke_dir = work / "stage1_smoke"
    smoke_dir.mkdir(parents=True, exist_ok=True)
    smoke_dart = smoke_dir / "smoke.dart"
    smoke_dart.write_text(SMOKE_DART, encoding="utf-8")

    # 1a. JIT via dartvm
    _, jit_out = run_cmd([str(dartvm_bin), str(smoke_dart)])
    if "SMOKE_OK:20100:84:caught" not in jit_out:
        raise RuntimeError(f"JIT smoke test failed: {jit_out}")

    # 1b. AOT native executable via `dart compile exe`
    smoke_exe = smoke_dir / f"smoke_aot{exe}"
    run_cmd([str(dart_bin), "compile", "exe", str(smoke_dart), "-o", str(smoke_exe)])
    _, exe_out = run_cmd([str(smoke_exe)])
    if "SMOKE_OK:20100:84:caught" not in exe_out:
        raise RuntimeError(f"AOT exe smoke test failed: {exe_out}")

    # 1c. AOT snapshot via `dart compile aot-snapshot` + `dartaotruntime`
    smoke_aot = smoke_dir / "smoke.aot"
    run_cmd([str(dart_bin), "compile", "aot-snapshot", str(smoke_dart), "-o", str(smoke_aot)])
    _, aot_out = run_cmd([str(aot_bin), str(smoke_aot)])
    if "SMOKE_OK:20100:84:caught" not in aot_out:
        raise RuntimeError(f"dartaotruntime smoke test failed: {aot_out}")

    _safe_print("[stage1] PASS: Dart SDK JIT + AOT exe + dartaotruntime + devtools/dartdoc\n")
    return sdk_dir


def verify_stage2_tools_and_android_gen_snapshot(
    artifacts_dir: Path,
    engine_rev: str,
    platform: str,
    work: Path,
    sdk_dir: Path,
    arch: str = "x64",
    skip_android_gen_snapshot: bool = False,
) -> None:
    _safe_print(
        f"\n=== STAGE 2: Host Debug Tools ({platform}-{arch})"
        + (" & Android 3-ABI gen_snapshot" if arch == "x64" else " & Host AOT gen_snapshot")
        + " Verification ===\n"
    )
    exe = ".exe" if platform == "windows" else ""

    if platform == "macos":
        # macOS release artifacts bundle gen_snapshot_<arch> under darwin-x64-release/gen_snapshot.zip
        gs_zip = artifacts_dir / f"flutter_infra_release/flutter/{engine_rev}/darwin-x64-release/gen_snapshot.zip"
        if not gs_zip.is_file():
            raise RuntimeError(f"Missing macOS release gen_snapshot zip: {gs_zip}")
        gs_dir = work / "stage2_macos_gen_snapshot"
        extract_zip_preserving_mode(gs_zip, gs_dir)
        gs_bin = gs_dir / f"gen_snapshot_{arch}"
        if not gs_bin.is_file():
            raise RuntimeError(f"Missing gen_snapshot_{arch} in {gs_zip}")
        os.chmod(gs_bin, os.stat(gs_bin).st_mode | 0o111)
        run_cmd([str(gs_bin), "--version"])

        dill_path = work / "stage2_smoke.dill"
        smoke_dart = work / "stage1_smoke" / "smoke.dart"
        run_cmd(
            [
                str(sdk_dir / "bin" / "dartaotruntime"),
                str(sdk_dir / "bin" / "snapshots" / "frontend_server_aot.dart.snapshot"),
                f"--sdk-root={sdk_dir / 'lib' / '_internal'}",
                "--platform=vm_platform_strong.dill",
                "--target=vm",
                "--aot",
                "--tfa",
                "--no-support-mirrors",
                f"--output-dill={dill_path}",
                str(smoke_dart),
            ]
        )
        elf_out = work / f"stage2_macos_{arch}.aot"
        run_cmd(
            [
                str(gs_bin),
                "--deterministic",
                "--snapshot_kind=app-aot-elf",
                f"--elf={elf_out}",
                str(dill_path),
            ]
        )
        hdr = elf_out.read_bytes()[:20]
        expected_em = 183 if arch == "arm64" else 62
        if len(hdr) < 20 or hdr[:4] != b"\x7fELF":
            raise RuntimeError(f"macOS {arch} gen_snapshot output is not valid ELF: {elf_out}")
        e_machine = struct.unpack("<H", hdr[18:20])[0]
        if e_machine != expected_em:
            raise RuntimeError(
                f"macOS {arch} ELF e_machine mismatch: expected {expected_em}, got {e_machine}"
            )
        _safe_print(
            f"[stage2] PASS: macOS {arch} gen_snapshot_{arch} AOT ELF "
            f"({elf_out.stat().st_size} B, e_machine={e_machine})\n"
        )
        return

    # 2a. Host release gen_snapshot (always built) + optional host_debug artifacts.zip
    if platform == "linux":
        host_rel_zip = (
            artifacts_dir
            / f"flutter_infra_release/flutter/{engine_rev}/linux-{arch}-release/linux-{arch}-flutter-gtk.zip"
        )
    else:
        host_rel_zip = (
            artifacts_dir
            / f"flutter_infra_release/flutter/{engine_rev}/windows-{arch}-release/windows-{arch}-flutter.zip"
        )
    if not host_rel_zip.is_file():
        raise RuntimeError(f"Missing host release engine zip: {host_rel_zip}")
    host_rel_dir = work / "stage2_host_release"
    extract_zip_preserving_mode(host_rel_zip, host_rel_dir)
    host_gs_bin = host_rel_dir / f"gen_snapshot{exe}"
    if not host_gs_bin.is_file():
        raise RuntimeError(f"Missing release gen_snapshot{exe} in {host_rel_zip}")
    if platform != "windows":
        os.chmod(host_gs_bin, os.stat(host_gs_bin).st_mode | 0o111)
    run_cmd([str(host_gs_bin), "--version"])

    host_dbg_zip = artifacts_dir / f"flutter_infra_release/flutter/{engine_rev}/{platform}-{arch}/artifacts.zip"
    if host_dbg_zip.is_file():
        host_dbg_dir = work / "stage2_host_debug"
        extract_zip_preserving_mode(host_dbg_zip, host_dbg_dir)
        for req in [f"gen_snapshot{exe}", f"flutter_tester{exe}", f"impellerc{exe}", "icudtl.dat"]:
            if not (host_dbg_dir / req).is_file():
                raise RuntimeError(f"Missing required host debug tool '{req}' in {host_dbg_zip}")
        run_cmd([str(host_dbg_dir / f"gen_snapshot{exe}"), "--version"])
    else:
        _safe_print(
            f"[stage2] Optional {platform}-{arch}/artifacts.zip not staged "
            "(upstream 302 fallback mode).\n"
        )

    # 2b. Compile a real AOT kernel .dill with our frontend_server_aot.dart.snapshot
    dill_path = work / "stage2_smoke.dill"
    smoke_dart = work / "stage1_smoke" / "smoke.dart"
    run_cmd(
        [
            str(sdk_dir / "bin" / f"dartaotruntime{exe}"),
            str(sdk_dir / "bin" / "snapshots" / "frontend_server_aot.dart.snapshot"),
            f"--sdk-root={sdk_dir / 'lib' / '_internal'}",
            "--platform=vm_platform_strong.dill",
            "--target=vm",
            "--aot",
            "--tfa",
            "--no-support-mirrors",
            f"--output-dill={dill_path}",
            str(smoke_dart),
        ]
    )
    if not dill_path.is_file() or dill_path.stat().st_size == 0:
        raise RuntimeError("Failed to compile AOT kernel .dill for gen_snapshot check")

    if arch != "x64":
        # Upstream Flutter does not ship Android cross-arch gen_snapshot binaries
        # for Linux/Windows ARM64 hosts. Verify the native ARM64 release gen_snapshot
        # emits a valid AArch64 ELF snapshot (`EM_AARCH64=183`).
        elf_out = work / f"stage2_host_{arch}.so"
        run_cmd(
            [
                str(host_gs_bin),
                "--deterministic",
                "--snapshot_kind=app-aot-elf",
                f"--elf={elf_out}",
                str(dill_path),
            ]
        )
        hdr = elf_out.read_bytes()[:20]
        if len(hdr) < 20 or hdr[:4] != b"\x7fELF":
            raise RuntimeError(f"Host {platform}-{arch} output is not a valid ELF file: {elf_out}")
        e_machine = struct.unpack("<H", hdr[18:20])[0]
        if e_machine != 183:
            raise RuntimeError(
                f"Host {platform}-{arch} ELF e_machine mismatch: expected 183 (EM_AARCH64), got {e_machine}"
            )
        _safe_print(
            f"[stage2] PASS: Host {platform}-{arch} release gen_snapshot & AArch64 AOT ELF "
            f"({elf_out.stat().st_size} B, e_machine=183)\n"
        )
        return

    if skip_android_gen_snapshot:
        _safe_print(
            f"[stage2] Skipping Android cross-arch gen_snapshot check on {platform}-{arch} "
            "(verified by android-engine CI).\n"
        )
        return

    # 2c. Verify all 3 Android cross-arch gen_snapshots produce valid ELF with exact e_machine
    expected_machines = {
        "arm64": (183, "EM_AARCH64"),
        "arm": (40, "EM_ARM"),
        "x64": (62, "EM_X86_64"),
    }
    for abi, (expected_e_machine, machine_name) in expected_machines.items():
        gs_zip = (
            artifacts_dir
            / f"flutter_infra_release/flutter/{engine_rev}/android-{abi}-release/{platform}-x64.zip"
        )
        if not gs_zip.is_file():
            raise RuntimeError(f"Missing Android {abi} gen_snapshot zip: {gs_zip}")
        abi_dir = work / f"stage2_android_{abi}"
        extract_zip_preserving_mode(gs_zip, abi_dir)
        gs_bin = abi_dir / f"gen_snapshot{exe}"
        if not gs_bin.is_file():
            raise RuntimeError(f"Missing gen_snapshot in {gs_zip}")
        run_cmd([str(gs_bin), "--version"])

        elf_out = abi_dir / f"libapp_{abi}.so"
        run_cmd(
            [
                str(gs_bin),
                "--deterministic",
                "--snapshot_kind=app-aot-elf",
                f"--elf={elf_out}",
                str(dill_path),
            ]
        )
        hdr = elf_out.read_bytes()[:20]
        if len(hdr) < 20 or hdr[:4] != b"\x7fELF":
            raise RuntimeError(f"Android {abi} output is not a valid ELF file: {elf_out}")
        e_machine = struct.unpack("<H", hdr[18:20])[0]
        if e_machine != expected_e_machine:
            raise RuntimeError(
                f"Android {abi} ELF e_machine mismatch: expected {expected_e_machine} "
                f"({machine_name}), got {e_machine}"
            )
        _safe_print(
            f"[stage2] android-{abi} ELF OK: {elf_out.stat().st_size} B, "
            f"e_machine={e_machine} ({machine_name})\n"
        )

    _safe_print("[stage2] PASS: Host debug tools & Android arm64/arm/x64 AOT ELF compilation\n")


def verify_stage3_patch_cli(
    artifacts_dir: Path, engine_rev: str, platform: str, work: Path, arch: str = "x64"
) -> Path:
    _safe_print(f"\n=== STAGE 3: Rust `patch` ({platform}-{arch}) Binary Diff Tool Verification ===\n")
    exe = ".exe" if platform == "windows" else ""
    artifact_os = "darwin" if platform == "macos" else platform
    patch_zip = artifacts_dir / f"shorebird/{engine_rev}/patch-{artifact_os}-{arch}.zip"
    if not patch_zip.is_file():
        raise RuntimeError(f"Missing patch CLI zip: {patch_zip}")

    patch_dir = work / "stage3_patch"
    extract_zip_preserving_mode(patch_zip, patch_dir)
    patch_bin = patch_dir / f"patch{exe}"
    if not patch_bin.is_file():
        raise RuntimeError(f"Missing patch binary inside {patch_zip}")
    if os.name != "nt":
        os.chmod(patch_bin, os.stat(patch_bin).st_mode | 0o111)

    base_blob = patch_dir / "base.bin"
    new_blob = patch_dir / "new.bin"
    diff_blob = patch_dir / "diff.bin"
    raw = bytearray(os.urandom(65536))
    base_blob.write_bytes(raw)
    raw[1024:2048] = os.urandom(1024)
    new_blob.write_bytes(raw)

    run_cmd([str(patch_bin), str(base_blob), str(new_blob), str(diff_blob)])
    if not diff_blob.is_file() or diff_blob.stat().st_size == 0:
        raise RuntimeError("patch CLI produced empty diff output")
    _safe_print(f"[stage3] PASS: patch CLI produced {diff_blob.stat().st_size} B binary diff\n")
    return patch_bin


def ensure_flutter_release_ref(flutter_root: Path) -> None:
    """Ensure refs/remotes/origin/flutter_release/3.44.9 exists so flutter --version reports 3.44.9."""
    res = subprocess.run(
        ["git", "rev-parse", "--verify", "refs/remotes/origin/flutter_release/3.44.9"],
        cwd=str(flutter_root),
        capture_output=True,
        text=True,
    )
    if res.returncode == 0:
        return
    head = subprocess.check_output(
        ["git", "rev-parse", "HEAD"], cwd=str(flutter_root), text=True
    ).strip()
    subprocess.run(
        ["git", "update-ref", "refs/remotes/origin/flutter_release/3.44.9", head],
        cwd=str(flutter_root),
        check=True,
    )


def find_release_app_exe(bundle_dir: Path, platform: str) -> tuple[Path, Path]:
    if platform == "linux":
        exe = bundle_dir / "lb_engine_test"
        libapp = bundle_dir / "lib" / "libapp.so"
    elif platform == "macos":
        exe = bundle_dir / "Contents" / "MacOS" / "lb_engine_test"
        libapp = bundle_dir / "Contents" / "Frameworks" / "App.framework" / "App"
    else:
        exe = bundle_dir / "lb_engine_test.exe"
        libapp = bundle_dir / "data" / "app.so"
    if not exe.is_file():
        raise RuntimeError(f"Built executable not found: {exe}")
    if not libapp.is_file():
        raise RuntimeError(f"Built AOT library not found: {libapp}")
    return exe, libapp


def run_desktop_app(
    exe_path: Path,
    platform: str,
    run_label: str,
    log_path: Path,
    extra_env: dict[str, str],
    allow_nonzero: bool = False,
) -> str:
    if log_path.exists():
        log_path.unlink()
    env = os.environ.copy()
    env.update(extra_env)
    env["LOONGBIRD_VERIFY_LOG"] = str(log_path)

    if platform == "linux":
        env["LIBGL_ALWAYS_SOFTWARE"] = "1"
        cmd = ["xvfb-run", "-a", "-s", "-screen 0 1280x720x24", str(exe_path)]
    else:
        cmd = [str(exe_path)]

    _safe_print(f"\n--- {run_label} ---\n")
    rc, stdout_text = run_cmd(cmd, cwd=exe_path.parent, env=env, timeout=180, check=False)
    log_text = log_path.read_text(encoding="utf-8", errors="replace") if log_path.is_file() else ""
    combined = (stdout_text + "\n" + log_text).strip()
    _safe_print(f"[{run_label}] exit_code={rc}\n")
    if log_text:
        _safe_print(f"[{run_label}] app log:\n{log_text}\n")
    if not allow_nonzero and rc != 0:
        raise RuntimeError(f"{run_label} exited with rc={rc}\n{combined}")
    if allow_nonzero and rc == 0:
        raise RuntimeError(f"{run_label} unexpectedly exited with rc=0 (expected crash)\n{combined}")
    return combined


def inject_host_crash_triggers(app_dir: Path, platform: str) -> None:
    """Inject exported native crash triggers into the desktop Runner executable."""
    if platform == "linux":
        main_cc = app_dir / "linux" / "runner" / "main.cc"
        orig = main_cc.read_text(encoding="utf-8")
        snippet = (
            "\n#include <cstdlib>\n"
            "extern \"C\" __attribute__((visibility(\"default\"), noinline)) "
            "void loongbird_verify_trigger_host_sigsegv() {\n"
            "  volatile int* p = reinterpret_cast<volatile int*>(0x10);\n"
            "  *p = 0x51a7;\n"
            "}\n"
            "extern \"C\" __attribute__((visibility(\"default\"), noinline)) "
            "void loongbird_verify_trigger_host_abort() {\n"
            "  std::abort();\n"
            "}\n"
        )
        main_cc.write_text(orig + snippet, encoding="utf-8", newline="\n")
        runner_cmake = app_dir / "linux" / "runner" / "CMakeLists.txt"
        runner_cmake.write_text(
            runner_cmake.read_text(encoding="utf-8")
            + "\nset_target_properties(${BINARY_NAME} PROPERTIES ENABLE_EXPORTS ON)\n",
            encoding="utf-8",
            newline="\n",
        )
    elif platform == "macos":
        app_delegate = app_dir / "macos" / "Runner" / "AppDelegate.swift"
        orig = app_delegate.read_text(encoding="utf-8")
        snippet = (
            "\nimport Darwin\n\n"
            "@_cdecl(\"loongbird_verify_trigger_host_sigsegv\")\n"
            "@inline(never)\n"
            "public func loongbirdVerifyTriggerHostSigsegv() {\n"
            "  let ptr = UnsafeMutablePointer<Int>(bitPattern: 0x10)!\n"
            "  ptr.pointee = 0x51a7\n"
            "}\n\n"
            "@_cdecl(\"loongbird_verify_trigger_host_abort\")\n"
            "@inline(never)\n"
            "public func loongbirdVerifyTriggerHostAbort() {\n"
            "  Darwin.abort()\n"
            "}\n"
        )
        app_delegate.write_text(orig + snippet, encoding="utf-8", newline="\n")
        rel_xcconfig = app_dir / "macos" / "Runner" / "Configs" / "Release.xcconfig"
        with rel_xcconfig.open("a", encoding="utf-8", newline="\n") as f:
            f.write(
                "\nOTHER_LDFLAGS = $(inherited) "
                "-Wl,-u,_loongbird_verify_trigger_host_sigsegv "
                "-Wl,-u,_loongbird_verify_trigger_host_abort\n"
            )
    elif platform == "windows":
        main_cpp = app_dir / "windows" / "runner" / "main.cpp"
        orig = main_cpp.read_text(encoding="utf-8")
        snippet = (
            "\n#include <cstdint>\n"
            "#include <cstdlib>\n"
            "extern \"C\" __declspec(dllexport) __declspec(noinline) "
            "void loongbird_verify_trigger_host_sigsegv() {\n"
            "  SetErrorMode(SEM_FAILCRITICALERRORS | SEM_NOGPFAULTERRORBOX);\n"
            "  volatile int* p = reinterpret_cast<volatile int*>(static_cast<uintptr_t>(0x10));\n"
            "  *p = 0x51a7;\n"
            "}\n"
            "extern \"C\" __declspec(dllexport) __declspec(noinline) "
            "void loongbird_verify_trigger_host_abort() {\n"
            "  SetErrorMode(SEM_FAILCRITICALERRORS | SEM_NOGPFAULTERRORBOX);\n"
            "  _set_abort_behavior(0, _WRITE_ABORT_MSG | _CALL_REPORTFAULT);\n"
            "  std::abort();\n"
            "}\n"
        )
        main_cpp.write_text(orig + snippet, encoding="utf-8", newline="\n")
        runner_cmake = app_dir / "windows" / "runner" / "CMakeLists.txt"
        runner_cmake.write_text(
            runner_cmake.read_text(encoding="utf-8")
            + "\ntarget_link_options(${BINARY_NAME} PRIVATE /DEBUG)\n",
            encoding="utf-8",
            newline="\n",
        )


def load_sbsy_engine_lookup(sbsy_gz_path: Path):
    """Parse an SBSY v1 `.sbsy.gz` file and return a `lookup(pc_offset) -> str | None` closure."""
    raw = gzip.decompress(sbsy_gz_path.read_bytes())
    magic, version, flags, image_count, reserved, range_count, str_len = struct.unpack_from(
        "<4sHHHHII", raw, 0
    )
    if magic != b"SBSY" or version != 1 or flags != 0 or reserved != 0:
        raise RuntimeError(f"Invalid SBSY v1 header in {sbsy_gz_path}")
    str_base = 20 + image_count * 4 + range_count * 16
    str_table = raw[str_base:]

    def read_cstr(off: int) -> str:
        end = str_table.find(b"\x00", off)
        return str_table[off: len(str_table) if end < 0 else end].decode("utf-8", errors="replace")

    images = [read_cstr(struct.unpack_from("<I", raw, 20 + i * 4)[0]) for i in range(image_count)]
    if "engine" not in images:
        raise RuntimeError(f"SBSY file {sbsy_gz_path} missing 'engine' image: {images}")
    eng_idx = images.index("engine")

    starts: list[int] = []
    sizes: list[int] = []
    names: list[str] = []
    pos = 20 + image_count * 4
    for _ in range(range_count):
        img_idx, _, start, size, name_off = struct.unpack_from("<HHIII", raw, pos)
        pos += 16
        if img_idx == eng_idx:
            starts.append(start)
            sizes.append(size)
            names.append(read_cstr(name_off))

    def lookup(pc_offset: int) -> str | None:
        i = bisect.bisect_right(starts, pc_offset) - 1
        if i >= 0 and pc_offset < starts[i] + sizes[i]:
            return names[i]
        return None

    return lookup, len(starts)


def verify_stage4_desktop_hot_update(
    flutter_root: Path,
    artifacts_dir: Path,
    engine_rev: str,
    upstream_rev: str,
    upstream_storage_url: str,
    platform: str,
    work: Path,
    patch_bin: Path,
    arch: str = "x64",
) -> None:
    _safe_print(f"\n=== STAGE 4: Full Desktop ({platform}-{arch}) Release Build + 5-Run RSA-2048 Strict Hot-Update ===\n")

    ensure_flutter_release_ref(flutter_root)

    # Clear cached engine artifacts inside flutter_root so Flutter is forced to fetch
    # our freshly built Dart SDK and release engine from the local artifact proxy.
    cache_dir = flutter_root / "bin" / "cache"
    if cache_dir.exists():
        shutil.rmtree(cache_dir, ignore_errors=True)

    app_id = f"engine-verify-{platform}-{secrets.token_hex(6)}"
    proxy = LocalArtifactProxy(artifacts_dir, engine_rev, upstream_rev, upstream_storage_url)
    mock = MockUpdaterServer(expected_app_id=app_id, expected_platform=platform)
    proxy.start()
    mock.start()

    win_cache_dir: Path | None = None
    if platform == "windows" and os.environ.get("LOCALAPPDATA"):
        win_cache_dir = Path(os.environ["LOCALAPPDATA"]) / "shorebird_updater" / app_id

    try:
        flutter_exe = str(flutter_root / "bin" / ("flutter.bat" if platform == "windows" else "flutter"))
        flutter_cmd = ["cmd", "/c", flutter_exe] if platform == "windows" else [flutter_exe]
        build_env = os.environ.copy()
        build_env["FLUTTER_STORAGE_BASE_URL"] = proxy.base_url
        build_env["CI"] = "true"
        # Ensure Flutter's pub uses public pub.dev cleanly on GitHub runners.
        build_env.pop("PUB_HOSTED_URL", None)

        run_cmd([*flutter_cmd, "--version", "--suppress-analytics"], env=build_env, timeout=600)
        # `flutter --version` prints the engine hash from the informational
        # engine_stamp.json (not produced by our build), so verify the engine
        # revision the tool actually resolves via bin/cache/engine.stamp instead.
        stamp_file = flutter_root / "bin" / "cache" / "engine.stamp"
        stamp = stamp_file.read_text(encoding="utf-8").strip() if stamp_file.is_file() else ""
        if stamp != engine_rev:
            raise RuntimeError(f"Expected bin/cache/engine.stamp={engine_rev}, got '{stamp}'")
        _safe_print(f"[stage4] bin/cache/engine.stamp verified: {stamp}\n")

        artifact_os = "darwin" if platform == "macos" else platform
        dart_sdk_rel = f"flutter_infra_release/flutter/{engine_rev}/dart-sdk-{artifact_os}-{arch}.zip"
        is_rosetta_macos_x64 = False
        if platform == "macos" and arch == "x64":
            res = subprocess.run(
                ["sysctl", "-n", "hw.optional.arm64"],
                capture_output=True,
                text=True,
                check=False,
            )
            is_rosetta_macos_x64 = res.returncode == 0 and res.stdout.strip() == "1"
        if proxy.local_hits.get(dart_sdk_rel, 0) < 1:
            if is_rosetta_macos_x64:
                _safe_print(
                    "[stage4] Running macOS x64 verification under Rosetta 2 on Apple Silicon: "
                    "flutter update_dart_sdk.sh intentionally uses dart-sdk-darwin-arm64 for flutter_tools "
                    "(dart-sdk-darwin-x64 was already verified in Stage 1).\n"
                )
            else:
                raise RuntimeError(f"Flutter did NOT fetch local Dart SDK {dart_sdk_rel} from proxy!")

        # Generate fresh RSA-2048 signing keypair
        key_dir = work / "stage4_keys"
        key_dir.mkdir(parents=True, exist_ok=True)
        priv_pem, pub_b64 = generate_rsa_keypair(key_dir)
        # flutter_tools only compiles `patch_public_key` into the bundled
        # shorebird.yaml from SHOREBIRD_PUBLIC_KEY (the yaml key is dropped).
        build_env["SHOREBIRD_PUBLIC_KEY"] = pub_b64

        # Create minimal test Flutter desktop app
        app_dir = work / "lb_engine_test"
        run_cmd(
            [
                *flutter_cmd,
                "create",
                "--platforms",
                platform,
                "--project-name",
                "lb_engine_test",
                str(app_dir),
            ],
            env=build_env,
            timeout=300,
        )

        # Write shorebird.yaml (strict RSA verification + crash reporting + local mock server)
        (app_dir / "shorebird.yaml").write_text(
            f"app_id: {app_id}\n"
            f"base_url: {mock.base_url}\n"
            f"auto_update: false\n"
            f"crash_reporting: true\n"
            f"patch_public_key: {pub_b64}\n"
            f"patch_verification: strict\n",
            encoding="utf-8",
            newline="\n",
        )

        # Write minimal pubspec.yaml (zero external pub.dev dependencies)
        (app_dir / "pubspec.yaml").write_text(
            "name: lb_engine_test\n"
            "description: Loongbird pure-engine hot-update verification app.\n"
            "publish_to: 'none'\n"
            "version: 1.0.0+1\n"
            "environment:\n"
            "  sdk: '>=3.10.0 <4.0.0'\n"
            "dependencies:\n"
            "  flutter:\n"
            "    sdk: flutter\n"
            "flutter:\n"
            "  uses-material-design: false\n"
            "  assets:\n"
            "    - shorebird.yaml\n",
            encoding="utf-8",
            newline="\n",
        )

        (app_dir / "lib" / "main.dart").write_text(MAIN_DART, encoding="utf-8", newline="\n")
        (app_dir / "lib" / "patch_workload.dart").write_text(WORKLOAD_BASE, encoding="utf-8", newline="\n")
        inject_host_crash_triggers(app_dir, platform)

        if platform == "macos":
            # Disable App Sandbox, allow loopback HTTP, and allow unsigned executable memory
            # so Shorebird's non-linker ELF AOT patch loader can map patched code on macOS.
            entitlements = (
                '<?xml version="1.0" encoding="UTF-8"?>\n'
                '<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" '
                '"http://www.apple.com/DTDs/PropertyList-1.0.dtd">\n'
                '<plist version="1.0">\n'
                '<dict>\n'
                '\t<key>com.apple.security.app-sandbox</key>\n'
                '\t<false/>\n'
                '\t<key>com.apple.security.network.client</key>\n'
                '\t<true/>\n'
                '\t<key>com.apple.security.cs.allow-unsigned-executable-memory</key>\n'
                '\t<true/>\n'
                '</dict>\n'
                '</plist>\n'
            )
            (app_dir / "macos" / "Runner" / "Release.entitlements").write_text(
                entitlements, encoding="utf-8", newline="\n"
            )
            xc_arch = "arm64" if arch == "arm64" else "x86_64"
            excluded_arch = "x86_64" if arch == "arm64" else "arm64"
            rel_xcconfig = app_dir / "macos" / "Runner" / "Configs" / "Release.xcconfig"
            with rel_xcconfig.open("a", encoding="utf-8", newline="\n") as f:
                f.write(
                    f"\nARCHS = {xc_arch}\n"
                    f"EXCLUDED_ARCHS = {excluded_arch}\n"
                    f"ONLY_ACTIVE_ARCH = NO\n"
                )

        run_cmd([*flutter_cmd, "pub", "get"], cwd=app_dir, env=build_env, timeout=300)

        # Build BASE Release
        run_cmd(
            [*flutter_cmd, "build", platform, "--release"],
            cwd=app_dir,
            env=build_env,
            timeout=600,
        )

        # Confirm our freshly built desktop release engine zip was fetched from the local proxy!
        if platform == "linux":
            rel_engine_key = f"flutter_infra_release/flutter/{engine_rev}/linux-{arch}-release/linux-{arch}-flutter-gtk.zip"
            bundle_src = app_dir / "build" / "linux" / arch / "release" / "bundle"
        elif platform == "macos":
            rel_engine_key = f"flutter_infra_release/flutter/{engine_rev}/darwin-x64-release/framework.zip"
            bundle_src = app_dir / "build" / "macos" / "Build" / "Products" / "Release" / "lb_engine_test.app"
        else:
            rel_engine_key = f"flutter_infra_release/flutter/{engine_rev}/windows-{arch}-release/windows-{arch}-flutter.zip"
            bundle_src = app_dir / "build" / "windows" / arch / "runner" / "Release"

        if proxy.local_hits.get(rel_engine_key, 0) < 1:
            raise RuntimeError(
                f"Flutter build did NOT fetch local release engine {rel_engine_key} from proxy! "
                f"Local hits: {proxy.local_hits}"
            )

        release_bundle = work / "release_bundle"
        shutil.copytree(bundle_src, release_bundle, symlinks=(platform == "macos"))
        release_exe, base_libapp = find_release_app_exe(release_bundle, platform)
        _safe_print(f"[stage4] Base release bundle saved: {release_exe} (base AOT={base_libapp.stat().st_size} B)\n")

        # Build PATCH 1 Release
        (app_dir / "lib" / "patch_workload.dart").write_text(WORKLOAD_PATCH1, encoding="utf-8", newline="\n")
        run_cmd(
            [*flutter_cmd, "build", platform, "--release"],
            cwd=app_dir,
            env=build_env,
            timeout=600,
        )
        if platform == "macos":
            # macOS uses non-linker ELF AOT patches (matching MacosPatcher): compile
            # the freshly built app.dill into a native-arch ELF snapshot with gen_snapshot_<arch>.
            dills = sorted(
                (app_dir / ".dart_tool" / "flutter_build").rglob("app.dill"),
                key=lambda p: p.stat().st_mtime,
                reverse=True,
            )
            if not dills:
                raise RuntimeError("Could not find app.dill after macOS patch release build")
            gs_bin = work / "stage2_macos_gen_snapshot" / f"gen_snapshot_{arch}"
            patch_libapp = work / f"patch1_macos_{arch}.aot"
            run_cmd(
                [
                    str(gs_bin),
                    "--deterministic",
                    "--snapshot_kind=app-aot-elf",
                    f"--elf={patch_libapp}",
                    str(dills[0]),
                ]
            )
        else:
            _, patch_libapp = find_release_app_exe(bundle_src, platform)
        patch_hash = sha256_file(patch_libapp)
        patch_sig = sign_sha256_hex(priv_pem, patch_hash)

        # Generate binary diff with our Rust `patch` tool
        patch_diff = work / "patch_1.bin"
        run_cmd([str(patch_bin), str(base_libapp), str(patch_libapp), str(patch_diff)])
        patch_bytes = patch_diff.read_bytes()
        _safe_print(
            f"[stage4] Patch 1 diff generated: {len(patch_bytes)} B "
            f"(patch AOT={patch_libapp.stat().st_size} B, sha256={patch_hash[:16]}...)\n"
        )
        mock.set_patch(patch_bytes, patch_hash, patch_sig)

        # Prepare isolated runtime environment for the 5-run desktop hot-update check
        run_env: dict[str, str] = {}
        if platform in ("linux", "macos"):
            isolated_home = work / "isolated_home"
            isolated_home.mkdir(parents=True, exist_ok=True)
            run_env["HOME"] = str(isolated_home)

        # Run 1: Boot BASE -> download Patch 1 -> verify RSA-2048 signature -> inflate -> promote
        out1 = run_desktop_app(
            release_exe,
            platform,
            "Run 1 (BASE + Download + RSA Verify + Inflate)",
            work / "run1.log",
            {**run_env, "LOONGBIRD_VERIFY_DO_UPDATE": "1"},
        )
        for token in [
            "marker=BASE",
            "available=true",
            "patch=0",
            "passed=6/6",
            "r1=PASS(10100)",
            "CHECK_BEFORE downloadable=true",
            "UPDATE_RESULT status=1",
            "UPDATE_DONE nextPatch=1",
        ]:
            if token not in out1:
                raise RuntimeError(f"Run 1 missing expected token '{token}':\n{out1}")
        # Signing must actually be enabled in the built artifact:
        # patch_public_key only reaches the bundled shorebird.yaml via
        # SHOREBIRD_PUBLIC_KEY (flutter_tools drops the yaml key). Whether the
        # signature is really enforced is proven by Run 4 below, which offers a
        # patch whose signature does not match and requires a refusal.
        if "patch_public_key: None" in out1:
            raise RuntimeError(f"Run 1 built without patch_public_key:\n{out1}")
        if "FATAL err=" in out1:
            raise RuntimeError(f"Run 1 reported error:\n{out1}")

        # Run 2: Cold boot into Patch 1 (strict boot-time RSA re-verification)
        out2 = run_desktop_app(
            release_exe,
            platform,
            "Run 2 (Cold Boot into Patch 1 — Strict Boot RSA Verify)",
            work / "run2.log",
            {**run_env, "LOONGBIRD_VERIFY_DO_UPDATE": "0"},
        )
        for token in [
            "marker=PATCH1",
            "available=true",
            "patch=1",
            "passed=6/6",
            "r1=PASS(15150)",
            "CHECK_BEFORE downloadable=false",
        ]:
            if token not in out2:
                raise RuntimeError(f"Run 2 missing expected token '{token}':\n{out2}")
        if "FATAL err=" in out2:
            raise RuntimeError(f"Run 2 reported fatal error:\n{out2}")

        # Run 3: Stable re-boot — verify Patch 1 stays active with zero rollback
        out3 = run_desktop_app(
            release_exe,
            platform,
            "Run 3 (Stable Re-Boot — Zero Rollback)",
            work / "run3.log",
            {**run_env, "LOONGBIRD_VERIFY_DO_UPDATE": "0"},
        )
        for token in [
            "marker=PATCH1",
            "available=true",
            "patch=1",
            "passed=6/6",
            "r1=PASS(15150)",
        ]:
            if token not in out3:
                raise RuntimeError(f"Run 3 missing expected token '{token}':\n{out3}")
        if "FATAL err=" in out3:
            raise RuntimeError(f"Run 3 reported fatal error:\n{out3}")

        # Run 4: a patch whose RSA signature does not match must be refused.
        # This is the behavioural proof that signature verification is really
        # enforced (a log-string assertion depends on log levels/messages).
        downloads_before_reject = mock.download_count
        bad_signature = sign_sha256_hex(priv_pem, "0" * 64)
        mock.set_patch(patch_bytes, patch_hash, bad_signature, number=2)
        out4 = run_desktop_app(
            release_exe,
            platform,
            "Run 4 (Patch 2 With Wrong Signature Must Be Refused)",
            work / "run4.log",
            {**run_env, "LOONGBIRD_VERIFY_DO_UPDATE": "1"},
        )
        for token in ["marker=PATCH1", "available=true", "patch=1", "passed=6/6"]:
            if token not in out4:
                raise RuntimeError(f"Run 4 missing expected token '{token}':\n{out4}")
        if "UPDATE_RESULT status=1" in out4:
            raise RuntimeError(
                f"Run 4 INSTALLED a patch with an invalid RSA signature:\n{out4}"
            )
        if "Patch signature could not be verified" not in out4:
            raise RuntimeError(
                f"Run 4 refused the patch for an unexpected reason:\n{out4}"
            )
        # Patch 1 is still the patch that will boot next, so the refused
        # Patch 2 must not have taken that slot.
        if "UPDATE_DONE nextPatch=1" not in out4:
            raise RuntimeError(
                f"Run 4 left a bad-signature patch queued for next boot:\n{out4}"
            )
        downloads_after_reject = mock.download_count
        _safe_print(
            f"[stage4] Run 4 rejected the bad-signature patch "
            f"(downloads_before={downloads_before_reject}, "
            f"downloads_after={downloads_after_reject})\n"
        )

        # Run 5: the refusal must not disturb the running Patch 1.
        out5 = run_desktop_app(
            release_exe,
            platform,
            "Run 5 (Still Patch 1 After Refused Update)",
            work / "run5.log",
            {**run_env, "LOONGBIRD_VERIFY_DO_UPDATE": "0"},
        )
        for token in ["marker=PATCH1", "available=true", "patch=1", "passed=6/6"]:
            if token not in out5:
                raise RuntimeError(f"Run 5 missing expected token '{token}':\n{out5}")
        if "FATAL err=" in out5:
            raise RuntimeError(f"Run 5 reported fatal error:\n{out5}")

        # Verify Mock Updater Server observed the full protocol handshake
        if len(mock.check_requests) < 2:
            raise RuntimeError(f"Expected >= 2 patch check requests, got {len(mock.check_requests)}")
        if mock.download_count < 1:
            raise RuntimeError("Mock updater server never served /patches/1.bin")
        first_req = mock.check_requests[0]
        expected_rust_arch = "aarch64" if arch == "arm64" else "x86_64"
        if (
            first_req.get("app_id") != app_id
            or first_req.get("platform") != platform
            or first_req.get("arch") != expected_rust_arch
        ):
            raise RuntimeError(
                f"Unexpected patch check payload (expected arch={expected_rust_arch}): {first_req}"
            )
        if first_req.get("release_version") != "1.0.0+1":
            raise RuntimeError(f"Unexpected release_version: {first_req}")

        _safe_print(
            f"[stage4] PASS: 5-run {platform}-{arch} desktop RSA-2048 strict hot-update verified! "
            f"(checks={len(mock.check_requests)}, downloads={mock.download_count}, "
            f"events={len(mock.events)}, local_proxy_hits={proxy.local_hits})\n"
        )

        # =====================================================================
        # STAGE 5 — Crash Reporting & 4-Image Symbolication End-to-End Check
        # =====================================================================
        _safe_print(
            f"\n=== STAGE 5: Desktop ({platform}-{arch}) Crash Reporting & 4-Image Symbolication ===\n"
        )
        if mock.crashes:
            raise RuntimeError(
                f"Expected 0 crash reports during clean Stage 4 runs, got {len(mock.crashes)}: {mock.crashes}"
            )

        engine_sbsy_path = artifacts_dir / f"shorebird/{engine_rev}/engine-symbols-{platform}-{arch}.sbsy.gz"
        if not engine_sbsy_path.is_file():
            raise RuntimeError(f"Missing staged engine SBSY for Stage 5 verification: {engine_sbsy_path}")
        engine_lookup, engine_sym_count = load_sbsy_engine_lookup(engine_sbsy_path)
        _safe_print(f"[stage5] Loaded {engine_sbsy_path.name} ({engine_sym_count} engine symbols)\n")

        def wait_for_crash(prev_count: int, label: str) -> dict:
            for _ in range(30):
                with mock._lock:
                    if len(mock.crashes) > prev_count:
                        return mock.crashes[-1]
                time.sleep(0.2)
            raise RuntimeError(
                f"[stage5] Timed out waiting for crash upload after {label} "
                f"(received={len(mock.crashes)}, expected>{prev_count})"
            )

        def assert_engine_frames_symbolicate(crash: dict, label: str) -> None:
            frames = crash.get("frames") or []
            eng_frames = [f for f in frames if f.get("image_kind") == "engine"]
            if not eng_frames:
                raise RuntimeError(f"[stage5] {label} missing 'engine' frames: {frames}")
            hits: list[str] = []
            for f in eng_frames:
                off = int(f["pc_offset"])
                sym = engine_lookup(off)
                if sym:
                    hits.append(f"{sym} (engine+0x{off:x})")
            _safe_print(
                f"[stage5] {label}: symbolicated {len(hits)}/{len(eng_frames)} engine frame(s): "
                f"{hits[:5]}\n"
            )
            if not hits:
                raise RuntimeError(
                    f"[stage5] {label}: 0/{len(eng_frames)} engine frames matched {engine_sbsy_path.name}: {eng_frames}"
                )

        # 5.1 Handled errors (runZonedGuarded + Isolate.run) must produce 0 reports.
        run_desktop_app(
            release_exe,
            platform,
            "Stage 5.1 (Patch #1 Handled Errors — Zero False Positives)",
            work / "crash_s5_1_handled.log",
            {**run_env, "LOONGBIRD_VERIFY_CRASH_MODE": "handled"},
        )
        run_desktop_app(
            release_exe,
            platform,
            "Stage 5.1b (Flush After Handled Errors)",
            work / "crash_s5_1_flush.log",
            {**run_env, "LOONGBIRD_VERIFY_CRASH_MODE": "flush"},
        )
        if mock.crashes:
            raise RuntimeError(
                f"[stage5] Handled errors produced unexpected crash report(s): {mock.crashes}"
            )

        # 5.2 Patch #1 uncaught Dart exception -> vmcode frames
        prev = len(mock.crashes)
        run_desktop_app(
            release_exe,
            platform,
            "Stage 5.2 (Patch #1 Uncaught Dart Exception)",
            work / "crash_s5_2_dart.log",
            {**run_env, "LOONGBIRD_VERIFY_CRASH_MODE": "dart_uncaught"},
        )
        run_desktop_app(
            release_exe,
            platform,
            "Stage 5.2b (Flush Patch #1 Dart Exception)",
            work / "crash_s5_2_flush.log",
            {**run_env, "LOONGBIRD_VERIFY_CRASH_MODE": "flush"},
        )
        c_patch_dart = wait_for_crash(prev, "Patch #1 Dart uncaught")
        if c_patch_dart.get("patch_number") != 1 or c_patch_dart.get("signal") is not None:
            raise RuntimeError(f"[stage5] Unexpected Patch #1 Dart crash payload: {c_patch_dart}")
        patch_dart_kinds = {f.get("image_kind") for f in (c_patch_dart.get("frames") or [])}
        if "vmcode" not in patch_dart_kinds:
            raise RuntimeError(f"[stage5] Patch #1 Dart crash missing vmcode frames: {c_patch_dart}")

        # 5.3 Patch #1 Native SIGSEGV / Access Violation -> host + vmcode + engine frames
        prev = len(mock.crashes)
        run_desktop_app(
            release_exe,
            platform,
            "Stage 5.3 (Patch #1 Native SIGSEGV / Access Violation)",
            work / "crash_s5_3_sigsegv.log",
            {**run_env, "LOONGBIRD_VERIFY_CRASH_MODE": "native_sigsegv"},
            allow_nonzero=True,
        )
        run_desktop_app(
            release_exe,
            platform,
            "Stage 5.3b (Flush Patch #1 Native SIGSEGV)",
            work / "crash_s5_3_flush.log",
            {**run_env, "LOONGBIRD_VERIFY_CRASH_MODE": "flush"},
        )
        c_patch_segv = wait_for_crash(prev, "Patch #1 Native SIGSEGV")
        if c_patch_segv.get("patch_number") != 1 or c_patch_segv.get("signal") != 11:
            raise RuntimeError(f"[stage5] Unexpected Patch #1 SIGSEGV payload: {c_patch_segv}")
        patch_segv_kinds = {f.get("image_kind") for f in (c_patch_segv.get("frames") or [])}
        missing_patch_kinds = {"host", "vmcode", "engine"} - patch_segv_kinds
        if missing_patch_kinds:
            raise RuntimeError(
                f"[stage5] Patch #1 SIGSEGV missing expected image_kinds {missing_patch_kinds}: {c_patch_segv}"
            )
        assert_engine_frames_symbolicate(c_patch_segv, "Patch #1 SIGSEGV")

        # 5.4 Patch #1 Native SIGABRT / abort()
        prev = len(mock.crashes)
        run_desktop_app(
            release_exe,
            platform,
            "Stage 5.4 (Patch #1 Native SIGABRT / abort)",
            work / "crash_s5_4_abort.log",
            {**run_env, "LOONGBIRD_VERIFY_CRASH_MODE": "native_abort"},
            allow_nonzero=True,
        )
        run_desktop_app(
            release_exe,
            platform,
            "Stage 5.4b (Flush Patch #1 Native SIGABRT)",
            work / "crash_s5_4_flush.log",
            {**run_env, "LOONGBIRD_VERIFY_CRASH_MODE": "flush"},
        )
        c_patch_abort = wait_for_crash(prev, "Patch #1 Native SIGABRT")
        if c_patch_abort.get("patch_number") != 1 or c_patch_abort.get("signal") != 6:
            raise RuntimeError(f"[stage5] Unexpected Patch #1 SIGABRT payload: {c_patch_abort}")
        if not (c_patch_abort.get("frames") or []):
            raise RuntimeError(f"[stage5] Patch #1 SIGABRT has 0 frames: {c_patch_abort}")

        # 5.5 Clean BASE state (patch_number == 0): Dart uncaught + Native SIGSEGV (host + release + engine)
        base_run_env: dict[str, str] = {}
        if platform in ("linux", "macos"):
            isolated_home_base = work / "isolated_home_base"
            isolated_home_base.mkdir(parents=True, exist_ok=True)
            base_run_env["HOME"] = str(isolated_home_base)
        elif win_cache_dir and win_cache_dir.exists():
            shutil.rmtree(win_cache_dir, ignore_errors=True)

        prev = len(mock.crashes)
        run_desktop_app(
            release_exe,
            platform,
            "Stage 5.5a (BASE Uncaught Dart Exception)",
            work / "crash_s5_5_base_dart.log",
            {**base_run_env, "LOONGBIRD_VERIFY_CRASH_MODE": "dart_uncaught"},
        )
        run_desktop_app(
            release_exe,
            platform,
            "Stage 5.5b (Flush BASE Dart Exception)",
            work / "crash_s5_5_base_dart_flush.log",
            {**base_run_env, "LOONGBIRD_VERIFY_CRASH_MODE": "flush"},
        )
        c_base_dart = wait_for_crash(prev, "BASE Dart uncaught")
        if c_base_dart.get("patch_number") != 0 or c_base_dart.get("signal") is not None:
            raise RuntimeError(f"[stage5] Unexpected BASE Dart crash payload: {c_base_dart}")
        base_dart_kinds = {f.get("image_kind") for f in (c_base_dart.get("frames") or [])}
        if "release" not in base_dart_kinds:
            raise RuntimeError(f"[stage5] BASE Dart crash missing release frames: {c_base_dart}")

        prev = len(mock.crashes)
        run_desktop_app(
            release_exe,
            platform,
            "Stage 5.6a (BASE Native SIGSEGV / Access Violation)",
            work / "crash_s5_6_base_segv.log",
            {**base_run_env, "LOONGBIRD_VERIFY_CRASH_MODE": "native_sigsegv"},
            allow_nonzero=True,
        )
        run_desktop_app(
            release_exe,
            platform,
            "Stage 5.6b (Flush BASE Native SIGSEGV)",
            work / "crash_s5_6_base_segv_flush.log",
            {**base_run_env, "LOONGBIRD_VERIFY_CRASH_MODE": "flush"},
        )
        c_base_segv = wait_for_crash(prev, "BASE Native SIGSEGV")
        if c_base_segv.get("patch_number") != 0 or c_base_segv.get("signal") != 11:
            raise RuntimeError(f"[stage5] Unexpected BASE SIGSEGV payload: {c_base_segv}")
        base_segv_kinds = {f.get("image_kind") for f in (c_base_segv.get("frames") or [])}
        missing_base_kinds = {"host", "release", "engine"} - base_segv_kinds
        if missing_base_kinds:
            raise RuntimeError(
                f"[stage5] BASE SIGSEGV missing expected image_kinds {missing_base_kinds}: {c_base_segv}"
            )
        assert_engine_frames_symbolicate(c_base_segv, "BASE SIGSEGV")

        _safe_print(
            f"[stage5] PASS: {platform}-{arch} crash reporting & 4-image symbolication verified "
            f"(5 crash reports: patch1 dart/sigsegv/abort + base dart/sigsegv; 0 false positives)!\n"
        )
    finally:
        proxy.stop()
        mock.stop()
        if win_cache_dir and win_cache_dir.exists():
            shutil.rmtree(win_cache_dir, ignore_errors=True)


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        description="Pure-engine functional verification for Loongbird Linux & Windows artifacts."
    )
    parser.add_argument("--platform", required=True, choices=["linux", "windows", "macos"])
    parser.add_argument("--arch", default="x64", choices=["x64", "arm64"])
    parser.add_argument("--artifacts-dir", required=True)
    parser.add_argument(
        "--flutter-root",
        default=str(Path(__file__).resolve().parents[3]),
        help="Path to loongbird_flutter checkout root.",
    )
    parser.add_argument("--engine-rev", default="")
    parser.add_argument("--upstream-engine-rev", default=UPSTREAM_FLUTTER_3449_REV)
    parser.add_argument("--upstream-storage-url", default=UPSTREAM_STORAGE_URL)
    parser.add_argument("--workdir", default="")
    parser.add_argument(
        "--skip-android-gen-snapshot",
        action="store_true",
        help="Skip Stage 2c Android cross-arch gen_snapshot verification.",
    )
    args = parser.parse_args(argv)

    flutter_root = Path(args.flutter_root).resolve()
    artifacts_dir = Path(args.artifacts_dir).resolve()
    engine_rev = args.engine_rev.strip() or (
        flutter_root / "bin" / "internal" / "engine.version"
    ).read_text(encoding="utf-8").strip()

    if args.workdir:
        work = Path(args.workdir).resolve()
        work.mkdir(parents=True, exist_ok=True)
        cleanup_work = False
    elif args.platform == "windows":
        work = Path(f"C:\\lb_ev_{int(time.time())}")
        work.mkdir(parents=True, exist_ok=True)
        cleanup_work = True
    else:
        work = Path(tempfile.mkdtemp(prefix="lb_engine_verify_"))
        cleanup_work = True

    _safe_print(
        f"[verify] platform={args.platform} arch={args.arch} engine_rev={engine_rev}\n"
        f"[verify] flutter_root={flutter_root}\n"
        f"[verify] artifacts_dir={artifacts_dir}\n"
        f"[verify] workdir={work}\n"
    )

    try:
        sdk_dir = verify_stage1_dart_sdk(artifacts_dir, engine_rev, args.platform, work, arch=args.arch)
        verify_stage2_tools_and_android_gen_snapshot(
            artifacts_dir,
            engine_rev,
            args.platform,
            work,
            sdk_dir,
            arch=args.arch,
            skip_android_gen_snapshot=args.skip_android_gen_snapshot,
        )
        patch_bin = verify_stage3_patch_cli(artifacts_dir, engine_rev, args.platform, work, arch=args.arch)
        verify_stage4_desktop_hot_update(
            flutter_root=flutter_root,
            artifacts_dir=artifacts_dir,
            engine_rev=engine_rev,
            upstream_rev=args.upstream_engine_rev,
            upstream_storage_url=args.upstream_storage_url,
            platform=args.platform,
            work=work,
            patch_bin=patch_bin,
            arch=args.arch,
        )
        _safe_print(
            f"\n[verify] ALL 5 STAGES PASSED for {args.platform}-{args.arch} (engine={engine_rev})!\n"
        )
        return 0
    finally:
        if cleanup_work and work.exists():
            shutil.rmtree(work, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
