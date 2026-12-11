"""Sweep setting attributes (spec: sweep-settings)."""

from contextlib import ExitStack

import pytest
import tango
from tango import AttrQuality, DevState

from conftest import TEST_CACHE_VALIDITY_S
from fakes import FakeZnl
from helpers import EventLog, wait_until

FREQUENCY_ATTRIBUTES = ("center_frequency", "span", "start_frequency", "stop_frequency")


def write_error(device, name: str, value) -> str:
    """Write `value` and return the description of the DevFailed it raises."""
    with pytest.raises(tango.DevFailed) as raised:
        device.write_attribute(name, value)
    return raised.value.args[0].desc


def wait_for_cache(device, name: str, value):
    wait_until(lambda: device.read_attribute(name).value == value)


# Sweep setting attributes


def test_read_settings(start_device):
    fake = FakeZnl()
    fake.points, fake.if_bandwidth, fake.source_power = 401, 300.0, -20.0
    fake.averaging, fake.average_count, fake.rf_output = True, 7, False
    device = start_device(fake)
    assert device.center_frequency == 1.5e9
    assert device.span == 1e9
    assert (device.start_frequency, device.stop_frequency) == (1e9, 2e9)
    assert (device.points, device.if_bandwidth, device.source_power) == (401, 300, -20)
    assert (device.averaging, device.average_count, device.rf_output) == (
        True,
        7,
        False,
    )


def test_setting_changed_on_the_front_panel(fake, device):
    fake.if_bandwidth = 300.0
    wait_for_cache(device, "if_bandwidth", 300.0)


def test_units(device):
    assert device.get_attribute_config("center_frequency").unit == "Hz"
    assert device.get_attribute_config("source_power").unit == "dBm"


def test_no_sweep_time_attribute(device):
    assert "sweep_time" not in device.get_attribute_list()


# Values are read back


def test_if_bandwidth_rounded(device):
    device.if_bandwidth = 1.1
    assert device.if_bandwidth == 1.5


def test_frequency_outside_the_range(fake, device):
    assert "Data out of range" in write_error(device, "stop_frequency", 25e9)
    assert device.stop_frequency == 2e9
    assert device.state() == DevState.ON


def test_center_near_the_upper_limit(device):
    device.center_frequency = 19.9e9
    assert device.center_frequency == 19.9e9
    assert (device.start_frequency, device.stop_frequency) == (19.8e9, 20e9)


# Coupled frequency attributes


def test_write_center(device):
    with ExitStack() as stack:
        logs = [
            stack.enter_context(EventLog(device, name)) for name in FREQUENCY_ATTRIBUTES
        ]
        device.center_frequency = 3e9
        wait_until(lambda: all(log.values for log in logs))
    assert device.span == 1e9
    assert (device.start_frequency, device.stop_frequency) == (2.5e9, 3.5e9)
    values = {log.attribute: log.values[-1] for log in logs}
    assert values == {
        "center_frequency": 3e9,
        "span": 1e9,
        "start_frequency": 2.5e9,
        "stop_frequency": 3.5e9,
    }


def test_write_start(device):
    device.start_frequency = 1.5e9
    assert device.stop_frequency == 2e9
    assert device.center_frequency == 1.75e9
    assert device.span == 0.5e9


# Value ranges


@pytest.mark.parametrize(
    "name, value, allowed",
    [
        ("points", 200000, "1 to 100001"),
        ("points", 0, "1 to 100001"),
        ("if_bandwidth", 600e3, "1 to 500000 Hz"),
        ("average_count", 1001, "1 to 1000"),
    ],
)
def test_value_out_of_range(fake, device, name, value, allowed):
    before = device.read_attribute(name).value
    assert allowed in write_error(device, name, value)
    assert device.read_attribute(name).value == before


# Cache


def test_stale_value_during_a_pause(fake, device):
    fake.hold()
    wait_until(lambda: device.read_attribute("center_frequency").quality
               == AttrQuality.ATTR_WARNING)  # fmt: skip
    reading = device.read_attribute("center_frequency")
    assert reading.value == 1.5e9
    assert reading.quality == AttrQuality.ATTR_WARNING
    fake.release()
    wait_until(lambda: device.read_attribute("center_frequency").quality
               == AttrQuality.ATTR_VALID)  # fmt: skip


def test_fresh_value_is_valid(device):
    assert device.read_attribute("points").quality == AttrQuality.ATTR_VALID
    assert TEST_CACHE_VALIDITY_S < 1


def test_write_while_the_instrument_pauses(fake, device):
    fake.hold()
    wait_until(lambda: device.read_attribute("points").quality
               == AttrQuality.ATTR_WARNING)  # fmt: skip
    assert "busy" in write_error(device, "source_power", -20.0)
    fake.release()
    wait_until(lambda: device.read_attribute("points").quality
               == AttrQuality.ATTR_VALID)  # fmt: skip
    assert fake.source_power == -10.0


# Averaging memory limit


def test_too_many_averages_at_the_maximum_number_of_points(start_device):
    fake = FakeZnl()
    fake.averaging, fake.points = True, 100001
    device = start_device(fake)
    message = write_error(device, "average_count", 700)
    assert "60000000" in message
    assert "average_count 599" in message
    assert device.average_count == 10


def test_too_many_points_for_the_average_count(start_device):
    fake = FakeZnl()
    fake.averaging, fake.average_count = True, 1000
    device = start_device(fake)
    assert "points 60000" in write_error(device, "points", 100001)


def test_limit_applies_when_averaging_is_switched_on(start_device):
    fake = FakeZnl()
    fake.points = 100001
    device = start_device(fake)
    device.average_count = 1000  # averaging off: allowed
    assert device.average_count == 1000
    assert "60000000" in write_error(device, "averaging", True)
    assert device.averaging is False


# No memorized settings


def test_restart_keeps_instrument_settings(fake, start_device):
    device = start_device(fake)
    device.center_frequency = 3e9
    fake.start_frequency, fake.stop_frequency = 7e9, 8e9  # changed while stopped
    device.init()
    assert device.center_frequency == 7.5e9


# RF output


def test_measure_with_rf_off(fake, device):
    device.rf_output = False
    assert fake.rf_output is False
    assert "RF output is off" in device.status()
    with EventLog(device, "s21_db") as log:
        device.Acquire()
        wait_until(lambda: fake.is_sweeping)
        fake.advance_sweeps(1)
        wait_until(lambda: log.values)
    assert "RF output is off" in device.status()


def test_calibration_active_is_read_only(device):
    with pytest.raises(tango.DevFailed):
        device.write_attribute("calibration_active", True)


# Writes while measuring (7.2)


def test_write_during_acquire(fake, device):
    fake.averaging, fake.average_count = True, 3
    wait_for_cache(device, "averaging", True)
    device.Acquire()
    wait_until(lambda: fake.is_sweeping)
    assert "Acquire measurement is running" in write_error(
        device, "source_power", -20.0
    )
    assert fake.source_power == -10.0
    assert device.state() == DevState.MOVING
    fake.advance_sweeps(3)
    wait_until(lambda: device.state() == DevState.ON)
    assert device.passes_done == 3


def test_write_during_free_run(fake, device):
    fake.averaging, fake.average_count = True, 3
    wait_for_cache(device, "averaging", True)
    with EventLog(device, "frequency") as log:
        device.StartFreeRun()
        wait_until(lambda: fake.is_sweeping)
        fake.advance_sweeps(1)
        wait_until(lambda: len(log.values) == 1)
        device.center_frequency = 3e9
        assert device.state() == DevState.MOVING
        wait_until(lambda: fake.is_sweeping and fake.sweeps_in_group == 0)
        fake.advance_sweeps(1)
        wait_until(lambda: len(log.values) == 2)
        device.Stop()
    assert log.values[0][0] == 1e9
    assert log.values[1][0] == 2.5e9  # the new range
    assert device.passes_done == 1  # the old group got no final pass
