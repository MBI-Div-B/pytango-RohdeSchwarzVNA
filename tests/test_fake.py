"""The fake ZNL20 behaves like the bench probe found the real one."""

import numpy as np
import pytest
from pyvisa import util

from fakes import DATA_OUT_OF_RANGE, NO_ERROR, OUT_OF_MEMORY, SETTINGS_CONFLICT


def query(fake, command: str) -> str:
    return fake.handle(command)


def history(fake, sweep: int) -> np.ndarray:
    block = fake.handle(f"CALC1:DATA:NSW:FIRS? SDAT, {sweep}")
    return util.from_ieee_block(block, "d", False, np.array).view(np.complex128)


def start_group(fake, sweeps: int):
    for command in [f"SENS1:SWE:COUN {sweeps}", "*CLS", "INIT1", "*OPC"]:
        fake.handle(command)


def test_center_write_keeps_span(fake):
    fake.handle("SENS1:FREQ:CENT 3e9")
    assert (fake.start_frequency, fake.stop_frequency) == (2.5e9, 3.5e9)
    assert query(fake, "SENS1:FREQ:SPAN?") == "1000000000"


def test_start_write_keeps_stop(fake):
    fake.handle("SENS1:FREQ:STAR 1.5e9")
    assert fake.stop_frequency == 2e9
    assert fake.center_frequency == 1.75e9


def test_start_above_stop_moves_stop(fake):
    fake.handle("SENS1:FREQ:STAR 3e9")
    assert fake.stop_frequency == 3e9 + 1


def test_stop_below_start_moves_start(fake):
    fake.handle("SENS1:FREQ:STOP 0.5e9")
    assert fake.start_frequency == 0.5e9 - 1


def test_center_near_the_limit_shrinks_the_span(fake):
    fake.handle("SENS1:FREQ:CENT 19.9e9")
    assert (fake.start_frequency, fake.stop_frequency) == (19.8e9, 20e9)


def test_wide_span_moves_the_center(fake):
    fake.handle("SENS1:FREQ:SPAN 19e9")
    assert (fake.start_frequency, fake.stop_frequency) == (5e3, 19e9 + 5e3)


@pytest.mark.parametrize(
    "command",
    [
        "SENS1:FREQ:STOP 25e9",
        "SENS1:FREQ:STAR 1e3",
        "SENS1:FREQ:CENT 25e9",
        "SENS1:FREQ:SPAN 30e9",
    ],
)
def test_frequency_outside_the_range_is_rejected(fake, command):
    fake.handle(command)
    assert (fake.start_frequency, fake.stop_frequency) == (1e9, 2e9)
    assert query(fake, "SYST:ERR?") == DATA_OUT_OF_RANGE


@pytest.mark.parametrize(
    "requested, expected", [(1.1, 1.5), (1, 1), (8, 10), (450e3, 500e3)]
)
def test_if_bandwidth_rounds_up_to_the_next_step(fake, requested, expected):
    fake.handle(f"SENS1:BAND {requested}")
    assert fake.if_bandwidth == expected


def test_value_out_of_range_queues_an_error(fake):
    fake.handle("SENS1:SWE:POIN 200000")
    assert fake.points == 201
    assert query(fake, "SYST:ERR?") == DATA_OUT_OF_RANGE
    assert query(fake, "SYST:ERR?") == NO_ERROR


def test_unknown_command_queues_an_error_and_gets_no_answer(fake):
    assert fake.handle("SENS1:BOGUS?") is None
    assert query(fake, "SYST:ERR?").startswith("-113")


def test_cls_empties_the_error_queue(fake):
    fake.handle("SENS1:SWE:POIN 0")
    fake.handle("*CLS")
    assert query(fake, "SYST:ERR?") == NO_ERROR


def test_operation_complete_is_set_at_the_end_of_the_group(fake):
    start_group(fake, 3)
    fake.advance_sweeps(2)
    assert query(fake, "CALC1:DATA:NSW:COUN?") == "2"
    assert query(fake, "*ESR?") == "0"
    fake.advance_sweeps(1)
    assert query(fake, "*ESR?") == "1"
    assert query(fake, "*ESR?") == "0"  # reading clears it


def test_no_sweeps_after_the_group(fake):
    start_group(fake, 2)
    fake.advance_sweeps(5)
    assert query(fake, "CALC1:DATA:NSW:COUN?") == "2"


def test_history_holds_the_running_average(fake):
    fake.averaging = True
    start_group(fake, 3)
    fake.advance_sweeps(3)
    raw_first = history(fake, 1)
    assert np.allclose(history(fake, 3), fake.displayed_trace("Trc1"))
    assert not np.allclose(history(fake, 2), raw_first)


def test_average_continues_without_clear(fake):
    fake.averaging = True
    start_group(fake, 2)
    fake.advance_sweeps(2)
    start_group(fake, 2)
    fake.advance_sweeps(1)
    assert fake._averaged_sweeps == 3
    fake.handle("SENS1:AVER:CLE")
    assert fake._averaged_sweeps == 0


def test_history_needs_more_than_one_sweep(fake):
    start_group(fake, 1)
    assert query(fake, "CALC1:DATA:NSW:COUN?") == ""
    assert query(fake, "SYST:ERR?") == SETTINGS_CONFLICT


def test_history_beyond_capacity_is_out_of_memory(fake):
    fake.points = 100001
    start_group(fake, 700)
    assert query(fake, "CALC1:DATA:NSW:COUN?") == ""
    assert query(fake, "SYST:ERR?") == OUT_OF_MEMORY


def test_history_entry_not_yet_measured(fake):
    start_group(fake, 3)
    fake.advance_sweeps(1)
    assert fake.handle("CALC1:DATA:NSW:FIRS? SDAT, 2") == ""
    assert query(fake, "SYST:ERR?") == DATA_OUT_OF_RANGE


def test_device_clear_does_not_stop_the_sweeps(fake):
    start_group(fake, 5)
    fake.device_clear()
    fake.advance_sweeps(2)
    assert query(fake, "CALC1:DATA:NSW:COUN?") == "2"
    assert query(fake, "*ESR?") == "0"  # the pending *OPC was discarded


def test_continuous_toggle_stops_the_group(fake):
    start_group(fake, 5)
    fake.advance_sweeps(1)
    fake.handle("INIT1:CONT ON")
    fake.handle("INIT1:CONT OFF")
    fake.advance_sweeps(3)
    assert not fake.is_sweeping
    assert query(fake, "CALC1:DATA:NSW:COUN?") == "0"
