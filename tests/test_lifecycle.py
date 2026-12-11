"""Connection, Init and channel 1 setup (spec: device-lifecycle)."""

from tango import DevState

from conftest import FAKE_RESOURCE
from fakes import IDN, FakeZnl
from helpers import wait_until
from tango_rohdeschwarz_vna.scpi import S11_TRACE, S21_TRACE


def test_successful_connection(device):
    assert device.state() == DevState.ON
    assert IDN in device.status()


def test_instrument_unreachable(start_device):
    device = start_device(None)
    assert device.state() == DevState.FAULT
    assert FAKE_RESOURCE in device.status()


def test_instrument_not_answering(start_device):
    fake = FakeZnl()
    fake.disconnect()
    device = start_device(fake)
    assert device.state() == DevState.FAULT
    assert f"{FAKE_RESOURCE} does not answer" in device.status()


def test_wrong_instrument(start_device):
    fake = FakeZnl()
    fake.identification = "Keysight Technologies,N9020B,MY1234,A.33"
    device = start_device(fake)
    assert device.state() == DevState.FAULT
    assert "Keysight Technologies,N9020B" in device.status()


def test_property_missing(start_device):
    device = start_device(FakeZnl(), visa_resource="")
    assert device.state() == DevState.FAULT
    assert "visa_resource must be set" in device.status()


def test_manual_traces_in_channel_1_are_replaced(start_device):
    fake = FakeZnl()
    fake.traces[1] = {"Trc1": "S22", "Mem1": "S21"}
    start_device(fake)
    assert fake.traces[1] == {S21_TRACE: "S21", S11_TRACE: "S11"}
    assert fake.window_traces == {1: S21_TRACE, 2: S11_TRACE}
    assert not fake.is_continuous
    assert fake.average_mode == "RED"
    assert "*RST" not in fake.log


def test_other_channels_untouched(start_device):
    fake = FakeZnl()
    fake.traces[2] = {"Trc2": "S22"}
    start_device(fake)
    assert fake.traces[2] == {"Trc2": "S22"}


def test_calibration_kept_and_shown(start_device):
    fake = FakeZnl()
    fake.calibration_active = True
    device = start_device(fake)
    assert fake.calibration_active
    assert device.calibration_active is True


def test_uncalibrated_channel(device):
    assert device.calibration_active is False


def test_sweep_settings_kept(start_device):
    fake = FakeZnl()
    fake.start_frequency, fake.stop_frequency = 3e9, 4e9
    fake.points, fake.if_bandwidth, fake.source_power = 401, 300.0, -20.0
    fake.averaging, fake.average_count = True, 7
    start_device(fake)
    assert (fake.start_frequency, fake.stop_frequency) == (3e9, 4e9)
    assert (fake.points, fake.if_bandwidth, fake.source_power) == (401, 300.0, -20.0)
    assert (fake.averaging, fake.average_count) == (True, 7)
    writes = [command for command in fake.log if "?" not in command]
    assert not any(command.startswith("SENS1:FREQ") for command in writes)


def test_display_updates_on(fake, device):
    assert fake.display_update


def test_init_during_free_run(fake, device):
    device.StartFreeRun()
    wait_until(lambda: fake.is_sweeping)
    device.init()
    assert device.state() == DevState.ON
    assert not fake.is_sweeping  # the old session stopped its sweeps
    assert not fake.is_continuous  # and left channel 1 in single-sweep mode
    assert "INIT1:CONT ON" in fake.log
