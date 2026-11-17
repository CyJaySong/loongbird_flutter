# Flutter 3.44.9+ohos-1.0.0 Release Notes

> **Version Status**: release<br/>
> **Release Date**: 2026-11-13<br/>
> **Flutter Upstream Baseline**: [![Flutter Version](https://img-transfer.gitcode.com?p=https%3A%2F%2Fimg.shields.io%2Fbadge%2FFlutter-3.44.9-blue.svg%3Flogo%3Dflutter&projectId=CPF-Flutter&pageUrl=https%3A%2F%2Fgitcode.com%2FCPF-Flutter)](https://github.com/flutter/flutter/commit/6b182d2c7585eba26d4edce0f97630effd256c33)

---

## Version Overview

This version is the Flutter OpenHarmony platform 1.0.0 Release, based on Flutter 3.44.9. Building on 1.0.0-beta, it merges additional stability and security fixes and continues to improve OpenHarmony platform capabilities, providing platform channels, external textures, cloud SDKs and other features. It adds capabilities including ccache engine builds, engine flags via module.json5 metadata, display corner radii, multi-window host restructuring, content-sized tooltip/popup windows with native placement, dynamic DPI overflow strategies, and overlay-only HCPP a11y registration, and improves full-pipeline logging for GPU resource recycling.

## Version Compatibility

| Item | Version | Notes |
| --- | --- | --- |
| Flutter SDK | [3.44.9+ohos-1.0.0](https://gitcode.com/CPF-Flutter/flutter_flutter/tree/3.44.9+ohos-1.0.0) | The version number uses the `+ohos` build metadata format |
| DevEco Studio | DevEco Studio 26.0.0 Release | Development tool (IDE), [Download](https://developer.huawei.com/consumer/en/download/deveco-studio) |
| Command Line Tools | Command Line Tools 26.0.0 Release | Development toolset, [Download](https://developer.huawei.com/consumer/en/download/command-line-tools-for-hmos) |
| Minimum Engine Build SDK | 26.0.0 | Set the `DEVECO_SDK_HOME` environment variable to point to the SDK path |
| Minimum App Compile SDK | 26.0.0 | Configure in [build-profile.json5](https://developer.huawei.com/consumer/en/doc/doccenter-deveco-studio/ide-hvigor-build-profile-app#section45865492619): "compileSdkVersion": "26.0.0" |
| Minimum App Runtime SDK | 5.0.5(17) | Configure in [build-profile.json5](https://developer.huawei.com/consumer/en/doc/doccenter-deveco-studio/ide-hvigor-build-profile-app#section45865492619): "compatibleSdkVersion": "5.0.5(17)" |

## Major Changes

### Added

- feat(Window): move popup/tooltip placement to native and support popup repositioning
- feat: add --use-ccache option to ohos.py to enable ccache engine builds
- feat(HCPP): adopt overlay-only a11y registration and inject wrapper-blocked touch to engine
- feat(Windowing): size tooltip/popup windows to their content
- feat(Windowing): restructure multi-window hosts per archetype
- feat(flex_overflow): dynamic DPI overflow strategy with testing API and unit tests
- feat(Embedding): support engine flags via module.json5 metadata
- feat(Viewport): add display corner radii support on OHOS; force alpha to one for opaque RGBX_8888 buffers
- feat(ohos): add full-pipeline logging instrumentation for GPU resource recycling

### Changed

- [3.44]change(Template): update the oh flutter icons
- [3.44]change(Template): upgrade the OHOS template targetSdkVersion to 26.0.0 and unify compatibleSdkVersion to 5.0.5(17)
- [3.44]standardize multi-window napi code; slim down the multi-window C++ layer and rectify napi failure paths
- fix: refactor multi-window anchored-host autonomy & adapt to window specifications
- fix: Refactor input method pre-input display

### Fixed

- Fix mouse click not working on non-topmost platform views in multi-platformview scenarios
- fix(OhosValidator): implement validateImpl only and keep base timing wrapper
- fix(OhosDevices): only parse valid hdc target lines as devices
- fix(Embedding): catch promise rejections, annotate @throws and fix null delegate crash
- fix(Embedding): reply exactly once on system channel method calls
- fix(Napi): check napi create failures before invoking JS
- [3.44]fix(Impeller): convert texture color space for wide-gamut rendering
- fix(ohos): restore rendering after surface teardown and recreation; invalidate pending GPU reclaim restores when surface is destroyed
- fix: send preferred locales to Flutter; attach system region to preferred locales that lack one; drop empty preferred-locale fallback
- [3.44]fix(Widgets): expose dismissible ModalBarrier semantics on OHOS
- fix(Embedding): apply system font weight scale on cold start
- fix: restrict windowing embedder to Impeller Vulkan and adapt UTs
- fix: honor embedded GIF loop count on OHOS
- fix: SystemMouseCursors on OHOS
- fix: add missing space after --unuse-bisheng and stop swallowing gn failures
- fix(FlutterView): use window effective density for viewport dpr updates
- [3.44](PlatformView): set width/height zeroing in hidePlatformViewHybrid
- fix cursor selection range issue
- [3.44]fix(PlatformView): keep pv geometry when hiding to fix inappwebview scroll at zero opacity
- [3.44]fix(PlatformView): move affine transform to a separate channel message
- fix(ohos): map custom hvigor build modes to standard flutter modes
- fix: decode negative BigInt in standard message codecs
- fix(ohos): restore plugin state after ability recreation
- fix: physicalTouchSlop missing dpr conversion, touchSlop dropped to 1.4
- [3.44]fix(Texture): implement SurfaceTextureEntry.release() via unregisterTexture
- fix(Channel): send fallback error envelope when result decode fails; deliver error envelope when dart handler throws
- fix: unregister preview callbacks
- fix(safearea): correct safe area padding for edgeToEdge and freeform window exit
- fix: pass --route parameter to hdc aa start via --ps route Want parameter
- fix: standardize tooltip/popup window disposal on deactivate & fix slide flicker and resize issues
- fix(hcpp): [3.44]Fix the HCPP switch to enable correct texture z-order sequencing
- fix(memory_leak): Fix some memory leakage issues related to HarmonyOS adaptation
- fix(Accessibility): expose OHOS semantics to UiTest
- Fix PlatformView touch/mouse/axis coordinate space errors and left-click offset on windowed HarmonyOS PC
- fix: Adapt the DevEco signature configuration to the new version
- Solve the problem of abnormal coordinate distribution for platformview click events under dynamic dpi
- [3.44]fix StandardMessageCodec.writeValueInternal bypassing subclass overrides, which caused serialization failures
- fix: Fix the total frame count issue during sliding frame drops
- [3.44]fix jscrash when recursive data is passed through channels
- Make postInputEventWithStrategy fall back to postInputEvent on failure
- Update FlutterPage.ets to remove the flutterView assertion and avoid a crash
- fix(ohos): bundle NativeAssetsManifest.json into flutter_assets to align with android
- fix(input): fix keyboardHeightChangeCallback not being invoked when the input method pops up because FlutterView#onWindowCreated is not called in multi-engine scenarios
- fix(PlatformView): [3.44]rename viewId to ohosHcppViewId to avoid subclass name conflicts

### Security

- fix: add eMudhra intermediate CA certificates to BoringSSL blocklist

## Changelog

- [CHANGELOG_OHOS.md](../CHANGELOG_OHOS.md#version20261113)

## Enabling Documentation

- [Documentation](https://gitcode.com/CPF-Flutter/flutter_samples/blob/master/docs/ohos/README.en.md)
