# Loongbird Desktop & Cross-Host Engine CI (Phase D2)

Automated GitHub Actions build and **pure-engine functional verification** for **Linux x64 / ARM64** and **Windows x64 / ARM64** (complementing macOS-built iOS, Android, and macOS artifacts from Phase D1).

Engine verification runs completely standalone inside `loongbird_flutter` — **zero dependency on `loongbird` CLI or external self-hosted gateways**.

## Artifacts Produced per Engine Revision (`bin/internal/engine.version`)

### Linux x64 (`ubuntu-22.04`)
| Shard | Artifacts |
| --- | --- |
| `linux-host-release` | `flutter_infra_release/flutter/$engine/dart-sdk-linux-x64.zip`, `flutter_infra_release/flutter/$engine/linux-x64-release/linux-x64-flutter-gtk.zip`, `shorebird/$engine/patch-linux-x64.zip` |
| `linux-host-debug` *(optional, off by default)* | `flutter_infra_release/flutter/$engine/linux-x64/artifacts.zip` |
| `linux-android-gen-snapshot` (`arm64`, `arm`, `x64`) | `flutter_infra_release/flutter/$engine/android-{arm64,arm,x64}-release/linux-x64.zip` |

### Windows x64 (`windows-2022`)
| Shard | Artifacts |
| --- | --- |
| `windows-host-release` | `flutter_infra_release/flutter/$engine/dart-sdk-windows-x64.zip`, `flutter_infra_release/flutter/$engine/windows-x64-release/windows-x64-flutter.zip`, `shorebird/$engine/patch-windows-x64.zip` |
| `windows-host-debug` *(optional, off by default)* | `flutter_infra_release/flutter/$engine/windows-x64/artifacts.zip` |
| `windows-android-gen-snapshot` (`arm64`, `arm`, `x64`) | `flutter_infra_release/flutter/$engine/android-{arm64,arm,x64}-release/windows-x64.zip` |

### Linux ARM64 (`ubuntu-24.04-arm`, native)
| Shard | Artifacts |
| --- | --- |
| `linux-arm64-host-release` | `flutter_infra_release/flutter/$engine/dart-sdk-linux-arm64.zip`, `flutter_infra_release/flutter/$engine/linux-arm64-release/linux-arm64-flutter-gtk.zip`, `shorebird/$engine/patch-linux-arm64.zip` |
| `linux-arm64-host-debug` *(optional, off by default)* | `flutter_infra_release/flutter/$engine/linux-arm64/artifacts.zip` |

### Windows ARM64 (`windows-11-arm`, native)
| Shard | Artifacts |
| --- | --- |
| `windows-arm64-host-release` | `flutter_infra_release/flutter/$engine/dart-sdk-windows-arm64.zip`, `flutter_infra_release/flutter/$engine/windows-arm64-release/windows-arm64-flutter.zip`, `shorebird/$engine/patch-windows-arm64.zip` |
| `windows-arm64-host-debug` *(optional, off by default)* | `flutter_infra_release/flutter/$engine/windows-arm64/artifacts.zip` |

> **Policy (`host_debug` off by default)**: Routine self-hosted engine builds and hot-updates do **not** need `host_debug` (`artifacts.zip`). Release bundles already include the updater-enabled engine and product `gen_snapshot`; untouched host tools 302-fallback to upstream Flutter 3.44.9. Enable `build_host_debug: true` only for air-gapped deployments without upstream 302 fallback or incompatible Dart ABI changes.
>
> ARM64 host shards mirror what Google publishes for `linux_arm_host_engine` / `windows_arm_host_engine`. Google does **not** publish `android-*-release/{linux,windows}-arm64.zip`, so this pipeline does not either: building Android apps on ARM64 hosts still needs an x64 host `gen_snapshot`.

## Pure-Engine Functional Verification (`verify_engine.py`)

`verify-{linux,windows}` and `verify-{linux,windows}-arm64` execute 4 stages against the staged GHA artifacts (`--arch arm64` selects the ARM64 variants and additionally asserts an `aarch64` `patch` binary, native AArch64 `gen_snapshot` output, and `arch=aarch64` patch events):

1. **Dart SDK**: Zip integrity, null SDK hash (`0000000000`), `devtools` & `dartdoc` presence, `dart --version`, `dartvm` JIT, `dart compile exe` native AOT, and `dart compile aot-snapshot` + `dartaotruntime`.
2. **Host Debug Tools & Android 3-ABI `gen_snapshot`**: `flutter_tester` / `impellerc` / `icudtl.dat`, `frontend_server_aot.dart.snapshot` kernel compilation, and real Android `arm64`/`arm`/`x64` AOT ELF generation with ELF `e_machine` validation (`EM_AARCH64=183`, `EM_ARM=40`, `EM_X86_64=62`).
3. **Rust `patch` Binary Diff CLI**: Synthetic binary diff generation.
4. **Full Flutter Desktop Release + 3-Run Live RSA-2048 Strict Hot-Update**:
   - Local in-process Artifact Proxy (`127.0.0.1`) serves our built zips and 302-redirects untouched upstream assets directly to `storage.googleapis.com`.
   - Local in-process Mock Updater Server (`127.0.0.1`) implements `/api/v1/patches/check`, `/patches/1.bin`, and `/api/v1/patches/events`.
   - Compiles BASE + PATCH1 Release desktop apps, generates a real binary diff with our Rust `patch`, signs Patch 1 SHA-256 with RSA-2048 (`patch_verification: strict`), and runs 3 consecutive launches verifying download → RSA verify → inflate → cold boot into Patch 1 (6/6 stress tests) → stable re-boot with zero rollback.

## Required / Optional GitHub Repository Secrets (`cyjaysong/loongbird_flutter`)

1. `LOONGBIRD_GITHUB_TOKEN`: GitHub PAT with `Contents: Read` on `CyJaySong/loongbird_dart_sdk` and `Contents: Write` + `Pull requests: Write` on `CyJaySong/loongbird` (used for all GitHub repository requests; use `LOONGBIRD_GITCODE_TOKEN` if accessing GitCode repositories).
2. `LOONGBIRD_API_TOKEN` *(optional, publish only)*: Loongbird Engine Artifact Gateway Bearer token (`sb_api_...`), only used when `upload_to_gateway=true` or `skip_existing_builds=true`.

> CI 默认**不访问真实网关**：构建分片产出 GitHub Actions Artifacts，验证分片从 Actions Artifacts 取料，并用进程内本地 artifact proxy（127.0.0.1）与本地 mock updater server 完成 5 轮热更验证。真实网关只在显式 `upload_to_gateway=true` 时参与发布（`skip_existing_builds` 同理，默认 `false`）。

## Triggering

In GitHub → `Actions` → **Loongbird Desktop & Cross-Host CI (Linux & Windows)** → **Run workflow**:
- `platforms`: `all` | `linux` | `windows` | `arm64` | `linux-arm64` | `windows-arm64`
- `verify_only`: `true` to skip all build shards and run pure-engine verification directly on the latest GHA artifacts; `false` to build + verify
- `build_host_debug`: `false` *(default; set `true` only when offline/no-302 fallback requires self-built `artifacts.zip`)*
- `run_verify`: `true`
- `upload_to_gateway`: `false` (or `true` to also push artifacts to gateway)
