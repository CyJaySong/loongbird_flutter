#!/usr/bin/env python3
# Copyright 2024 The Shorebird Authors. All rights reserved.
# Use of this source code is governed by a MIT-style license that can be
# found in the LICENSE file.

"""Build the Rust updater library via cargo, invoked as a GN action."""

import argparse
import os
import shutil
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
      '--linux-clang-dir',
      help="Directory holding the engine's clang for Linux builds",
  )
  parser.add_argument(
      '--linux-sysroot',
      help='Sysroot of the Linux target; given with --linux-clang-dir',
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

  if args.linux_clang_dir:
    _configure_linux_env(env, args.rust_target, args.linux_clang_dir, args.linux_sysroot)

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

  # Run cargo from the updater's library crate so it reads
  # library/.cargo/config.toml (cargo looks for config from its cwd upward,
  # not from --manifest-path). On Windows that config sets
  # `-C target-feature=+crt-static`, matching the engine's static CRT (/MT);
  # cargo also passes it to build scripts as CARGO_CFG_TARGET_FEATURE, so the
  # cc crate compiles C deps with -MT automatically.
  cargo_cwd = os.path.abspath(os.path.join(args.manifest_dir, 'library'))
  _ensure_rust_target(env, cargo_cwd, args.rust_target)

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


def _ensure_rust_target(env, cargo_cwd, rust_target):
  """Install the Rust target in the toolchain active for cargo_cwd if missing.

  The updater workspace pins a toolchain in rust-toolchain.toml, which may differ
  from the host's default toolchain where CI ran `rustup target add`. Running
  rustup from cargo_cwd targets the exact toolchain cargo will use.
  """
  try:
    installed = subprocess.check_output(
        ['rustup', 'target', 'list', '--installed'],
        env=env,
        cwd=cargo_cwd,
        text=True,
    )
  except FileNotFoundError:
    return
  except subprocess.CalledProcessError:
    installed = ''

  if rust_target in {line.strip() for line in installed.splitlines()}:
    return

  print(f'Installing Rust target {rust_target} for active toolchain...', flush=True)
  result = subprocess.run(
      ['rustup', 'target', 'add', rust_target],
      env=env,
      cwd=cargo_cwd,
  )
  if result.returncode != 0:
    raise RuntimeError(
        f'rustup target add {rust_target} failed with exit code {result.returncode}'
    )


def _configure_linux_env(env, rust_target, clang_dir, sysroot):
  """Point cargo and the cc crate at the engine's clang and sysroot for Linux.

  The C dependencies (compiled by the cc crate in build scripts, e.g. aws-lc-sys
  and zstd-sys) must build against the engine's sysroot (Debian Bullseye, glibc
  2.31) so objects linked into libflutter_linux_gtk.so never reference symbols
  only present in newer host glibc (e.g. __isoc23_sscanf on Ubuntu 24.04).
  All env vars are keyed on the target triple, so host build scripts stay on
  the host compiler.
  """
  clang_dir = os.path.abspath(clang_dir)
  flags = [f'--target={rust_target}']
  if sysroot:
    flags.append(f'--sysroot={os.path.abspath(sysroot)}')
  triple = rust_target.replace('-', '_')
  env[f'CC_{triple}'] = os.path.join(clang_dir, 'clang')
  env[f'CXX_{triple}'] = os.path.join(clang_dir, 'clang++')
  env[f'AR_{triple}'] = os.path.join(clang_dir, 'llvm-ar')
  env[f'CFLAGS_{triple}'] = ' '.join(flags)
  env[f'CXXFLAGS_{triple}'] = ' '.join(flags)
  # Cargo ignores target rustflags whenever RUSTFLAGS is set, which would
  # drop the link flags below.
  env.pop('RUSTFLAGS', None)
  env.pop('CARGO_ENCODED_RUSTFLAGS', None)
  cargo_triple = triple.upper()
  env[f'CARGO_TARGET_{cargo_triple}_LINKER'] = os.path.join(clang_dir, 'clang')
  env[f'CARGO_TARGET_{cargo_triple}_RUSTFLAGS'] = ' '.join(
      f'-C link-arg={flag}' for flag in flags + ['-fuse-ld=lld']
  )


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

  # Point aws-lc-sys's CMake build at the exact ohos.toolchain.cmake inside the
  # native NDK root (derived from llvm/bin -> ../..), so aws-lc-sys does not
  # double-append `native/` when OHOS_NDK_HOME already points at native/.
  native_dir = os.path.abspath(os.path.join(llvm_bin, '..', '..'))
  toolchain_cmake = os.path.join(native_dir, 'build', 'cmake', 'ohos.toolchain.cmake')
  if os.path.exists(toolchain_cmake):
    env.setdefault(f'CMAKE_TOOLCHAIN_FILE_{triple_lower}', toolchain_cmake)
  if shutil.which('ninja'):
    env.setdefault(f'CMAKE_GENERATOR_{triple_lower}', 'Ninja')


if __name__ == '__main__':
  sys.exit(main())
