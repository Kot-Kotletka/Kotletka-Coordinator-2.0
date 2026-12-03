"""Selected operations on a fake USB fleet, never on the user's receivers."""
from types import SimpleNamespace
from unittest import mock
import os
from pathlib import Path
import queue
import subprocess
import sys
import threading
import time

import pytest

import watchman_manager_cli as manager
import watchman_stable_plan as stable
from test_watchman_coordinator2_cat_compat import SourceCat, make_core
from watchman_coordinator2_native_bridge import Command, NativeBridge, decode
from watchman_coordinator2_radio import RadioProgress


@pytest.fixture(autouse=True)
def no_real_hid():
    with mock.patch.object(manager.WindowsHid, "__init__", side_effect=AssertionError("no real HID")):
        yield


class Fleet:
    def __init__(self, count=3):
        self.cats = []
        for index in range(count):
            cat = SourceCat()
            cat.path = f"offline-{index}"
            cat.low += index * 0x10000
            cat.uid = f"{cat.high:08X}{cat.low:08X}"
            cat.effective = (cat.low ^ 0x10000000, cat.high)
            self.cats.append(cat)

    def enumerate_watchman(self):
        return [cat.device for cat in self.cats]

    def feature_transaction(self, device, *args, **kwargs):
        for cat in self.cats:
            if device.path == cat.path:
                return cat.feature_transaction(device, *args, **kwargs)
        raise OSError("old path")


def fixture(tmp_path):
    fleet = Fleet()
    core = make_core(tmp_path, fleet)
    core.discover(stable=False)
    return core, fleet


def settings(cat):
    return cat.effective, cat.phase, cat.plan


def test_reset_is_selected_idempotent_and_keeps_keys_power_board(tmp_path):
    core, fleet = fixture(tmp_path)
    first, other, third = fleet.cats
    untouched = settings(other)
    result = core.configure_selected([third.uid, first.uid], reset=True, progress=lambda _: None)
    assert result == {"count": 2, "written": 2, "changed_ids": 2, "reset": True}
    for cat in (first, third):
        assert settings(cat) == ((cat.low, cat.high), None, 0)
        assert {command for command, _ in cat.writes} == {0xA4, 0xC2}
    assert not other.writes and settings(other) == untouched
    counts = [len(cat.writes) for cat in fleet.cats]
    core.configure_selected([first.uid, third.uid], reset=True, progress=lambda _: None)
    assert counts == [len(cat.writes) for cat in fleet.cats]


def test_optimizer_gets_only_selected_and_can_move_existing_phases(tmp_path):
    core, fleet = fixture(tmp_path)
    first, other, third = fleet.cats
    real_plan = stable.plan
    received = []

    def bounded_plan(boards, **kwargs):
        assert kwargs["fixed"] == () and kwargs["free_phases"] is True
        received.extend(board.name for board in boards)
        return real_plan(boards, **kwargs, space="suffix", starts=1, max_sweeps=3)

    before = settings(other)
    with mock.patch.object(stable, "plan", side_effect=bounded_plan):
        result = core.configure_selected([third.uid, first.uid], reset=False, progress=lambda _: None)
    assert result["count"] == 2
    assert received == sorted((first.uid, third.uid))
    assert settings(other) == before and not other.writes
    assert all(cat.phase in (0, 750) and 8 <= cat.plan <= 14 for cat in (first, third))
    assert all(command not in (0xAD, 0xAF) for cat in fleet.cats for command, _ in cat.writes)


@pytest.mark.parametrize("selection", [[], ["bad"], ["0000000000000001"] * 2])
def test_invalid_selection_before_io(tmp_path, selection):
    core, fleet = fixture(tmp_path)
    for cat in fleet.cats:
        cat.calls.clear()
    with pytest.raises(ValueError):
        core.configure_selected(selection, reset=True, progress=lambda _: None)
    assert all(not cat.calls for cat in fleet.cats)


def test_preflight_failure_and_configuration_race_write_nothing(tmp_path):
    core, fleet = fixture(tmp_path)
    first, second, _ = fleet.cats
    second.quarantined = True
    with pytest.raises(RuntimeError):
        core.configure_selected([first.uid, second.uid], reset=True, progress=lambda _: None)
    assert all(not cat.writes for cat in fleet.cats)
    second.quarantined = False

    def race(message):
        if message.startswith("Checking again"):
            second.phase = 0

    with pytest.raises(RuntimeError, match="nothing was written"):
        core.configure_selected([first.uid, second.uid], reset=True, progress=race)
    assert all(not cat.writes for cat in fleet.cats)


def test_mid_batch_failure_restores_id_sof_and_hop_of_every_touched_cat(tmp_path):
    core, fleet = fixture(tmp_path)
    first, second, other = fleet.cats
    before = [settings(cat) for cat in fleet.cats]
    original = second.feature_transaction
    failed = False

    def fail_once(device, command, payload=b"", **kwargs):
        nonlocal failed
        if command == 0xC2 and payload and not failed:
            failed = True
            raise RuntimeError("injected flash failure")
        return original(device, command, payload, **kwargs)

    second.feature_transaction = fail_once
    with pytest.raises(RuntimeError, match="the previous settings were restored"):
        core.configure_selected([first.uid, second.uid], reset=True, progress=lambda _: None)
    assert [settings(cat) for cat in fleet.cats] == before
    assert not other.writes


def test_usb_clock_domain_change_during_calculation_aborts_before_write(tmp_path):
    core, fleet = fixture(tmp_path)

    def move_controller(message):
        if message.startswith("Checking again"):
            core.domain_resolver.resolve = lambda _device: "USB-OTHER"

    with pytest.raises(RuntimeError, match="nothing was written"):
        core.configure_selected([fleet.cats[0].uid], reset=True, progress=move_controller)
    assert all(not cat.writes for cat in fleet.cats)


def test_bridge_runs_one_command_without_preview_or_confirmation():
    output = []
    core = SimpleNamespace(
        configure_selected=mock.Mock(return_value={"count": 1, "written": 1, "changed_ids": 1}),
        set_tracker_identity_callback=mock.Mock(),
    )
    bridge = NativeBridge(core, None, output=output.append)
    with mock.patch.object(bridge, "_complete_command") as complete:
        bridge.execute(Command("OPTIMIZE_SELECTED", ("0000000000000001",), "request"))
    args, kwargs = core.configure_selected.call_args
    assert args == (("0000000000000001",),) and kwargs["reset"] is False
    kwargs["progress"]("Calculating")
    assert [decode(s) for s in output[-1].split("\t")] == ["PROGRESS", "OPTIMIZE_SELECTED", "request", "Calculating"]
    # A staged line also names the stage, the CAT and the share done.
    kwargs["progress"](RadioProgress("Writing", stage="write", index=1, total=3, uid="AB", done=0.4, goal=0.6))
    assert [decode(s) for s in output[-1].split("\t")] == [
        "PROGRESS", "OPTIMIZE_SELECTED", "request", "Writing", "write", "1", "3", "AB", "400", "600"]
    assert any(line.startswith("RESULT\t") for line in output)
    complete.assert_called_once()


def test_nothing_written_completes_without_a_rescan():
    output = []
    core = SimpleNamespace(
        configure_selected=mock.Mock(return_value={"count": 1, "written": 0, "changed_ids": 0}),
        set_tracker_identity_callback=mock.Mock(),
    )
    bridge = NativeBridge(core, None, output=output.append)
    with mock.patch.object(bridge, "_complete_command") as complete:
        bridge.execute(Command("RESET_SELECTED", ("0000000000000001",), "request"))
    complete.assert_not_called()
    kinds = [line.split("\t")[0] for line in output]
    assert kinds.index("OK") < kinds.index("RESULT")


def staged(lines):
    assert all(isinstance(line, RadioProgress) for line in lines)
    return lines


def test_progress_is_the_work_done_in_the_users_order(tmp_path):
    core, fleet = fixture(tmp_path)
    first, _, third = fleet.cats
    first.effective = (first.low, first.high)  # ID already physical: one restart
    chosen = [third.uid, first.uid]
    lines = []
    core.configure_selected(chosen, reset=True, progress=lines.append)
    stages = [line.stage for line in staged(lines)]
    assert stages[0] == "check" and stages[-1] == "done" and "same" not in stages
    assert all(line.done == -1 and line.goal == -1 for line in lines if line.stage == "check")
    writes = [line for line in lines if line.stage == "write"]
    # Two restarts for the first CAT, one for the second: a line before each
    # CAT and one after the ID restart.
    assert [(line.uid, line.index) for line in writes] == [(third.uid, 0), (third.uid, 0), (first.uid, 1)]
    work = [line for line in lines if line.done >= 0]
    assert [line.done for line in work] == sorted(line.done for line in work)
    assert writes[0].done == 0 and writes[0].goal == writes[1].done
    assert writes[1].goal == next(line.done for line in lines if line.stage == "written")
    assert all(line.goal >= line.done for line in work)
    for stage in ("written", "verified"):
        named = [line for line in lines if line.stage == stage]
        assert [line.uid for line in named] == chosen
        assert [str(line) for line in named] == [third.device.serial, first.device.serial]
    # The last tick and the end of the bar are one moment.
    assert [(line.stage, line.done) for line in lines[-2:]] == [("verified", 1000), ("done", 1000)]


def test_the_calculation_reports_its_real_share(tmp_path):
    core, fleet = fixture(tmp_path)
    chosen = [cat.uid for cat in fleet.cats[:2]]
    lines = []
    core.configure_selected(chosen, reset=False, progress=lines.append)
    planned = [line for line in lines if getattr(line, "stage", "") == "plan"]
    shares = [line.done for line in planned]
    assert len(shares) > 10 and shares == sorted(shares) and shares[0] == 0
    # The end of the calculation, then the second look at the CATs.
    assert shares[-2:] == [1000, 1000] and max(shares[:-2]) < 1000
    assert all(line.goal >= line.done for line in planned)
    stages = [line.stage for line in lines]
    assert stages.index("write") == len(stages) - 1 - stages[::-1].index("plan") + 1


def test_a_cat_is_ticked_off_only_when_its_sync_works(tmp_path):
    """SYNC of the first CAT locks while the second one is being written."""
    core, fleet = fixture(tmp_path)
    first, second, _ = fleet.cats
    for cat in (first, second):
        cat.phase, cat.plan = None, 0
    core.discover(stable=False)
    chosen = [first.uid, second.uid]
    slow = {first.uid, second.uid}

    def wrap(cat):
        original = cat.feature_transaction

        def transaction(device, command, payload=b"", **kwargs):
            report = original(device, command, payload, **kwargs)
            if command == 0xAA and cat.uid in slow:
                report = bytearray(report)
                report[13] = 0  # not locked yet
                report = bytes(report)
            return report

        cat.feature_transaction = transaction

    wrap(first)
    wrap(second)
    lines = []

    def progress(line):
        lines.append(line)
        if line.stage == "write" and line.uid == second.uid:
            slow.discard(first.uid)
        if line.stage == "verify":
            slow.discard(second.uid)

    plan = {"choices": [{"name": cat.uid, "raw_low": cat.low, "raw_high": cat.high, "phase": phase, "anchor": 4}
                        for cat, phase in sorted(((first, 0), (second, 750)), key=lambda row: row[0].uid)]}
    with mock.patch.object(stable, "plan", return_value=plan):
        core.configure_selected(chosen, reset=False, progress=progress)
    order = [(line.stage, line.uid) for line in lines if line.stage in ("written", "verified", "verify")]
    assert order == [("written", first.uid), ("verified", first.uid), ("written", second.uid),
                     ("verify", ""), ("verified", second.uid)]
    assert lines[-2].done == 1000


def test_a_cat_that_needs_nothing_is_not_written_or_waited_for(tmp_path):
    core, fleet = fixture(tmp_path)
    first, second, _ = fleet.cats
    core.configure_selected([first.uid], reset=True, progress=lambda _: None)
    first.calls.clear()
    first.writes.clear()
    lines = []
    result = core.configure_selected([first.uid], reset=True, progress=lines.append)
    assert result["written"] == 0 and not first.writes
    assert [line.stage for line in staged(lines)] == ["check", "check", "same", "done"]
    # Read once: no second check and no verification of what was not touched.
    assert [call[1] for call in first.calls].count(0xAA) == 1
    first.calls.clear()
    lines.clear()
    result = core.configure_selected([first.uid, second.uid], reset=True, progress=lines.append)
    assert result["written"] == 1 and not first.writes and second.writes
    assert [call[1] for call in first.calls].count(0xAA) == 1
    assert [line.uid for line in lines if line.stage == "same"] == [first.uid]
    assert {line.total for line in lines if line.stage == "write"} == {1}


def test_a_matching_record_with_live_sync_is_still_stopped(tmp_path):
    core, fleet = fixture(tmp_path)
    cat = fleet.cats[0]
    core.configure_selected([cat.uid], reset=True, progress=lambda _: None)
    cat.writes.clear()
    original = cat.feature_transaction
    running = True

    def volatile_sync(device, command, payload=b"", **kwargs):
        nonlocal running
        if command == 0xAA and payload == b"\x00":
            running = False
            payload = b""
        report = bytearray(original(device, command, payload, **kwargs))
        if command == 0xAA and running:
            report[9:11] = bytes((3, 3))
        return bytes(report)

    cat.feature_transaction = volatile_sync
    result = core.configure_selected([cat.uid], reset=True, progress=lambda _: None)
    assert result["written"] == 1 and not running and not cat.writes


def test_rollback_is_a_stage_of_its_own(tmp_path):
    core, fleet = fixture(tmp_path)
    first, second, _ = fleet.cats
    lines = []
    with mock.patch("watchman_coordinator2_radio._verified", side_effect=RuntimeError("no match")):
        with pytest.raises(RuntimeError):
            core.configure_selected([first.uid, second.uid], reset=True, progress=lines.append)
    assert staged(lines)[-1].stage == "restore"
    back = [line.done for line in lines if line.stage == "restore"]
    assert back[0] == 0 and back[-1] == 1000 and back == sorted(back)


_COLD_PIPE_CHILD = r"""
import sys
from types import SimpleNamespace
import watchman_manager_cli
def forbidden(*args, **kwargs):
    raise AssertionError("Cold-pipe regression must not open HID")
watchman_manager_cli.WindowsHid.__init__ = forbidden
import watchman_coordinator2_native_bridge as wire
from watchman_coordinator2_radio import prepare_radio_planner
assert "numpy" not in sys.modules, "probe was not a cold interpreter"
if sys.argv[1] == "old":
    wire.prepare_radio_planner = lambda: None
def configure(uids, *, reset, progress):
    progress("cold import")
    planner = prepare_radio_planner()
    catalogue = sys.argv[1] == "fixed_catalogue"
    result = planner.plan([planner.Board("offline", 0x12345678, 0x1234)],
                          space="base" if catalogue else "suffix",
                          starts=1, max_sweeps=1, free_phases=True)
    assert len(result["choices"]) == 1
    if catalogue:
        assert planner._CATALOG is not None
    return {"count": 1, "written": 1, "changed_ids": 0}
core = SimpleNamespace(configure_selected=configure,
                       set_tracker_identity_callback=lambda callback: None,
                       request_shutdown=lambda: None)
bridge = wire.NativeBridge(core, None)
bridge._start_periodic_monitor = lambda: None
bridge._complete_command = lambda command, failures: bridge.emit("OK", command.name, command.request_id, "offline")
bridge.run()
"""


@pytest.mark.parametrize("startup_order", ["old", "fixed", "fixed_catalogue"])
def test_cold_numpy_with_blocked_stdin_pipe(startup_order):
    """The old order must reproduce the stall; the fixed real bridge must finish.

    Keep stdin OPEN while waiting. communicate(input=...) would close it and
    accidentally remove the condition that froze the desktop backend.
    """
    incoming = queue.Queue()
    child = subprocess.Popen(
        [sys._base_executable, "-X", "utf8", "-B", "-c", _COLD_PIPE_CHILD, startup_order],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, encoding="utf-8", bufsize=1, creationflags=subprocess.CREATE_NO_WINDOW,
        env={**os.environ, "PYTHONPATH": os.pathsep.join([str(Path(__file__).parent), *sys.path])},
    )
    reader = threading.Thread(
        target=lambda: [incoming.put(line.rstrip().split("\t")) for line in child.stdout],
        daemon=True,
    )
    reader.start()
    records = []
    try:
        ready = incoming.get(timeout=10)
        assert ready[0] == "READY"
        child.stdin.write("OPTIMIZE_SELECTED\t@cold\t0000000012345678\n")
        child.stdin.flush()
        deadline = time.monotonic() + (2.0 if startup_order == "old" else 10.0)
        while time.monotonic() < deadline:
            try:
                record = incoming.get(timeout=max(0.01, deadline-time.monotonic()))
            except queue.Empty:
                break
            records.append(record)
            if record[0] in ("RESULT", "ERROR", "FATAL"):
                break
        if startup_order == "old":
            assert any(r[0] == "PROGRESS" for r in records)
            assert not any(r[0] in ("RESULT", "ERROR", "FATAL") for r in records)
            assert child.poll() is None
        else:
            assert records[-1][0] == "RESULT", records
            child.stdin.write("STOP\t@stop\n")
            child.stdin.flush()
            assert child.wait(timeout=5) == 0
    finally:
        if child.poll() is None:
            child.kill()  # Owned offline process, with HID construction forbidden.
        child.wait(timeout=5)
        reader.join(timeout=2)
        for stream in (child.stdin, child.stdout, child.stderr):
            stream.close()
