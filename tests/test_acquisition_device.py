"""Acquire, StartFreeRun, Stop and the data attributes (spec: trace-acquisition)."""

import time

import numpy as np
import pytest
import tango
from tango import DevState

from fakes import FakeZnl
from helpers import EventLog, wait_until
from tango_rohdeschwarz_vna.conversion import magnitude_db, phase_deg
from tango_rohdeschwarz_vna.scpi import S11_TRACE, S21_TRACE

MAX_COMMAND_S = 0.1


def averaging(fake, device, count: int):
    fake.averaging, fake.average_count = True, count
    wait_until(lambda: device.average_count == count and device.averaging)


def sweep(fake, count: int = 1):
    """Let the fake finish `count` sweeps, one at a time."""
    for _ in range(count):
        wait_until(lambda: fake.is_sweeping)
        fake.advance_sweeps(1)


def command_error(command) -> str:
    with pytest.raises(tango.DevFailed) as raised:
        command()
    return raised.value.args[0].desc


# Measurement group


def test_averaging_off_is_one_sweep(fake, device):
    device.Acquire()
    sweep(fake)
    wait_until(lambda: device.state() == DevState.ON)
    assert fake.group_size == 1
    assert device.passes_done == 1


def test_averaging_on_runs_average_count_sweeps(fake, device):
    averaging(fake, device, 10)
    device.Acquire()
    sweep(fake, 10)
    wait_until(lambda: device.state() == DevState.ON)
    assert fake.group_size == 10
    assert fake.average_mode == "RED"
    expected = magnitude_db(fake.displayed_trace(S21_TRACE))
    np.testing.assert_allclose(device.s21_db, expected)


def test_independent_groups(fake, device):
    averaging(fake, device, 2)
    for _ in range(2):
        device.Acquire()
        sweep(fake, 2)
        wait_until(lambda: device.state() == DevState.ON)
    assert fake._averaged_sweeps == 2  # the second average restarted


# Acquire


def test_acquire_returns_at_once(fake, device):
    averaging(fake, device, 3)
    started = time.monotonic()
    device.Acquire()
    assert time.monotonic() - started < MAX_COMMAND_S
    assert device.state() == DevState.MOVING
    sweep(fake, 3)
    wait_until(lambda: device.state() == DevState.ON)


def test_acquire_while_measuring(fake, device):
    averaging(fake, device, 2)
    device.Acquire()
    assert "running" in command_error(device.Acquire)
    assert "running" in command_error(device.StartFreeRun)
    sweep(fake, 2)
    wait_until(lambda: device.state() == DevState.ON)
    assert device.passes_done == 2


def test_long_preparation_is_not_a_failure(fake, device):
    device.Acquire()
    wait_until(lambda: fake.is_sweeping)
    fake.hold()  # the instrument stops answering, as after a settings change
    time.sleep(0.3)
    assert device.state() == DevState.MOVING
    fake.release()
    sweep(fake)
    wait_until(lambda: device.state() == DevState.ON)


def test_acquire_refused_above_the_memory_limit(start_device):
    fake = FakeZnl()
    fake.points, fake.averaging, fake.average_count = 100001, True, 700
    device = start_device(fake)
    assert "60000000" in command_error(device.Acquire)
    assert "60000000" in command_error(device.StartFreeRun)
    assert device.state() == DevState.ON
    assert not fake.is_sweeping


# Free run and Stop


def test_free_run_pushes_after_every_sweep(fake, device):
    averaging(fake, device, 5)
    with EventLog(device, "passes_done") as log:
        device.StartFreeRun()
        for count in range(1, 8):
            sweep(fake)
            wait_until(lambda: len([value for value in log.values if value]) == count)
        assert device.state() == DevState.MOVING
        device.Stop()
    assert [value for value in log.values if value] == [1, 2, 3, 4, 5, 1, 2]
    assert log.values.count(0) == 2  # each group starts at 0


def test_stop_free_run(fake, device):
    averaging(fake, device, 5)
    with EventLog(device, "s21_db") as log:
        device.StartFreeRun()
        sweep(fake, 2)
        wait_until(lambda: len(log.values) == 2)
        device.Stop()
        wait_until(lambda: device.state() == DevState.ON)
        fake.advance_sweeps(5)
        time.sleep(0.1)
    assert len(log.values) == 2
    assert not fake.is_sweeping


def test_stop_while_idle(fake, device):
    device.Stop()
    assert device.state() == DevState.ON
    assert "INIT1:CONT ON" not in fake.log


def test_stop_ends_acquire_without_final_event(fake, device):
    averaging(fake, device, 4)
    device.Acquire()
    sweep(fake)
    wait_until(lambda: device.passes_done == 1)
    device.Stop()
    wait_until(lambda: device.state() == DevState.ON)
    assert device.passes_done == 1


# Data attributes


def test_array_lengths(fake, device):
    device.points = 401
    device.Acquire()
    sweep(fake)
    wait_until(lambda: device.state() == DevState.ON)
    for name in ("frequency", "s21_db", "s21_phase", "s11_db", "s11_phase"):
        assert len(device.read_attribute(name).value) == 401


def test_data_are_magnitude_and_wrapped_phase(fake, device):
    device.Acquire()
    sweep(fake)
    wait_until(lambda: device.state() == DevState.ON)
    s11 = fake.displayed_trace(S11_TRACE)
    np.testing.assert_allclose(device.s11_db, magnitude_db(s11))
    np.testing.assert_allclose(device.s11_phase, phase_deg(s11))
    assert np.all(np.abs(device.s21_phase) <= 180)
    np.testing.assert_allclose(device.frequency, fake.stimulus())


def test_empty_before_the_first_measurement(device):
    for name in ("frequency", "s21_db", "s21_phase", "s11_db", "s11_phase"):
        assert len(device.read_attribute(name).value) == 0


# Pass counter


def test_progress(fake, device):
    averaging(fake, device, 10)
    device.Acquire()
    sweep(fake, 3)
    wait_until(lambda: device.passes_done == 3)
    device.Stop()


def test_counter_restarts_with_each_group(fake, device):
    averaging(fake, device, 2)
    device.Acquire()
    sweep(fake, 2)
    wait_until(lambda: device.state() == DevState.ON)
    assert device.passes_done == 2
    device.Acquire()
    assert device.passes_done == 0
    sweep(fake, 2)
    wait_until(lambda: device.state() == DevState.ON)


# Measurement failure


def test_communication_lost_during_a_measurement(fake, device):
    averaging(fake, device, 3)
    device.Acquire()
    sweep(fake)
    fake.disconnect()
    wait_until(lambda: device.state() == DevState.FAULT)
    assert "Communication with the instrument failed" in device.status()
