#!/usr/bin/env python3
"""Headless source contracts for release-critical coordinator invariants."""

from __future__ import annotations

from pathlib import Path
import json
import re


ROOT = Path(__file__).resolve().parents[1]
TOOLS = ROOT / "tools"


def source(name: str) -> str:
    return (TOOLS / name).read_text(encoding="utf-8")


def test_cat_firmware_contract_and_relay_free_packaging() -> None:
    contract = json.loads(source("kotletka_coordinator_firmware.json"))
    assert contract["abi"] == "0x00010310"
    assert contract["managed_personalities"] == ["CAT"]
    assert contract["source_cat_contract_version"] == "1.4.0"
    assert "Valve VR Radio" in contract["cat_products"]
    core = source("watchman_coordinator2_core.py")
    bridge = source("watchman_coordinator2_native_bridge.py")
    frontend = source("kotletka_coordinator_direct2d.cpp")
    for retired in ("start_auto_bridges", "set_shadow_target", "clear_shadow_target"):
        assert retired not in core and retired not in bridge
    for retired in ("SET_ROLE", "SET_TARGET", "CLEAR_TARGET", "Role::Dog"):
        assert retired not in bridge and retired not in frontend
    build = source("build_coordinator_native_backend.ps1")
    for module in ("watchman_unified_bridge", "watchman_diversity", "watchman_injector"):
        assert f"--exclude-module {module}" in build
    release = source("build_kotletka_coordinator_release.ps1")
    assert "test_coordinator_native_offscreen.ps1" in release
    assert "watchman_unified\\version.json" not in release


def test_terminal_backend_events_are_never_evicted() -> None:
    backend = source("kotletka_coordinator_backend.cpp")
    publish = backend[
        backend.index("void PublishEvent") : backend.index(
            "static bool ParseChannels", backend.index("void PublishEvent")
        )
    ]
    assert "events.pop_front()" not in publish
    assert 'queued.kind == L"TRACKER"' not in publish
    assert "versioned snapshots" in publish


def test_release_uses_only_its_sibling_backend() -> None:
    backend = source("kotletka_coordinator_backend.cpp")
    bridge = source("watchman_coordinator2_native_bridge.py")
    release = source("build_kotletka_coordinator_release.ps1")
    frontend = source("kotletka_coordinator_direct2d.cpp")
    native_build = source("build_coordinator_direct2d.ps1")
    assert "allowDevelopmentFallback" in backend
    assert "#if !defined(KOTLETKA_RELEASE_BUILD)" in backend
    assert "workingDirectory = siblingBackendDirectory" in backend
    assert 'L"\\\\backend"' in backend
    assert 'L"\\\\KotletkaCoordinatorBackend.exe"' in backend
    assert "--kotletka-coordinator-child" in backend
    assert 'INTERNAL_CHILD_ARGUMENT = "--kotletka-coordinator-child"' in bridge
    assert "GetFileType" in bridge
    assert "FILE_TYPE_PIPE" in bridge
    assert "if not _is_internal_child_launch():" in bridge
    assert '"backend\\KotletkaCoordinatorBackend.exe"' in release
    assert 'L"--dev-backend"' in frontend
    assert "#if defined(KOTLETKA_ENABLE_TEST_HOOKS)" in frontend
    assert '"/DKOTLETKA_RELEASE_BUILD=1"' in native_build
    assert "Development-only marker was linked into release frontend" in release
    assert "wcsstr(commandLine" not in frontend
    assert "ApplicationDirectory()" in frontend
    assert "DevelopmentWorkspaceDirectory()" in frontend


def test_diagnostics_are_explicit_and_propagated_to_the_private_backend() -> None:
    backend = source("kotletka_coordinator_backend.cpp")
    bridge = source("watchman_coordinator2_native_bridge.py")
    frontend = source("kotletka_coordinator_direct2d.cpp")
    assert 'HasProcessArgument(arguments, L"--diagnostics")' in frontend
    assert "if (state.diagnosticsEnabled)" in frontend
    assert 'commandLine += L" --diagnostics"' in backend
    assert 'DIAGNOSTICS_ARGUMENT = "--diagnostics"' in bridge
    assert "if diagnostics_enabled:" in bridge
    assert "audit = CoordinatorAuditLog(" in bridge
    assert "Coordinator2Core(\n            audit=audit," in bridge


def test_release_compiles_out_private_ui_test_messages() -> None:
    frontend = source("kotletka_coordinator_direct2d.cpp")
    build = source("build_coordinator_direct2d.ps1")
    assert "#if defined(KOTLETKA_ENABLE_TEST_HOOKS)" in frontend
    assert "if (-not $WithPackagedBackend)" in build
    assert '"/DKOTLETKA_ENABLE_TEST_HOOKS=1"' in build


def test_pending_command_watchdog_restarts_before_unlocking() -> None:
    frontend = source("kotletka_coordinator_direct2d.cpp")
    assert "PendingBeginTimeoutMilliseconds" in frontend
    assert "PendingTerminalTimeoutMilliseconds" in frontend
    assert "backend.command.watchdog_timeout" in frontend
    assert "state.pending.actions.clear()" in frontend
    assert "state.backend.Stop()" in frontend
    assert "state.backend.Start(" in frontend


def test_backend_process_tree_and_pipe_shutdown_are_bounded() -> None:
    backend = source("kotletka_coordinator_backend.cpp")
    assert "PROC_THREAD_ATTRIBUTE_HANDLE_LIST" in backend
    assert "JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE" in backend
    assert "CREATE_SUSPENDED" in backend
    assert "AssignProcessToJobObject" in backend
    assert "TerminateJobObject" in backend
    stop = backend[backend.index("void BackendClient::Stop") :]
    assert "CancelSynchronousIo(implementation_->reader.native_handle())" in stop
    assert "CancelSynchronousIo(implementation_->errorReader.native_handle())" in stop
    assert stop.index("JoinNoThrow(implementation_->reader)") < stop.index(
        "CloseHandle(implementation_->outputRead)"
    )
    assert "JoinNoThrow(implementation_->writer)" in stop
    assert "catch (...)" in stop
    assert "ReaderMain(HANDLE pipe)" in backend
    assert "WriterMain(HANDLE pipe)" in backend


def test_pairing_terminal_is_independent_of_removed_relay_stack() -> None:
    bridge = source("watchman_coordinator2_native_bridge.py")
    assert "self.pairing_sessions.pop(uid, None)" in bridge
    assert "self.core.stop_pairing(uid)" in bridge
    assert "def _require_no_active_pairing" in bridge
    assert '"PARTIAL_FAILURE"' in bridge
    assert "_restore_dogs" not in bridge


def test_monitor_stall_retires_and_restarts_the_backend() -> None:
    bridge = source("watchman_coordinator2_native_bridge.py")
    frontend = source("kotletka_coordinator_direct2d.cpp")
    assert '"MONITOR_STALLED"' in bridge
    assert '"FATAL",\n                    "MONITOR",' in bridge
    assert "self.stopping.set()" in bridge
    assert 'event.errorCode == L"MONITOR_STALLED"' in frontend
    assert "state.backend.Stop()" in frontend
    assert "state.backend.Start(" in frontend
    assert "ReserveAutomaticMonitorRestart()" in frontend
    assert "MaximumMonitorRestartsPerWindow = 2" in frontend
    assert 'L"restart_limited"' in frontend
    assert 'L"automatic_restart_succeeded"' in frontend
    assert "SuppressBackendError" in frontend


def test_recoverable_failures_are_logged_but_not_presented() -> None:
    bridge = source("watchman_coordinator2_native_bridge.py")
    frontend = source("kotletka_coordinator_direct2d.cpp")
    assert "def _exclude_command_time_from_monitor_stall" in bridge
    assert '"native.monitor.command_wait_excluded"' in bridge
    assert 'L"operation_scoped_recoverable_failure"' in frontend
    assert 'L"control_should_be_blocked"' in frontend
    assert "An unrecovered process failure breaks every control" in frontend
    assert "TrackerValueAnimationDurationSeconds" in frontend
    assert "ChannelValueAnimationDurationSeconds" in frontend
    assert "StatusValueAnimationDurationSeconds" in frontend
    assert "SyncValueAnimationDurationSeconds" in frontend
    assert "DrawRssiValue" in frontend
    assert "TrackerConnectionAnimationActive" in frontend
    assert "LiveValueAnimationsActive" in frontend


def test_backend_stderr_is_bounded_and_never_floods_ui_events() -> None:
    backend = source("kotletka_coordinator_backend.cpp")
    stderr_reader = backend[
        backend.index("void ErrorReaderMain") : backend.index(
            "void WriterMain", backend.index("void ErrorReaderMain")
        )
    ]
    assert "MaximumStderrTailCharacters" in backend
    assert "stderrTail" in stderr_reader
    assert "PublishEvent" not in stderr_reader
    assert 'message += L": " + stderrTail' in backend
    assert "fields[4].empty()" in backend


def test_unknown_backend_records_are_rejected_once() -> None:
    backend = source("kotletka_coordinator_backend.cpp")
    assert "protocolFailurePublished" in backend
    assert 'L"UNKNOWN_RECORD"' in backend
    assert "if (!terminalRecord)" in backend


def test_sync_button_uses_explicit_configuration_state() -> None:
    frontend = source("kotletka_coordinator_direct2d.cpp")
    assert "enum class SyncAggregate" in frontend
    assert "SyncAggregate::Mixed" in frontend
    assert "SyncAggregate::Fault" in frontend
    assert 'return L"Restore SYNC"' not in frontend
    assert "summary.enabledRows == summary.managedRows" in frontend
    assert "dongle.syncConfigured" in frontend
    assert 'dongle.syncRuntimeState == L"LOCKED"' in frontend
    assert "summary.unknownRows == summary.managedRows" in frontend
    assert "if (OperationHoldsPresentation(action.operation))" in frontend
    assert "state.syncEnabled" not in frontend
    assert (
        "PresentedSyncAggregate() == SyncAggregate::Locked" in frontend
    )
    toolbar_signature = frontend[
        frontend.index("std::size_t ToolbarRegionSignature") : frontend.index(
            "std::size_t TableBaseRegionSignature"
        )
    ]
    assert "PresentedSyncAggregate()" in toolbar_signature
    assert "state.syncAggregate" not in toolbar_signature



def test_protocol_v6_has_one_versioned_device_state_channel() -> None:
    protocol = source("watchman_coordinator2_protocol.py")
    bridge = source("watchman_coordinator2_native_bridge.py")
    backend_header = source("kotletka_coordinator_backend.h")
    backend = source("kotletka_coordinator_backend.cpp")
    frontend = source("kotletka_coordinator_direct2d.cpp")
    assert "PROTOCOL_VERSION = 6" in protocol
    assert "BackendProtocolVersion = 6" in backend_header
    assert "syncConfigured" in backend_header
    assert "syncRuntimeState" in backend_header
    assert "trackerLink" in backend_header
    assert "trackerIdentity" in backend_header
    assert "uuid.uuid4().hex" in bridge
    assert "fields[4].empty()" in backend
    assert 'self.emit("TRACKER"' not in bridge
    assert 'self.emit("LINK"' not in bridge
    assert 'fields[0] == L"TRACKER"' not in backend
    assert 'event.kind == L"TRACKER"' not in frontend
    assert "snapshot.generation <= state.authoritative.snapshotGeneration" in frontend
    assert "struct AuthoritativeState" in frontend
    assert "struct PresentationState" in frontend
    assert "BeginBackendSession" in frontend
    assert "preservePresentationUntilComplete" in frontend
    assert "preserve_prior_session_presentation" in frontend
    session_reset = frontend[
        frontend.index("bool BeginBackendSession") : frontend.index(
            "bool BackendControlsUnavailable"
        )
    ]
    assert "state.pending.actions.clear()" in session_reset
    assert "state.pending.pairingAwaitingSnapshot.clear()" in session_reset


def test_backend_payloads_require_a_compatible_ready_handshake() -> None:
    frontend = source("kotletka_coordinator_direct2d.cpp")
    gate = frontend[
        frontend.index("bool BackendPayloadAllowed") : frontend.index(
            "bool BeginBackendSession"
        )
    ]
    assert "PreviewMode() || state.backendReady" in gate
    assert "compatible_ready_not_received" in gate
    deferred = frontend[
        frontend.index("bool ApplyDeferredLiveUpdates") : frontend.index(
            "void DrainBackendEvents"
        )
    ]
    assert 'BackendPayloadAllowed(L"SNAPSHOT")' in deferred
    for message, record in (
        ("BackendSnapshotMessage", "SNAPSHOT"),
        ("BackendMotionMessage", "MOTION"),
        ("BackendPlanMessage", "PLAN"),
        ("BackendHopPlanMessage", "HOP_PLAN"),
    ):
        handler = frontend[frontend.index(f"case kotletka::{message}") :]
        handler = handler[: handler.index("return 0;") + len("return 0;")]
        assert f'BackendPayloadAllowed(L"{record}")' in handler


def test_frontend_commands_cannot_overwrite_authoritative_device_state() -> None:
    frontend = source("kotletka_coordinator_direct2d.cpp")
    ok_handler = frontend[
        frontend.index('if (event.kind == L"OK")') : frontend.index(
            "if (event.error)",
            frontend.index('if (event.kind == L"OK")'),
        )
    ]
    assert "state.presentation.dongles[" not in ok_handler
    assert ".pairing =" not in ok_handler
    assert "pairingAwaitingSnapshot" in ok_handler
    assert "state.pending.pairingAwaitingSnapshot.clear()" in frontend
    assert "return dongle.trackerConnected ? L\"UNPAIR\" : L\"PAIR\"" in frontend
    assert "struct PendingOperations" in frontend


def test_authoritative_tracker_identity_is_committed_to_snapshot_cache() -> None:
    bridge = source("watchman_coordinator2_native_bridge.py")
    identity = bridge[
        bridge.index("def _process_identity_events") : bridge.index(
            "def _pairing_radio_active"
        )
    ]
    assert "self.last_rows[uid] = replace(" in identity
    assert identity.index("self.last_rows[uid] = replace(") < identity.index(
        "self._publish_cached_radio_lifecycle_state()"
    )
    assert 'self.emit("TRACKER", uid, tracker)' not in identity


def test_late_startup_snapshot_cannot_roll_back_live_controls() -> None:
    bridge = source("watchman_coordinator2_native_bridge.py")
    frontend = source("kotletka_coordinator_direct2d.cpp")
    assert "A newly linked tracker does not change USB topology" in bridge
    assert "Pairing changes radio state, not the USB device set" in bridge
    assert "authoritative.completeSnapshotReceived" in frontend
    assert "complete_snapshot_already_applied" in frontend


def test_motion_output_is_coalesced_and_text_cache_evicts_incrementally() -> None:
    bridge = source("watchman_coordinator2_native_bridge.py")
    frontend = source("kotletka_coordinator_direct2d.cpp")
    assert "MOTION_BATCH_INTERVAL_SECONDS = 0.016" in bridge
    assert 'Command("_MOTION_DIRTY", ())' in bridge
    assert 'sys.stdout.write("\\n".join(lines) + "\\n")' in bridge
    cache = frontend[
        frontend.index("ComPtr<IDWriteTextLayout> CachedTextLayout") : frontend.index(
            "void DrawTextBlock",
            frontend.index("ComPtr<IDWriteTextLayout> CachedTextLayout"),
        )
    ]
    assert "textLayoutOrder.pop_front()" in cache
    assert "textLayoutCache.clear()" not in cache


def test_frontend_backend_and_file_metadata_share_one_version_source() -> None:
    version = source("kotletka_coordinator_version.h")
    protocol = source("watchman_coordinator2_protocol.py")
    frontend = source("kotletka_coordinator_direct2d.cpp")
    resource = source("kotletka_coordinator_direct2d.rc")
    manifest = source("kotletka_coordinator.manifest")
    release = source("build_kotletka_coordinator_release.ps1")
    build = source("build_coordinator_native_backend.ps1")
    numeric = {
        name: int(match.group(1))
        for name in ("MAJOR", "MINOR", "PATCH", "BUILD")
        if (
            match := re.search(
                rf"KOTLETKA_COORDINATOR_VERSION_{name}\s+(\d+)",
                version,
            )
        )
    }
    assert set(numeric) == {"MAJOR", "MINOR", "PATCH", "BUILD"}
    dotted = ".".join(str(numeric[name]) for name in numeric)
    display = (
        f"{numeric['MAJOR']}.{numeric['MINOR']}.{numeric['PATCH']}"
        f"-native{numeric['BUILD']}"
    )
    assert f'KOTLETKA_COORDINATOR_VERSION_STRING "{display}"' in version
    assert f'version="{dotted}"' in manifest
    assert "_load_build_version" in protocol
    assert "KOTLETKA_COORDINATOR_VERSION_WSTRING" in frontend
    assert "VS_VERSION_INFO VERSIONINFO" in resource
    assert "expectedAssemblyVersion" in release
    assert '--add-data "$versionHeader;."' in build
    assert '$applicationIcon = Join-Path $Workspace "assets\\kotletka_cat_laptop.ico"' in build
    assert "--icon $applicationIcon" in build


def test_retired_full_window_flip_path_cannot_be_enabled() -> None:
    frontend = source("kotletka_coordinator_direct2d.cpp")
    assert 'L"--flip-model"' not in frontend
    assert "CreateFlipModelRenderTarget" not in frontend
    assert "CreateSwapChainForComposition" not in frontend
    # The validated GPU path remains isolated to the drag-overlay child HWND.
    assert "CreateDragOverlayResources" in frontend
    assert "CreateSwapChainForHwnd" in frontend


def test_release_build_packages_frontend_and_backend() -> None:
    release = source("build_kotletka_coordinator_release.ps1")
    bundle = source("build_kotletka_single_file.ps1")
    launcher = source("kotletka_coordinator_launcher.cpp")
    assert "WithPackagedBackend" in release
    assert "StagingDirectory" in release
    assert "Staged release contains unexpected artifacts" in release
    assert "[System.IO.Directory]::Move" in release
    assert "previous.$publishToken" in release
    assert "expectedCoordinatorVersion" in release
    assert ".VersionInfo.FileVersion" in release
    assert "Python backend ABI gate disagrees" in release
    assert "Native frontend/backend protocol versions disagree" in release
    assert "watchman_diversity" not in release
    assert "watchman_unified_bridge" not in release
    assert "test_watchman_coordinator2_cat_compat.py" in release
    assert "Published release is not a single-file package" in release
    assert "EmbeddedRuntime = $true" in release
    assert "KotletkaNativeCompression" in bundle
    assert "KOTLETKA_BUNDLE" in bundle
    assert "EnsureRuntime" in launcher
    assert "compressed bundle hash mismatch" in launcher
    assert "archive contains path traversal" in launcher
    assert "Sha256File" in launcher
    assert 'L"files\\t"' in launcher
    assert "runtime file size mismatch" in launcher
    assert "MaximumRetainedRuntimeCaches = 3" in launcher
    assert "RuntimeUseMutexName" in launcher
    assert "PruneRuntimeCaches" in launcher
    assert "FILE_ATTRIBUTE_REPARSE_POINT" in launcher
    for artifact in (
        "KotletkaCoordinator2.exe",
        "backend\\KotletkaCoordinatorBackend.exe",
        "THIRD_PARTY_NOTICES.md",
    ):
        assert artifact in release
    assert "KotletkaTitleBarBridge.dll" not in bundle
    assert "Microsoft.WindowsAppRuntime.Bootstrap.dll" not in bundle
    assert "KotletkaTitleBarBridge.dll" not in launcher
    assert "Microsoft.WindowsAppRuntime.Bootstrap.dll" not in launcher


def test_packaged_backend_is_one_windowed_process_without_console() -> None:
    build = source("build_coordinator_native_backend.ps1")
    assert "--onedir" in build
    assert "--windowed" in build
    assert "--contents-directory _runtime" in build
    assert "--onefile" not in build
    assert "--console" not in build
    assert "_runtime\\python312.dll" in build
    assert '"PYTHONHASHSEED"' in build
    assert '"SOURCE_DATE_EPOCH"' in build
    for module in (
        "watchman_manager_cli",
        "watchman_channels",
        "watchman_coordinator",
        "watchman_hid_stream",
    ):
        assert f'"{module}"' in build


def test_packaged_backend_smoke_is_bounded_and_bom_safe() -> None:
    smoke = source("test_kotletka_packaged_backend.ps1")
    bridge = source("watchman_coordinator2_native_bridge.py")
    release = source("build_kotletka_coordinator_release.ps1")
    assert "BaseStream.Write" in smoke
    assert '"`nSTOP`t%40release-smoke`n"' in smoke
    assert "Stop-Process -Id $process.Id" in smoke
    assert ".Kill($true)" not in smoke
    assert "kept stderr open after process exit" in smoke
    assert "$readyFields.Count -ne 5" in smoke
    assert "$actualProtocol -ne $ExpectedProtocolVersion" in smoke
    assert "$readyFields[2] -ne $ExpectedBuild" in smoke
    assert "$actualAbi -ne $ExpectedFirmwareAbi" in smoke
    assert "'^[0-9a-fA-F]{32}$'" in smoke
    assert "-ExpectedProtocolVersion $backendProtocol" in release
    assert "-ExpectedBuild $expectedCoordinatorVersion" in release
    assert "-ExpectedFirmwareAbi $expectedAbi" in release
    assert '.lstrip("\\ufeff")' in bridge


def test_release_gate_runs_behavioral_tests_before_publication() -> None:
    release = source("build_kotletka_coordinator_release.ps1")
    publish = release.index("# Publishing consists of same-volume directory renames")
    for marker in (
        "test_watchman_coordinator2_core.py",
        "test_watchman_coordinator2_native_bridge.py",
        "test_coordinator_direct2d_render_cache.ps1",
        "test_coordinator_direct2d_interactions.ps1",
        "test_kotletka_packaged_backend.ps1",
    ):
        assert marker in release
        assert release.index(marker) < publish
    assert "git working tree is not clean" in release
    assert "Release input is hidden by .gitignore" in release
    assert "Packaged backend build is not reproducible" in release
    assert "finally" in release


def test_release_scripts_support_windows_powershell_51_paths() -> None:
    release = source("build_kotletka_coordinator_release.ps1")
    bundle = source("build_kotletka_single_file.ps1")
    assert "[System.IO.Path]::GetRelativePath(" not in release
    assert "[System.IO.Path]::GetRelativePath(" not in bundle
    assert "Substring($rootPrefix.Length)" in release
    assert "Substring($runtimePrefix.Length)" in bundle


def test_retired_sof_diagnostic_entry_points_are_not_packaged() -> None:
    coordinator = source("watchman_coordinator.py")
    tests = source("test_watchman_coordinator.py")
    for retired_symbol in (
        "start_usb_sof_exact_pll",
        "start_usb_sof_measurement",
        "exact_usb_sof_layout",
        "TimedSyncSample",
        "validate_usb_sof_domain",
    ):
        assert retired_symbol not in coordinator
        assert retired_symbol not in tests


def test_only_critical_backend_notice_is_persistent() -> None:
    frontend = source("kotletka_coordinator_direct2d.cpp")
    assert "BackendNoticeLifetimeMilliseconds" not in frontend
    assert "BackendNoticeTimerId" not in frontend
    assert "Keep that explanation on screen until" in frontend


def test_startup_table_precedes_detailed_hid_monitor() -> None:
    core = source("watchman_coordinator2_core.py")
    bridge = source("watchman_coordinator2_native_bridge.py")
    assert "def discover(self, *, stable: bool = True)" in core
    assert "discover_radios_stable if stable else discover_radios" in core
    assert "def startup_rows(" in core
    assert "self.core.discover(stable=False)" in bridge
    assert 'Command("_STARTUP_DISCOVERY_READY", ())' in bridge
    assert "self.core.monitor(discovery)" in bridge


def test_startup_window_reveal_is_event_driven_and_bounded() -> None:
    frontend = source("kotletka_coordinator_direct2d.cpp")
    backend = source("kotletka_coordinator_backend.cpp")
    bridge = source("watchman_coordinator2_native_bridge.py")
    launcher = source("kotletka_coordinator_launcher.cpp")
    bundle = source("build_kotletka_single_file.ps1")
    assert "StartupRevealDelayMilliseconds = 1000" in frontend
    assert "StartupRevealTimerId" in frontend
    assert 'RevealStartupWindow(L"complete_snapshot")' in frontend
    assert "const bool complete = snapshot.complete" in frontend
    assert 'RevealStartupWindow(L"timeout")' in frontend
    assert 'RevealStartupWindow(L"backend_error")' in frontend
    assert "state.startupRevealPending = true" in frontend
    assert "Sleep(StartupRevealDelayMilliseconds)" not in frontend
    reveal = frontend[
        frontend.index("void RevealStartupWindow") :
        frontend.index("void RaiseAnimationUiPriority")
    ]
    assert reveal.index("DWMWA_CLOAK") < reveal.index("ShowWindow(state.window")
    assert reveal.index("ShowWindow(state.window") < reveal.index(
        "firstFrameResult = Render()"
    )
    assert reveal.index("firstFrameResult = Render()") < reveal.index(
        "cloak = FALSE"
    )
    assert "first_frame_prepared" in reveal
    assert "ValidateRect(state.window, nullptr)" in reveal
    assert 'RevealStartupWindow(L"preview")' in frontend
    assert "KOTLETKA_EMBEDDED_HOST" in bundle
    assert "KotletkaCoordinatorRun" in launcher
    assert "CreateProcessW(frontend)" not in launcher
    assert "KOTLETKA_COORDINATOR_RUNTIME_DIRECTORY" in launcher
    assert backend.count("STARTF_FORCEOFFFEEDBACK") == 1
    assert "DismissShellStartupFeedback" not in launcher
    assert "CompleteShellStartupFeedback" not in launcher
    assert "PostMessageW(nullptr, WM_NULL" not in frontend
    assert "startupFeedbackMessage" not in frontend
    assert "CompleteShellStartupFeedback" not in frontend
    assert "STARTF_FORCEOFFFEEDBACK" not in launcher
    assert "--kotletka-embedded-host" not in launcher
    assert "LaunchEmbeddedHost" not in launcher
    assert "CreateProcessW(" not in launcher
    assert "IDC_APPSTARTING" not in reveal
    assert "SetCursor(" not in reveal
    assert "RuntimeReadyMessage" not in launcher
    assert "runtimeWorker" not in launcher
    ensure_runtime = launcher.index("const std::filesystem::path runtime = EnsureRuntime")
    coordinator_run = launcher.index("return KotletkaCoordinatorRun")
    assert ensure_runtime < coordinator_run
    create_window = frontend.index("state.window = CreateWindowExW")
    titlebar_configuration = frontend.index(
        "HRESULT titleBarResult = ConfigureNativeTitleBar"
    )
    assert create_window < titlebar_configuration
    assert "ConfigureNativeTitleBar" in frontend
    assert "if (!state.customTitleBar)" in frontend
    assert "MddBootstrap" not in frontend
    assert "KotletkaTitleBarBridge.dll" not in frontend
    assert "if (SUCCEEDED(result))" in frontend[
        frontend.index("void UpdateTitleBarMetrics") :
        frontend.index("LRESULT CALLBACK DragOverlayWindowProcedure")
    ]
    assert '"COMPLETE" if complete else "STARTUP"' in bridge
    assert 'fields[3] != L"STARTUP"' in backend
    assert "snapshot.complete = buildingSnapshotComplete" in backend


def test_native_release_uses_static_crt() -> None:
    for script_name in ("build_coordinator_direct2d.ps1",):
        script = source(script_name)
        assert "/MT" in script, script_name
        assert "/MD" not in script, script_name


def test_native_build_discovers_installed_visual_studio_and_sdk() -> None:
    resolver = source("resolve_windows_native_toolchain.ps1")
    assert "vswhere.exe" in resolver
    assert "Microsoft.VisualStudio.Component.VC.Tools.x86.x64" in resolver
    assert "Windows Kits\\10" in resolver
    for script_name in ("build_coordinator_direct2d.ps1",):
        script = source(script_name)
        assert "Resolve-KotletkaNativeToolchain" in script
        assert "2022\\Community" not in script
        assert 'windowsSdkVersion = "10.0.22621.0"' not in script


def test_packaged_backend_does_not_import_retired_shadow_stack() -> None:
    legacy = source("watchman_coordinator.py")
    current = source("watchman_coordinator2_core.py")
    build = source("build_coordinator_native_backend.ps1")
    assert "watchman_shadow" not in legacy
    assert "detect_legacy_shadow" not in current
    assert "--exclude-module watchman_shadow" in build
    assert "--exclude-module watchman_overlay" in build
    for retired_module in (
        "watchman_txpower_calibration",
        "watchman_rx_phase_test",
        "watchman_phase_probe",
        "watchman_ack_causality_probe",
        "watchman_diagnostics",
    ):
        assert f"--exclude-module {retired_module}" in build
    assert "Retired module was packaged into native backend" in build
    assert "--exclude-module argparse" in build
    assert "--exclude-module concurrent.futures.process" in build
    assert "--exclude-module multiprocessing" in build
    assert "Unused process-pool module was packaged" in build
    assert "--exclude-module concurrent.futures.thread" in build
    assert "Required module is missing from native backend" in build


def test_native_linker_discards_unreferenced_release_code() -> None:
    for script_name in ("build_coordinator_direct2d.ps1",):
        script = source(script_name)
        for option in ("/Gy", "/Gw", "/OPT:REF", "/OPT:ICF", "/INCREMENTAL:NO"):
            assert option in script, (script_name, option)


def test_hop_plan_has_one_planner_and_announces_every_reboot() -> None:
    hop = source("watchman_coordinator2_hop.py")
    bridge = source("watchman_coordinator2_native_bridge.py")
    core = source("watchman_coordinator2_core.py")
    backend = source("kotletka_coordinator_backend.cpp")
    frontend = source("kotletka_coordinator_direct2d.cpp")
    packaging = source("build_coordinator_native_backend.ps1")

    # One planner: the Coordinator calls the command-line objective instead of
    # carrying a second copy that could drift from it.
    assert "from watchman_hop_plan import plan_anchors" in hop
    planners = [
        path.name
        for path in TOOLS.glob("*.py")
        if re.search(r"^def plan_anchors\(", path.read_text(encoding="utf-8"), re.M)
    ]
    assert planners == ["watchman_hop_plan.py"]
    for name in ("itertools.product", "plan_anchors(", "anchor_cost"):
        assert name not in frontend
    for module in ('"watchman_coordinator2_hop"', '"watchman_hop_plan"'):
        assert module in packaging

    # Readback must not re-optimise the whole fleet including unselected CATs.
    evaluate = bridge[
        bridge.index("def _evaluate_hop_plan") : bridge.index("def _hop_verdict")
    ]
    assert "if cats == self._hop_cats:" in evaluate
    assert "evaluate_stored_hop_plan(cats)" in evaluate
    assert "self._evaluate_hop_plan(" in bridge[bridge.index("def publish_snapshot") :]

    # A write needs a previewed token and is re-validated against live state.
    apply = bridge[bridge.index("def _apply_hop_plan") : bridge.index("def _remember_row_order")]
    assert "self.hop_plans.get(token)" in apply
    assert "self.core.apply_hop_plan(preview)" in apply
    core_apply = core[core.index("def apply_hop_plan") :]
    assert "current.rows != preview.rows" in core_apply
    assert "HopPlanError.CHANGED" in core_apply

    # Switching SYNC off must never touch the stored plan.
    disable = core[core.index("def disable_sync") :]
    disable = disable[: disable.index("\n    def ", 1)]
    assert "hop" not in disable.lower()

    # The frontend states the reboot before the write command can be sent.
    prompt = frontend[
        frontend.index("HopPlanPrompt BuildHopPlanPrompt") : frontend.index(
            "void ConfirmHopPlan"
        )
    ]
    assert "reboots for about 2 s" in prompt
    confirm = frontend[
        frontend.index("void ConfirmHopPlan") : frontend.index(
            "int CaptionPartAtPoint"
        )
    ]
    assert confirm.index("MessageBoxW(") < confirm.index('L"APPLY_HOP_PLAN"')
    assert "prompt.confirm && answer == IDYES" in confirm
    assert "MB_DEFBUTTON2" in confirm
    assert frontend.count('L"APPLY_HOP_PLAN"') >= 1
    sends = [
        match.start() for match in re.finditer(r'apply \? L"APPLY_HOP_PLAN"', frontend)
    ]
    assert len(sends) == 1

    # Protocol 5 carries the hop plan in the versioned snapshot row.
    assert "fields.size() != 26" in backend
    assert 'fields[0] == L"HOP_PLAN_ROW"' in backend
    session_reset = frontend[
        frontend.index("bool BeginBackendSession") : frontend.index(
            "bool BackendControlsUnavailable"
        )
    ]
    assert "state.pending.hopPlanWorkflowActive = false" in session_reset


def test_table_shows_no_hop_anchor_state() -> None:
    # Owner decision 2026-11-28: the hop anchor is planner-internal state and
    # the table no longer tints it, nor shows it in a details caption.
    frontend = source("kotletka_coordinator_direct2d.cpp")
    for retired in ("HopSummaryText", "HopSummaryColor", "DrawHopHighlight",
                    "HopHighlightBounds", "CurrentHopHighlight", "HopGoodTint",
                    "HopChangeTint", "enum class HopHighlight"):
        assert retired not in frontend
    row = frontend[frontend.index("void DrawRow("):frontend.index("void MixSignature(")]
    assert "hopAnchor" not in row
    cache = frontend[frontend.index("std::size_t RowBitmapSignature("):frontend.index("RowBitmapCache* FindRowBitmapCache(")]
    assert "hopAnchor" not in cache


def test_table_uses_removed_details_area_without_dead_panel_code() -> None:
    frontend = source("kotletka_coordinator_direct2d.cpp")
    for retired in ("DrawDetails", "DrawCatOrStockDetails", "DrawActivePill",
                    "DetailsRegionSignature", "MixDongleDetails", "layout.details",
                    "detailChannel", "detailValue", "selectedStockName"):
        assert retired not in frontend
    layout = frontend[frontend.index("void CalculateLayout()"):frontend.index("D2D1_RECT_F TableBodyViewport()")]
    assert "availableBottom = client.bottom - client.top - vertical.pageInset" in layout
    assert "tableBottom = ToDip(std::min(availableBottom, contentBottom))" in layout
    assert "state.presentation.dongles.size()) * vertical.rowHeight" in layout
    assert "state.layout.rowHeight = ToDip(vertical.rowHeight)" in layout
    chrome = frontend[frontend.index("std::size_t MotionChromeSignature()"):frontend.index("HRESULT PrepareMotionChromeCache()")]
    assert "TableBaseRegionSignature()" in chrome
    assert "selectedRow" not in chrome


def test_neutral_colours_and_readable_dark_blue_text() -> None:
    frontend = source("kotletka_coordinator_direct2d.cpp")
    for token in ("Ink", "InkSoft", "Muted", "MutedLight", "Line", "LineStrong",
                  "WindowFrame", "Canvas", "Surface", "SurfaceSubtle", "SurfaceMuted",
                  "TitleBarSurface", "OnAccent", "RowSelected", "RowHover",
                  "StockRoleText", "StockRoleSoft", "ShadowInk"):
        colour = re.search(rf"constexpr ThemeColor {token}\{{ (0x[0-9A-F]+), (0x[0-9A-F]+) \}};", frontend)
        assert colour is not None, token
        for raw in colour.groups():
            rgb = int(raw, 16)
            assert (rgb >> 16) == ((rgb >> 8) & 255) == (rgb & 255), (token, raw)
    # Secondary buttons use the text colour of the table; blue is left to the
    # action fill, which stays 0x2563EB in both themes.
    assert "constexpr ThemeColor ButtonText = InkSoft;" in frontend
    assert "BlueText" not in frontend and "BlueOutline" not in frontend
    assert "Blue{ 0x2563EB, 0x2563EB }" in frontend


def test_bottom_frame_replaces_separator_of_last_visible_row() -> None:
    frontend = source("kotletka_coordinator_direct2d.cpp")
    rows = frontend[frontend.index("void DrawTableRows("):frontend.index("void MaskTableBottomCorners(")]
    assert "if (index == count - 1) continue;" in rows
    assert "if (bottom >= viewport.bottom - state.layout.hairline * 0.5f) continue;" in rows
    assert "drawBottomSeparator" not in frontend


def test_dark_scrollbar_matches_table_frame_without_affecting_light_theme() -> None:
    frontend = source("kotletka_coordinator_direct2d.cpp")
    assert "ScrollbarThumb{ MutedLight.light, LineStrong.dark }" in frontend
    # The table and the CAT dialogs share one thumb with the same three states.
    thumb = frontend[frontend.index("void DrawScrollbarThumb("):frontend.index("void DrawButton(")]
    assert "DarkThemeEnabled() ? 1.0f : dragging ? 0.76f : hovered ? 0.60f : 0.42f" in thumb
    assert "dragging ? ScrollbarThumbPressed : hovered ? ScrollbarThumbHover : ScrollbarThumb" in thumb
    draw = frontend[frontend.index("void DrawTableRows("):frontend.index("void MaskTableBottomCorners(")]
    assert "DrawScrollbarThumb(" in draw
    assert "DrawScrollbarThumb(" in source("kotletka_coordinator_radio_dialog.inc")


def test_buttons_answer_the_pointer_in_their_own_colour_family() -> None:
    frontend = source("kotletka_coordinator_direct2d.cpp")
    assert "OutlineHover{ 0xF4F4F4, 0x2A2A2A }" in frontend
    assert "OutlinePressed{ 0xEAEAEA, 0x323232 }" in frontend
    assert "ButtonOutlineActive{ 0xD4D4D4, 0x404040 }" in frontend
    assert "BusyPrimary = BluePressed" in frontend
    button = frontend[frontend.index("void DrawButton("):frontend.index("void CalculateLayout()")]
    assert "const bool pressed = held && state.pressedInside;" in button
    assert "over && state.pressedControl.control == Control::None" in button
    # The outline border never turns into the saturated action blue.
    assert "BlueHover" not in button[button.index("normalBorder"):]


def test_scrollbar_has_a_separate_outer_grab_strip_and_flush_endpoint() -> None:
    frontend = source("kotletka_coordinator_direct2d.cpp")
    geometry = frontend[frontend.index("ScrollbarGeometry TableScrollbarGeometry()"):frontend.index("bool EnsureTableBottomClipResources()")]
    assert "state.layout.table.right - 4.0f" in geometry
    assert "state.layout.table.right + 8.0f" in geometry
    assert "thumbWidth = state.layout.hairline * 2.0f" in geometry
    assert "geometry.hitThumb = D2D1::RectF" in geometry
    hit = frontend[frontend.index("HitResult HitTestUi("):frontend.index("void SelectRow(")]
    assert "Contains(scrollbar.hitTrack, point)" in hit
    assert "Contains(scrollbar.hitThumb, point)" in hit
    assert "Contains(scrollbar.thumb, point)" not in hit
    draw = frontend[frontend.index("void DrawTableRows("):frontend.index("void MaskTableBottomCorners(")]
    assert "if (paint.top <= scrollbar.track.top) paint.top -= radius;" in draw
    assert "if (paint.bottom >= scrollbar.track.bottom) paint.bottom += radius;" in draw
    assert "FillRect(" not in draw


def test_startup_and_minimum_window_heights_use_complete_row_counts() -> None:
    frontend = source("kotletka_coordinator_direct2d.cpp")
    assert "InitialVisibleRows = 8" in frontend
    assert "MinimumVisibleRows = 4" in frontend
    assert "LogicalTableRowHeight = 56" in frontend
    assert "LogicalInitialHeight" not in frontend
    assert "LogicalMinimumHeight" not in frontend
    assert "WindowHeightForRows(InitialVisibleRows, dpi)" in frontend
    assert "WindowHeightForRows(MinimumVisibleRows, dpi)" in frontend
    assert "rows * vertical.rowHeight + 1 + vertical.pageInset" in frontend
    assert "AdjustWindowRectExForDpi(&frame, NativeWindowStyle & ~WS_CAPTION" in frontend


def test_cat_dialogs_carry_no_status_text() -> None:
    frontend = source("kotletka_coordinator_direct2d.cpp")
    dialog = source("kotletka_coordinator_radio_dialog.inc")
    draw = dialog[dialog.index("void DrawRadioDialog()"):]
    assert "event.message" not in draw and "ErrorText" not in draw
    assert "DrawTextLayout" not in dialog
    state = frontend[frontend.index("struct RadioDialogState"):frontend.index("struct ApplicationState")]
    assert "status" not in state and "finished" not in state and "message" not in state
    # Nothing else shows the failure of these operations.
    close = dialog[dialog.index("void CloseRadioDialog("):dialog.index("HitResult HitTestRadioDialog(")]
    assert "SetBackendError(" in close
    assert "Interface preview" not in frontend + dialog


def test_the_program_speaks_english_only() -> None:
    program = [
        path
        for pattern in (
            "kotletka_coordinator*.cpp",
            "kotletka_coordinator*.h",
            "kotletka_coordinator*.inc",
            "kotletka_coordinator*.rc",
            "kotletka_coordinator*.manifest",
            "watchman_coordinator*.py",
        )
        for path in TOOLS.glob(pattern)
    ]
    program += [
        TOOLS / f"{name}.py"
        for name in (
            "watchman_channels",
            "watchman_hid_stream",
            "watchman_imu_motion",
            "watchman_manager_cli",
            "watchman_spread_plan",
            "watchman_stable_plan",
        )
    ]
    assert len(program) > 15
    for path in program:
        assert not re.search("[\u0400-\u04ff]", path.read_text(encoding="utf-8")), path.name
    assert 'L"ru-RU"' not in source("kotletka_coordinator_direct2d.cpp")
