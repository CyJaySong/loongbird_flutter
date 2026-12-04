#!/usr/bin/env python3
# Copyright 2024 The Shorebird Authors. All rights reserved.
# Use of this source code is governed by a MIT-style license that can be
# found in the LICENSE file.

"""Build the Rust updater library via cargo, invoked as a GN action."""

import argparse
import os
import subprocess
import sys


def main():
  parser = argparse.ArgumentParser(description='Build the Rust updater static library.')
  parser.add_argument(
      '--rust-target', required=True, help='Rust target triple (e.g. aarch64-linux-android)'
  )
  parser.add_argument(
      '--manifest-dir', required=True, help='Directory containing the workspace Cargo.toml'
  )
  parser.add_argument(
      '--target-dir',
      required=True,
      help='Cargo target directory; should live inside the GN build output dir',
  )
  parser.add_argument('--output-lib', required=True, help='Expected output library path')
  parser.add_argument('--stamp', required=True, help='Stamp file to write on success')
  parser.add_argument('--ndk-path', help='Path to the Android NDK (required for Android targets)')
  parser.add_argument(
      '--android-api-level', type=int, help='Android API level (required for Android targets)'
  )
  parser.add_argument(
      '--ios-deployment-target',
      help='iOS deployment target (e.g. 13.0); required for *-apple-ios targets',
  )
  parser.add_argument(
      '--mac-deployment-target',
      help='macOS deployment target (e.g. 10.15); required for *-apple-darwin targets',
  )
  parser.add_argument(
      '--ohos-toolchain',
      help='Path to the OHOS LLVM toolchain directory (containing bin/aarch64-unknown-linux-ohos-clang)',
  )
  args = parser.parse_args()

  env = os.environ.copy()

  is_android = 'android' in args.rust_target
  is_apple_ios = 'apple-ios' in args.rust_target
  is_apple_darwin = 'apple-darwin' in args.rust_target
  is_msvc = 'pc-windows-msvc' in args.rust_target
  is_ohos = 'ohos' in args.rust_target

  if is_android:
    if not args.ndk_path or not args.android_api_level:
      print(
          'ERROR: --ndk-path and --android-api-level are required for '
          'Android targets.',
          file=sys.stderr
      )
      return 1
    _configure_android_env(env, args.rust_target, args.ndk_path, args.android_api_level)

  if is_apple_ios:
    if not args.ios_deployment_target:
      print(
          'ERROR: --ios-deployment-target is required for *-apple-ios targets.',
          file=sys.stderr,
      )
      return 1
    # Setting IPHONEOS_DEPLOYMENT_TARGET makes both the cc crate (compiling
    # transitive C deps like zstd-sys) and rustc's cdylib link step honor
    # the engine's iOS deployment target instead of falling back to their
    # respective defaults (host SDK for cc, target-spec default for rustc).
    env['IPHONEOS_DEPLOYMENT_TARGET'] = args.ios_deployment_target

  if is_apple_darwin:
    if not args.mac_deployment_target:
      print(
          'ERROR: --mac-deployment-target is required for *-apple-darwin targets.',
          file=sys.stderr,
      )
      return 1
    env['MACOSX_DEPLOYMENT_TARGET'] = args.mac_deployment_target

  if is_msvc:
    _configure_msvc_env(env, args.rust_target)

  if is_ohos:
    _configure_ohos_env(env, args.rust_target, args.ohos_toolchain)

  # GN passes paths relative to the build output dir (which is cwd when
  # Ninja runs the action). Resolve them to absolute paths so they work
  # regardless of cargo's working directory.
  manifest_path = os.path.abspath(os.path.join(args.manifest_dir, 'Cargo.toml'))
  target_dir = os.path.abspath(args.target_dir)
  output_lib = os.path.abspath(args.output_lib)

  cmd = [
      'cargo',
      'build',
      '--release',
      '--locked',
      '--target',
      args.rust_target,
      '--manifest-path',
      manifest_path,
      '--target-dir',
      target_dir,
      '-p',
      'updater',
  ]

  cargo_cwd = os.path.abspath(os.path.join(args.manifest_dir, 'library'))
  print(f'Running (in {cargo_cwd}): {" ".join(cmd)}', flush=True)
  result = subprocess.run(cmd, env=env, cwd=cargo_cwd)
  if result.returncode != 0:
    print(f'ERROR: cargo build failed with exit code {result.returncode}', file=sys.stderr)
    return result.returncode

  if not os.path.exists(output_lib):
    print(f'ERROR: Expected output library not found: {output_lib}', file=sys.stderr)
    return 1

  # Write stamp file to signal success to Ninja.
  with open(args.stamp, 'w') as f:
    f.write('')

  return 0


def _configure_msvc_env(env, rust_target):
  """Force the cc crate to compile transitive C deps with the static CRT.

  The engine's Windows build uses the static CRT (/MT). The updater's
  .cargo/config.toml sets `-C target-feature=+crt-static` so the rlib is
  compiled to expect static-CRT linkage. However, cargo populates
  CARGO_CFG_TARGET_FEATURE from the rustc target spec's default features,
  not from user rustflags, so +crt-static is invisible to build scripts.
  The cc crate (used by transitive *-sys deps like zstd-sys to compile
  their C sources) therefore falls back to /MD, producing .obj files
  full of __imp_* references that the engine's /MT link cannot resolve
  (e.g. __imp_clock, __imp__wassert, __imp_qsort_s).

  On aarch64-pc-windows-msvc, ring@0.17 invokes the GNU-style `clang` driver
  for its C/assembly sources, which rejects MSVC `/MT` in CFLAGS as a file
  path (`clang: error: no such file or directory: '/MT'`). Use MSVC's `_CL_`
  env var instead: `cl.exe` appends `_CL_` to the end of its command line
  (so `/MT` overrides `/MD`), while `clang` ignores `_CL_` completely.
  """
  if rust_target.startswith('aarch64-'):
    existing = env.get('_CL_', '').strip()
    env['_CL_'] = f'{existing} /MT'.strip() if existing else '/MT'
    return

  triple_env = rust_target.replace('-', '_')
  env[f'CFLAGS_{triple_env}'] = '/MT'
  env[f'CXXFLAGS_{triple_env}'] = '/MT'


def _configure_android_env(env, rust_target, ndk_path, api_level):
  """Set environment variables so cargo can cross-compile for Android."""
  # GN passes paths relative to the build output dir. Resolve to absolute
  # so that cargo and the cc crate can find the NDK tools.
  ndk_path = os.path.abspath(ndk_path)

  # Determine the host platform tag for NDK toolchain paths.
  if sys.platform.startswith('linux'):
    host_tag = 'linux-x86_64'
  elif sys.platform == 'darwin':
    host_tag = 'darwin-x86_64'
  elif sys.platform == 'win32':
    host_tag = 'windows-x86_64'
  else:
    raise RuntimeError(f'Unsupported host platform: {sys.platform}')

  toolchain_bin = os.path.join(ndk_path, 'toolchains', 'llvm', 'prebuilt', host_tag, 'bin')

  # The NDK clang binary uses a slightly different prefix for armv7.
  # Rust target: armv7-linux-androideabi
  # NDK prefix:  armv7a-linux-androideabi
  clang_prefix = rust_target
  if rust_target.startswith('armv7-'):
    clang_prefix = 'armv7a-' + rust_target[len('armv7-'):]

  clang = os.path.join(toolchain_bin, f'{clang_prefix}{api_level}-clang')
  ar = os.path.join(toolchain_bin, 'llvm-ar')

  # Cargo looks for CARGO_TARGET_<TRIPLE>_LINKER where the triple is
  # upper-cased with hyphens replaced by underscores.
  triple_env = rust_target.upper().replace('-', '_')
  env[f'CARGO_TARGET_{triple_env}_LINKER'] = clang
  env['CC'] = clang
  env['AR'] = ar


def _configure_ohos_env(env, rust_target, ohos_toolchain):
  """Set environment variables so cargo can cross-compile for OpenHarmony."""
  llvm_bin = None
  if ohos_toolchain:
    candidate = os.path.join(os.path.abspath(ohos_toolchain), 'bin')
    if os.path.exists(os.path.join(candidate, f'{rust_target}-clang')):
      llvm_bin = candidate
    else:
      # BiSheng toolchain may live under hms/native/BiSheng; fall back to
      # openharmony/native/llvm/bin next to it or via DEVECO_SDK_HOME.
      alt = os.path.abspath(
          os.path.join(ohos_toolchain, '..', '..', '..', 'openharmony', 'native', 'llvm', 'bin')
      )
      if os.path.exists(os.path.join(alt, f'{rust_target}-clang')):
        llvm_bin = alt

  if not llvm_bin:
    for var in ('OHOS_NDK_HOME', 'OHOS_SDK_HOME', 'HOS_SDK_HOME', 'DEVECO_SDK_HOME'):
      base = env.get(var)
      if not base:
        continue
      for rel in (
          os.path.join('llvm', 'bin'),
          os.path.join('native', 'llvm', 'bin'),
          os.path.join('default', 'openharmony', 'native', 'llvm', 'bin'),
      ):
        candidate = os.path.join(base, rel)
        if os.path.exists(os.path.join(candidate, f'{rust_target}-clang')):
          llvm_bin = candidate
          break
      if llvm_bin:
        break

  if not llvm_bin:
    raise RuntimeError(
        f'Could not locate OHOS LLVM toolchain bin containing {rust_target}-clang'
    )

  clang = os.path.join(llvm_bin, f'{rust_target}-clang')
  clangxx = os.path.join(llvm_bin, f'{rust_target}-clang++')
  ar = os.path.join(llvm_bin, 'llvm-ar')
  ranlib = os.path.join(llvm_bin, 'llvm-ranlib')

  triple_lower = rust_target.replace('-', '_')
  triple_upper = triple_lower.upper()
  env[f'CC_{triple_lower}'] = clang
  env[f'CXX_{triple_lower}'] = clangxx
  env[f'AR_{triple_lower}'] = ar
  env[f'RANLIB_{triple_lower}'] = ranlib
  env[f'CARGO_TARGET_{triple_upper}_LINKER'] = clang

  # If the active rustup toolchain lacks the OHOS std target (e.g. a pinned
  # directory override), fall back to `stable` when `stable` has it installed.
  try:
    installed = subprocess.check_output(
        ['rustup', 'target', 'list', '--installed'], env=env, text=True
    )
    if rust_target not in installed.splitlines():
      stable_installed = subprocess.check_output(
          ['rustup', 'target', 'list', '--toolchain', 'stable', '--installed'],
          env=env,
          text=True,
      )
      if rust_target in stable_installed.splitlines():
        env['RUSTUP_TOOLCHAIN'] = 'stable'
  except Exception:
    pass


if __name__ == '__main__':
  sys.exit(main())
