// Copyright 2013 The Flutter Authors. All rights reserved.
// Use of this source code is governed by a BSD-style license that can be
// found in the LICENSE file.

#ifndef FLUTTER_SHELL_COMMON_SHOREBIRD_UPDATER_H_
#define FLUTTER_SHELL_COMMON_SHOREBIRD_UPDATER_H_

#include <atomic>
#include <cstddef>
#include <cstdint>
#include <memory>
#include <mutex>
#include <optional>
#include <string>
#include <string_view>
#include <vector>

namespace flutter {
namespace shorebird {

inline constexpr uint8_t kCrashImageRelease = 1;
inline constexpr uint8_t kCrashImageVmcode = 2;
inline constexpr uint8_t kCrashImageEngine = 3;
inline constexpr size_t kMaxCrashFrames = 64;

/// Frames read from `Dart_GetStackTracePcOffsets` per crash. Frames in no
/// image (VM stubs, deferred units) are dropped, so this reads more than
/// `kMaxCrashFrames` to fill the report. It is a bound, not a guarantee: a
/// stack with more such frames than that near the top reports fewer.
inline constexpr size_t kMaxRawCrashFrames = 4 * kMaxCrashFrames;
static_assert(kMaxRawCrashFrames > kMaxCrashFrames);
static_assert(kMaxCrashFrames <=
              UINT8_MAX);  // SelectCrashFrames returns a uint8_t.

/// `Dart_StackFrameImage` values, mirrored here so the selection below can be
/// tested without the Dart VM. dart_vm_initializer.cc asserts they match.
inline constexpr uint8_t kDartFrameImageIsolate = 1;
inline constexpr uint8_t kDartFrameImageBase = 2;

/// Picks the frames a Dart crash report carries from the `raw_count` frames
/// `Dart_GetStackTracePcOffsets` returned, keeping their order: drops frames
/// in no image and stops once `kMaxCrashFrames` are kept. Base frames are the
/// release; isolate frames are the patch when one is booted, else the
/// release. Writes up to `kMaxCrashFrames` entries to `out_kinds` and
/// `out_offsets` and returns how many.
uint8_t SelectCrashFrames(const uint8_t* raw_images,
                          const uint64_t* raw_offsets,
                          size_t raw_count,
                          bool patch_booted,
                          uint8_t* out_kinds,
                          uint64_t* out_offsets);

/// Extracts up to `kMaxCrashFrames` virtual PC offsets from a Dart
/// non-symbolic stack trace (`#NN ... virt <hex>`).
std::vector<uint64_t> ParseVirtPcOffsets(std::string_view stack_trace);

/// File callbacks for iOS patch loading.
/// Mirrors the FileCallbacks struct from the Rust updater.
struct FileCallbacks {
  void* (*open)(void);
  uintptr_t (*read)(void* file_handle, uint8_t* buffer, uintptr_t count);
  int64_t (*seek)(void* file_handle, int64_t offset, int32_t whence);
  void (*close)(void* file_handle);
};

/// Configuration for initializing the Shorebird updater.
struct AppConfig {
  /// Version string for this release (e.g., "1.0.0+1").
  std::string release_version;

  /// Paths to the original AOT libraries (libapp.so on Android, App.framework
  /// on iOS).
  std::vector<std::string> original_libapp_paths;

  /// Directory for persistent updater state (survives app updates).
  std::string app_storage_dir;

  /// Directory for cached artifacts (cleared on app updates).
  std::string code_cache_dir;

  /// Callbacks for iOS patch file access (can be null callbacks on Android).
  FileCallbacks file_callbacks;

  /// YAML configuration from shorebird.yaml.
  std::string yaml_config;
};

/// Abstract interface for the Shorebird updater.
///
/// This abstraction allows for:
/// 1. Mocking in tests without requiring the real Rust library
/// 2. Future migration from Rust to C++ implementation
/// 3. Test instrumentation (call counting, logging)
///
/// ## Launch lifecycle (start/success/failure)
///
/// The Rust updater uses a start/success/failure protocol to detect crashes:
/// - `ReportLaunchStart` copies `next_boot` → `current_boot` in the Rust
///   state. If the app crashes before `ReportLaunchSuccess`, the updater
///   assumes the patch caused the crash and rolls back on the next launch.
///
/// These calls are guarded to execute at most once per process because:
/// 1. The Rust updater is a process-global singleton — calling
///    `report_launch_start` multiple times would repeatedly copy `next_boot`
///    → `current_boot`, which could promote a newly-downloaded (but not yet
///    booted) patch to "current" even though the running engine loaded the
///    old snapshot.
/// 2. In add-to-app, multiple FlutterEngines may be created and destroyed
///    within a single process. Each engine creation resolves snapshots and
///    constructs a Shell, but we must only report launch start/success once
///    — for the first engine that actually boots. Without this guard, a
///    background update that completes between engine creations would get
///    promoted to "current" by the second engine's `ReportLaunchStart`,
///    even though that engine is still running the old snapshot.
///
/// Tests can call `ResetLaunchStateForTesting()` to re-enable the guards.
class Updater {
 public:
  virtual ~Updater() = default;

  /// Initialize the updater with configuration.
  /// @param config Configuration containing release version, paths, and
  /// callbacks
  /// @return true if initialization succeeded
  bool Init(const AppConfig& config);

  /// Whether Init() has succeeded in this process.
  static bool IsInitialized();

  /// Validate the next boot patch. If invalid, falls back to last good state.
  virtual void ValidateNextBootPatch() = 0;

  /// Get the path to the patch that will boot on next run.
  /// @return Path to patch, or empty string if no patch available
  virtual std::string NextBootPatchPath() = 0;

  /// Get the directory containing the next boot patch's assets
  /// (`patches/<N>/assets` containing `manifest.json` and `files/`),
  /// or empty string if the next boot patch has no asset overlay.
  virtual std::string NextBootPatchAssetsDir() = 0;

  // Boot lifecycle methods — guarded to run at most once per process.
  // Callers may call these freely; subsequent calls after the first are
  // silently ignored.
  void ReportLaunchStart();
  void ReportLaunchSuccess();
  void ReportLaunchFailure();

  // Update checking
  virtual bool ShouldAutoUpdate() = 0;
  virtual void StartUpdateThread() = 0;

  /// Notify the updater that iOS protected data became available after unlock.
  virtual void ProtectedDataAvailable() {}

  /// Returns the patch number booted by this launch, or 0 for the base release.
  virtual uintptr_t CurrentBootPatchNumber() { return 0; }

  /// Whether crash reporting is enabled for this app (`crash_reporting: true`).
  virtual bool IsCrashReportingEnabled() { return false; }

  /// Records a crash report (`SBCR v1`) in the updater for next-launch upload.
  virtual void ReportCrash(int32_t exception_class_id,
                           uint8_t signal,
                           uint8_t frame_count,
                           const uint8_t* image_kinds,
                           const uint64_t* pc_offsets) {}

  /// Registers an AOT ELF snapshot loaded via `Dart_LoadELF` so native crash
  /// stack unwinding can classify `release`/`vmcode` frames on Windows, Linux,
  /// and macOS patches.
  virtual void RegisterAotImage(const std::string& elf_path,
                                const uint8_t* isolate_instructions) {}

  // Singleton access
  static Updater& Instance();

  // Test support - allows injecting a mock implementation
  static void SetInstanceForTesting(std::unique_ptr<Updater> instance);
  static void ResetInstanceForTesting();

  /// Resets the once-per-process launch guards so tests can verify
  /// start/success/failure calls on fresh Updater instances.
  static void ResetLaunchStateForTesting();

 protected:
  Updater() = default;

  // Subclass hooks — called by the public guarded methods above.
  virtual bool DoInit(const AppConfig& config) = 0;
  virtual void DoReportLaunchStart() = 0;
  virtual void DoReportLaunchSuccess() = 0;
  virtual void DoReportLaunchFailure() = 0;

 private:
  static std::unique_ptr<Updater> instance_;
  static std::mutex instance_mutex_;

  // Once-per-process guards for launch lifecycle.
  static std::atomic<bool> launch_started_;
  static std::atomic<bool> launch_completed_;
  static std::atomic<bool> initialized_;
};

/// No-op implementation for unsupported platforms.
/// All methods are safe to call but do nothing.
class NoOpUpdater : public Updater {
 public:
  NoOpUpdater() = default;
  ~NoOpUpdater() override = default;

  bool DoInit(const AppConfig& config) override { return true; }
  void ValidateNextBootPatch() override {}
  std::string NextBootPatchPath() override { return ""; }
  std::string NextBootPatchAssetsDir() override { return ""; }
  void DoReportLaunchStart() override {}
  void DoReportLaunchSuccess() override {}
  void DoReportLaunchFailure() override {}
  bool ShouldAutoUpdate() override { return false; }
  void StartUpdateThread() override {}
};

#if SHOREBIRD_PLATFORM_SUPPORTED
/// Production implementation that wraps the Rust updater C API.
/// Only available on supported platforms (Android, iOS, macOS, Windows, Linux).
class RealUpdater : public Updater {
 public:
  RealUpdater() = default;
  ~RealUpdater() override = default;

  bool DoInit(const AppConfig& config) override;
  void ValidateNextBootPatch() override;
  std::string NextBootPatchPath() override;
  std::string NextBootPatchAssetsDir() override;
  void DoReportLaunchStart() override;
  void DoReportLaunchSuccess() override;
  void DoReportLaunchFailure() override;
  bool ShouldAutoUpdate() override;
  void StartUpdateThread() override;
  void ProtectedDataAvailable() override;
  uintptr_t CurrentBootPatchNumber() override;
  bool IsCrashReportingEnabled() override;
  void ReportCrash(int32_t exception_class_id,
                   uint8_t signal,
                   uint8_t frame_count,
                   const uint8_t* image_kinds,
                   const uint64_t* pc_offsets) override;
  void RegisterAotImage(const std::string& elf_path,
                        const uint8_t* isolate_instructions) override;
};
#endif  // SHOREBIRD_PLATFORM_SUPPORTED

/// Recorded crash report captured by MockUpdater in unit tests.
struct CrashReport {
  int32_t exception_class_id = 0;
  uint8_t signal = 0;
  std::vector<uint8_t> image_kinds;
  std::vector<uint64_t> pc_offsets;
};

/// Mock implementation for testing.
/// Tracks call counts and can be queried to verify behavior.
class MockUpdater : public Updater {
 public:
  MockUpdater() = default;
  ~MockUpdater() override = default;

  bool DoInit(const AppConfig& config) override;
  void ValidateNextBootPatch() override;
  std::string NextBootPatchPath() override;
  std::string NextBootPatchAssetsDir() override;
  void DoReportLaunchStart() override;
  void DoReportLaunchSuccess() override;
  void DoReportLaunchFailure() override;
  bool ShouldAutoUpdate() override;
  void StartUpdateThread() override;
  uintptr_t CurrentBootPatchNumber() override;
  bool IsCrashReportingEnabled() override;
  void ReportCrash(int32_t exception_class_id,
                   uint8_t signal,
                   uint8_t frame_count,
                   const uint8_t* image_kinds,
                   const uint64_t* pc_offsets) override;
  void RegisterAotImage(const std::string& elf_path,
                        const uint8_t* isolate_instructions) override;

  // Test accessors
  int init_count() const { return init_count_; }
  int validate_count() const { return validate_count_; }
  int launch_start_count() const { return launch_start_count_; }
  int launch_success_count() const { return launch_success_count_; }
  int launch_failure_count() const { return launch_failure_count_; }
  int start_update_thread_count() const { return start_update_thread_count_; }
  const std::vector<std::string>& call_log() const { return call_log_; }
  const std::vector<CrashReport>& crash_reports() const {
    return crash_reports_;
  }

  // Last init parameters (for verification)
  const std::string& last_release_version() const {
    return last_release_version_;
  }
  const std::string& last_yaml_config() const { return last_yaml_config_; }

  // Test configuration
  void set_init_result(bool value) { init_result_ = value; }
  void set_should_auto_update(bool value) { should_auto_update_ = value; }
  void set_current_boot_patch_number(uintptr_t patch_number) {
    current_boot_patch_number_ = patch_number;
  }
  void set_crash_reporting_enabled(bool enabled) {
    crash_reporting_enabled_ = enabled;
  }
  void set_next_boot_patch_path(const std::string& path) {
    next_boot_patch_path_ = path;
  }
  void set_next_boot_patch_assets_dir(const std::string& dir) {
    next_boot_patch_assets_dir_ = dir;
  }

  // Reset all counters and logs
  void Reset();

 private:
  int init_count_ = 0;
  int validate_count_ = 0;
  int launch_start_count_ = 0;
  int launch_success_count_ = 0;
  int launch_failure_count_ = 0;
  int start_update_thread_count_ = 0;
  bool init_result_ = true;
  bool should_auto_update_ = false;
  uintptr_t current_boot_patch_number_ = 0;
  bool crash_reporting_enabled_ = false;
  std::string next_boot_patch_path_;
  std::string next_boot_patch_assets_dir_;
  std::string last_release_version_;
  std::string last_yaml_config_;
  std::vector<CrashReport> crash_reports_;
  std::vector<std::string> call_log_;
};

}  // namespace shorebird
}  // namespace flutter

#endif  // FLUTTER_SHELL_COMMON_SHOREBIRD_UPDATER_H_
