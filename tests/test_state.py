"""State model, data quality and instrument errors (spec: device-lifecycle)."""

import pytest
import tango
from tango import DevState

from helpers import wait_until
from tango_rohdeschwarz_vna.scpi import HardwareFlag


def finish_acquire(fake, device, sweeps: int = 1):
    device.Acquire()
    for _ in range(sweeps):
        wait_until(lambda: fake.is_sweeping)
        fake.advance_sweeps(1)
    wait_until(lambda: device.state() != DevState.MOVING)


def test_idle_after_start_is_on(device):
    assert device.state() == DevState.ON
    assert "Ready" in device.status()


def test_measuring_is_moving(fake, device):
    device.Acquire()
    assert device.state() == DevState.MOVING
    assert "Acquire running" in device.status()
    wait_until(lambda: fake.is_sweeping)
    fake.advance_sweeps(1)
    wait_until(lambda: device.state() == DevState.ON)


def test_free_run_status(fake, device):
    device.StartFreeRun()
    assert "Free run" in device.status()
    device.Stop()
    wait_until(lambda: device.state() == DevState.ON)


def test_communication_lost(fake, device):
    fake.averaging, fake.average_count = True, 5
    device.Acquire()
    wait_until(lambda: fake.is_sweeping)
    fake.disconnect()
    wait_until(lambda: device.state() == DevState.FAULT)
    assert "Communication with the instrument failed" in device.status()
    assert "VI_ERROR_CONN_LOST" in device.status()


def test_fault_is_sticky_until_init(fake, device):
    fake.disconnect()
    wait_until(lambda: device.state() == DevState.FAULT)
    fake.is_connected = True
    device.status()
    assert device.state() == DevState.FAULT
    device.init()
    assert device.state() == DevState.ON


def test_commands_refused_in_fault(fake, device):
    fake.disconnect()
    wait_until(lambda: device.state() == DevState.FAULT)
    for command in (device.Acquire, device.StartFreeRun, device.Stop):
        with pytest.raises(tango.DevFailed):
            command()


def test_receiver_overload_gives_alarm(fake, device):
    fake.inject_hardware_flags(HardwareFlag.RECEIVER_OVERLOAD)
    finish_acquire(fake, device)
    assert device.state() == DevState.ALARM
    assert "receiver overload during the last measurement" in device.status()


def test_unleveled_power_named_during_the_measurement(fake, device):
    fake.averaging, fake.average_count = True, 3
    device.Acquire()
    wait_until(lambda: fake.is_sweeping)
    fake.inject_hardware_flags(HardwareFlag.POWER_UNLEVELED)
    fake.advance_sweeps(1)
    wait_until(lambda: "unleveled source power" in device.status())
    assert device.state() == DevState.MOVING
    fake.advance_sweeps(2)
    wait_until(lambda: device.state() == DevState.ALARM)


def test_problem_cleared_by_the_next_measurement(fake, device):
    fake.inject_hardware_flags(HardwareFlag.RECEIVER_OVERLOAD)
    finish_acquire(fake, device)
    assert device.state() == DevState.ALARM
    finish_acquire(fake, device)
    assert device.state() == DevState.ON
    assert "Data quality" not in device.status()


def test_reference_unlock_alone_is_not_alarm(fake, device):
    fake.inject_hardware_flags(HardwareFlag.REFERENCE_UNLOCKED)
    finish_acquire(fake, device)
    assert device.state() == DevState.ON


def test_rejected_value_keeps_the_state(fake, device):
    with pytest.raises(tango.DevFailed) as raised:
        device.source_power = 30.0
    assert "Data out of range" in raised.value.args[0].desc
    assert device.state() == DevState.ON
    assert fake.source_power == -10.0


def test_instrument_error_during_a_measurement(fake, device):
    fake.history_capacity = 100  # makes NSW report "Out of memory"
    fake.averaging, fake.average_count = True, 3
    device.Acquire()
    wait_until(lambda: device.state() != DevState.MOVING)
    assert device.state() == DevState.ON  # not a communication failure
    assert "The last measurement failed" in device.status()
    assert "Out of memory" in device.status()
    assert not fake.is_sweeping


def test_rf_off_is_named_in_the_status(fake, device):
    fake.rf_output = False
    wait_until(lambda: "RF output is off" in device.status())
    assert device.state() == DevState.ON
