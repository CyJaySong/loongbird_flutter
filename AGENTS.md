# AGENTS.md

本文件为在 `CyJaySong/loongbird_flutter` 仓库工作的编码代理提供约束与指引。

## 仓库定位与分支规范

本仓库是 Loongbird 自建引擎与热更框架仓库，基于 **Flutter 3.44.9 / Dart 3.12.2** 维护双工作分支：

- `loongbird/google/3.44.9`（默认分支，基于 Google Flutter `3.44.9`）：负责 Android / iOS / macOS / Linux / Windows 引擎与框架。
- `loongbird/ohos/3.44.9`（基于 OHOS Flutter `3.44.9`）：负责 OpenHarmony / HarmonyOS（ARM64）引擎与各宿主机工具链。

硬性边界：
- **禁止依赖 `github.com/shorebirdtech/*`**：`DEPS`、`DEPS_ohos`、`pubspec.yaml`、`Cargo.toml` 与 `.github/workflows/loongbird_*.yml` 中严禁出现对 `github.com/shorebirdtech` 的依赖（由 `loongbird_ci_lint.yml` 自动门禁校验）：
  - Dart SDK 指向 `https://github.com/CyJaySong/loongbird_dart_sdk.git`（分支 `loongbird-google-3.12.2` / `loongbird-ohos-3.12.2`）
  - Updater 指向 `https://github.com/CyJaySong/loongbird_updater.git`（分支 `main`）
  - CLI 指向 `https://github.com/CyJaySong/loongbird.git`（分支 `main`）
- **默认不构建 `host_debug`**：日常自建引擎与 CI 仅构建 `host_release` 及各目标平台 `release` 产物；未自建的 `host_debug` 制品由 Loongbird 制品网关 302 回源官方 Flutter 3.44.9 复用（仅在纯离线禁回源或 Dart AOT/Kernel ABI 不兼容上游时按需传 `build_host_debug=true`）。
- 上游通用开发规范（`CONTRIBUTING.md`、`docs/`、`.agents/skills/`）同样适用于本仓库，但面向 `flutter/flutter` 主线/发布分支的 PR / cherry-pick 技能不适用于本 fork。

## 保持与上游的最小 diff

本仓库绝大多数文件来自上游 Flutter，每修改一行上游代码都会在未来升级版本时增加合并/rebase 冲突成本：

- 优先把改动放入专有文件或目录：
  - `shorebird/ci/loongbird/`（打包、缓存清理、Release 发布与清单同步脚本）
  - `.github/workflows/loongbird_*.yml` 与 `.github/actions/{setup-engine-env,setup-build-cache,flush-sccache}/`
  - `packages/flutter_tools/lib/src/shorebird/`（`shorebird_yaml.dart`、构建追踪等）
  - `engine/src/flutter/shell/common/shorebird/`（updater 桥接、Engine HTTP / BoringSSL 回调、`build_rust_updater.{gni,py}`）
  - `engine/src/flutter/runtime/shorebird/`（`patch_cache`、`patch_mapping`）
  - `engine/src/flutter/assets/shorebird_asset_resolver.{h,cc}`（引擎级资源热更拦截器）
- 在上游文件（如 `DEPS`、`DEPS_ohos`、`assets.dart`、`run_configuration.cc`、`android_shell_holder.cc`、`FlutterPlugin.kt` 等）中加钩子同样属于上游 diff：优先以**小而增量**的方式接入（如新增调用进入 `shorebird_*` 文件），避免直接重写上游默认流程。
- 对上游文件的每处新增修改都应附带简短注释，说明这是 Loongbird/Shorebird 改动、上游原行为是什么以及为何不同，方便后续升级基线时判断是否保留。
- `DEPS`（及 OHOS 分支的 `DEPS_ohos`）覆写了 `dart_sdk_git`、`dart_sdk_revision` 与 `updater_git`、`updater_rev`；升级基线或 rebase 后务必与原分支逐行 diff 核对，防止上述 pin 被静默还原。
- `.github/workflows/` 下非 `loongbird_*.yml` 的上游工作流、`.github/dependabot.yml` 以及嵌套的 `engine/src/flutter/.github/workflows/` 均不在本 fork 启用，保持不动即可。

## 引擎与 Updater 是宿主应用的“访客”

引擎热更层与 Rust updater 运行在宿主应用进程内，与业务代码及第三方插件共存：

- 绝不独占「每个进程/应用仅有一个槽位且后写覆盖前写」的系统资源（例如 Android 的 `setProcessStateSummary`），否则会与宿主应用或其他插件互相覆盖且彼此无感知；需要此类能力的设计必须寻找替代方案或放弃该特性，并在设计文档中明确说明。
- 信号处理器与未捕获异常/崩溃处理器同样是单槽位，但业内惯例是链式调用（如崩溃上报 SDK）：必须保存原有处理器并在处理后链式调用，绝不能直接替换；我们新增的任何处理器都必须支持链式传递。

## 引擎版本钉住与依赖滚动

- `bin/internal/engine.version` 记录当前分支绑定的 40 位自建引擎 SHA；只有完成对应平台构建并发布 Release 后再更新它。
- 升级 `DEPS` / `DEPS_ohos` 中的 `dart_sdk_revision` 时：
  - 修改 `DEPS` 不会自动更新已发布的预构建引擎；在重新构建并推进 `engine.version` 前，框架侧若向 `gen_snapshot` 传入新 flag 会触发旧引擎报错（`Unrecognized flags`）。
  - 若 Dart 侧改动了 link-table 格式，需同步更新 `engine/src/flutter/shell/common/shorebird/patch_cache_unittests.cc` 中的手写 fixture。
- 引擎发布通过 `loongbird_publish_release.yml` 汇总产物到 GitHub Releases（标签 `engine-<40位SHA>`），并自动向 `CyJaySong/loongbird` 的 `main` 分支提 PR 同步 `bin/internal/engine_artifacts.json`（按需更新 `flutter.version` / `flutter.ohos.version`）。
- 一次应用发版只包含其构建所用 Flutter/engine revision 中的修复；排障与发布说明以具体 revision 为准，而非日期。

## CI 与编译缓存

- **不要动辄触发全量发布流水线**：日常验证单平台改动优先单独手动触发对应构建工作流并收敛构建范围，完整发版再走 `loongbird_release_pipeline.yml`：
  - Apple / Android：`loongbird_apple_android_ci.yml`
  - 桌面端（Linux / Windows / macOS）：`loongbird_desktop_ci.yml`
  - 鸿蒙（OHOS ARM64 及主机工具）：`loongbird_ohos_ci.yml`
- **静态门禁**：推送到 `loongbird/**` 且触及 `loongbird_*.yml`、`.github/actions/**`、`shorebird/ci/loongbird/**`、`DEPS`、`DEPS_ohos` 时会自动运行 `loongbird_ci_lint.yml`，检查 YAML 语法、Python 脚本字节编译、禁用 `github.com/shorebirdtech` 依赖及禁用旧密钥变量名。
- **sccache 缓存注意事项**：引擎构建使用 `sccache` / `ccache` 加速编译。`sccache` 无法缓存不识别的 `-Xclang` 参数（会报 `"Can't handle UnknownFlag arguments with -Xclang"` 并导致每次编译都未命中）；新增编译开关在 clang 支持时应优先写成 driver flag（例如 `engine/src/build/config/compiler/BUILD.gn` 中的 `-fno-cxx-modules`）。
- **gclient 变量作用域**：`gclient` 仅读取单个 solution 内部的 `custom_vars`，写在 `.gclient` 顶层的 `custom_vars` 会被静默忽略。

## 本地测试与格式化

- 在 Loongbird 根工作区运行 `packages/flutter_tools` 测试时，统一使用 `loongbird/bin/cache/flutter/<3.44.9-rev>/bin/cache/dart-sdk/bin/dart`（禁止使用系统或 `fvm` 的 Flutter/Dart），并先 `unset PUB_HOSTED_URL` 以免改写 `pubspec.lock`：
  ```bash
  unset PUB_HOSTED_URL
  <3.44.9-dart> test <test_files>
  ```
- 无需完整 `gclient sync` 即可检查引擎代码格式：通过 `cipd install` 安装 `DEPS` 中钉住版本的 `gn` 与 `clang`，对改动文件运行 `gn format` / `clang-format --style=file`；完整格式化检查脚本为 `engine/src/flutter/ci/format.sh`。

## Web CanvasKit 与制品回源

未自建的 Web CanvasKit 以及 `host_debug` 制品通过 Loongbird 制品网关 302 回源上游 Flutter 3.44.9 官方产物（对应 `loongbird/bin/internal/engine_artifacts.json` 中的 `upstream_engine_revision`）。该策略仅在对应产物与上游字节等价时有效；如果未来修改了 CanvasKit、`web_ui`、`skwasm` 或 Skia 渲染产物，就必须改为自建并自托管。

## 两份 `shorebird.yaml`（源文件 vs 编译产物）

- **源文件**（位于业务应用仓库中，并在 `pubspec.yaml` 中声明为 asset）：包含 `app_id`、可选的 `flavors:`（flavor 到 `app_id` 映射），以及可选的 `base_url`、`auto_update`、`patch_verification`。
- **编译产物**（打入最终安装包、由引擎与 Rust updater 实际读取）：已展开为当前激活 flavor 的扁平 `app_id`，透传已设置的 `base_url` / `auto_update` / `patch_verification`，在设置时写入 `patch_public_key`（由 `flutter build` 读取环境变量 `SHOREBIRD_PUBLIC_KEY`，作为 `ShorebirdPublicKey` define 传给 `flutter assemble` 并写入生成的 Xcode / CMake 配置；`flutter assemble` 本身不直接读取该环境变量），且**不再包含** `flavors:` 映射。构建时会以同名 `shorebird.yaml` 覆写拷贝到包内的资源文件。

引擎与 Rust updater 本身没有 flavor 概念；flavor 解析发生在构建期，位于 `packages/flutter_tools/lib/src/shorebird/shorebird_yaml.dart`（`compileShorebirdYaml` / `updateShorebirdYaml`），由 `build_system/targets/assets.dart` 在拷贝资源时结合 `kFlavor` define 调用。因此运行时拿到错误的 `app_id` 通常是构建期问题：依次排查 flavor 是否正确传入 `assemble`（iOS 上 `-dFlavor` 来自上一次 `flutter` CLI 写入的 `Flutter/Generated.xcconfig`，直接用 Xcode 构建可能读到旧值或空值）、是否命中了旧的构建缓存，以及最终安装包里 `shorebird.yaml` 的实际内容。

## 组织 PR 与提交

保持每次提交/PR 聚焦、易于评审：小改动可顺带做少量清理；改动较大时按边界拆分为无行为变化的重构、通用修复/改进与独立新特性，改进类改动优先合入，行为变更应附带对应单元测试。对上游文件的修改应限制在确有必要且带有清晰标记的最小钩子内，并在提交/PR 说明中注明后续同步上游基线的冲突成本。

## OHOS 分支附加规范

以下规则沿袭自 OHOS 上游 `flutter_flutter`：

- 修改任意 Dart 文件后，完成任务前必须对所有改动文件执行 `dart analyze --fatal-infos <files>` 与 `dart format <files>`，修复全部错误与警告。
- 向 `.agents/rules/` 新增规则文件时，须同步在 `AGENTS.md` 中补充对应章节以保持一致。
- **OHOS ArkTS 原生公共 API 删除限制**：删除仓库中已存在的 OHOS ArkTS 原生侧 `export` 符号前，必须先征得用户明确确认，严禁未经确认直接删除（仅修改已有符号实现而保持签名不变，或重组尚未提交的文件不受此限）。
