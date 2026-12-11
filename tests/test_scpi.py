"""RohdeSchwarzInstrument against the fake ZNL20 (design D2 to D4, D7)."""

import numpy as np
import pytest

from fakes import IDN, FakeVisaResource
from tango_rohdeschwarz_vna.scpi import (
    S11_TRACE,
    S21_TRACE,
    CommunicationError,
    HardwareFlag,
    InstrumentError,
    RohdeSchwarzInstrument,
    setup_commands,
)


def run_group(fake, instrument, sweeps: int):
    instrument.start_group(sweeps)
    fake.advance_sweeps(sweeps)


def test_identify(instrument):
    assert instrument.identify() == IDN


def test_setup_sends_the_init_sequence_without_reset(fake, instrument):
    instrument.setup_channel()
    sent = [command for command in fake.log if command != "SYST:ERR?"]
    assert sent[: len(setup_commands())] == setup_commands()
    assert "*RST" not in fake.log


def test_setup_replaces_the_channel_1_traces(fake, instrument):
    fake.traces[1] = {"Trc1": "S22", "Mem1": "S21"}
    instrument.setup_channel()
    assert fake.traces[1] == {S21_TRACE: "S21", S11_TRACE: "S11"}
    assert fake.window_traces == {1: S21_TRACE, 2: S11_TRACE}
    assert fake.display_update
    assert fake.average_mode == "RED"
    assert not fake.is_continuous


def test_setup_leaves_settings_calibration_and_channel_2(fake, instrument):
    fake.traces[2] = {"Trc2": "S22"}
    fake.calibration_active = True
    before = instrument.read_settings()
    instrument.setup_channel()
    assert instrument.read_settings() == before
    assert fake.traces[2] == {"Trc2": "S22"}


def test_read_settings(fake, instrument):
    fake.if_bandwidth = 300.0
    settings = instrument.read_settings()
    assert settings["if_bandwidth"] == 300.0
    assert settings["center_frequency"] == 1.5e9
    assert settings["points"] == 201
    assert settings["rf_output"] is True
    assert settings["calibration_active"] is False


def test_write_sends_the_scpi_value(fake, instrument):
    instrument.write_setting("source_power", -20)
    instrument.write_setting("averaging", True)
    assert "SOUR1:POW -20.0" in fake.log
    assert "SENS1:AVER ON" in fake.log
    assert fake.source_power == -20.0


def test_read_back_shows_the_rounded_value(instrument):
    instrument.write_setting("if_bandwidth", 1.1)
    assert instrument.read_setting("if_bandwidth") == 1.5


def test_rejected_write_raises_the_instrument_error(fake, instrument):
    with pytest.raises(InstrumentError, match="-222"):
        instrument.write_setting("source_power", 30)
    assert fake.source_power == -10.0


def test_calibration_is_read_only(instrument):
    with pytest.raises(ValueError):
        instrument.write_setting("calibration_active", True)


def test_timeout_scales_with_points(fake):
    resource = FakeVisaResource(fake)
    instrument = RohdeSchwarzInstrument(resource)
    fake.points = 100001
    instrument.read_setting("points")
    assert resource.timeout == pytest.approx(15000.1)


def test_group_with_history(fake, instrument):
    instrument.setup_channel()
    fake.averaging = True
    instrument.start_group(4)
    fake.advance_sweeps(2)
    assert instrument.sweeps_done() == 2
    assert not instrument.is_group_done()
    second = instrument.history_sweep(S11_TRACE, 2)
    assert np.allclose(second, fake.history[S11_TRACE][1])
    fake.advance_sweeps(2)
    assert instrument.is_group_done()
    final = instrument.averaged_trace(S21_TRACE)
    assert np.allclose(final, instrument.history_sweep(S21_TRACE, 4))
    assert final.shape == (201,)


def test_start_group_clears_the_average(fake, instrument):
    instrument.setup_channel()
    fake.averaging = True
    run_group(fake, instrument, 2)
    run_group(fake, instrument, 2)
    assert fake._averaged_sweeps == 2
    assert "SENS1:AVER:CLE" in fake.log


def test_single_sweep_has_no_sweep_count(fake, instrument):
    instrument.setup_channel()
    run_group(fake, instrument, 1)
    assert instrument.is_group_done()
    with pytest.raises(InstrumentError, match="-221"):
        instrument.sweeps_done()


def test_out_of_memory_is_an_instrument_error(fake, instrument):
    instrument.setup_channel()
    fake.points = 100001
    instrument.start_group(700)
    with pytest.raises(InstrumentError, match="Out of memory"):
        instrument.sweeps_done()


def test_missing_history_entry_is_an_instrument_error(fake, instrument):
    instrument.setup_channel()
    instrument.start_group(3)
    with pytest.raises(InstrumentError, match="-222"):
        instrument.history_sweep(S21_TRACE, 1)


def test_stimulus(fake, instrument):
    np.testing.assert_allclose(instrument.stimulus(), np.linspace(1e9, 2e9, 201))


def test_stop_group_stops_the_sweeps(fake, instrument):
    instrument.setup_channel()
    instrument.start_group(5)
    fake.advance_sweeps(1)
    instrument.stop_group()
    fake.advance_sweeps(4)
    assert not fake.is_sweeping
    assert fake.log[-4:] == [
        "INIT1:CONT ON",
        "SYST:ERR?",
        "INIT1:CONT OFF",
        "SYST:ERR?",
    ]


def test_hardware_flags(fake, instrument):
    fake.inject_hardware_flags(HardwareFlag.RECEIVER_OVERLOAD)
    assert instrument.hardware_flags() == HardwareFlag.RECEIVER_OVERLOAD
    assert instrument.hardware_flags() == HardwareFlag(0)


def test_lost_connection_is_a_communication_error(fake, instrument):
    fake.disconnect()
    with pytest.raises(CommunicationError):
        instrument.identify()


def test_no_answer_within_the_timeout_is_a_communication_error(fake):
    resource = FakeVisaResource(fake)
    instrument = RohdeSchwarzInstrument(resource)
    resource.timeout = 50
    fake.hold()
    with pytest.raises(CommunicationError):
        instrument.identify()


def test_open_unreachable_resource():
    with pytest.raises(CommunicationError, match="TCPIP::192.0.2.1::hislip0"):
        RohdeSchwarzInstrument.open("TCPIP::192.0.2.1::hislip0")
