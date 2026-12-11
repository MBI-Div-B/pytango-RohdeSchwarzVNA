"""InstrumentWorker against the fake ZNL20 (design D5 to D8)."""

import threading
import time

import numpy as np
import pytest

from fakes import connect
from helpers import FastWorker, wait_until
from tango_rohdeschwarz_vna.acquisition import (
    BusyError,
    MeasurementRunningError,
    Mode,
)
from tango_rohdeschwarz_vna.scpi import (
    S11_TRACE,
    S21_TRACE,
    CommunicationError,
    HardwareFlag,
    InstrumentError,
)


class Recorder:
    """Collects what the worker reports through its callbacks."""

    def __init__(self):
        self.group_starts = []
        self.passes = []
        self.run_ends = []
        self.failures = []
        self.lock = threading.Lock()

    def on_group_start(self, passes_total):
        with self.lock:
            self.group_starts.append(passes_total)

    def on_pass(self, data):
        with self.lock:
            self.passes.append(data)

    def on_run_end(self, flags, error):
        with self.lock:
            self.run_ends.append((flags, error))

    def on_failure(self, message):
        with self.lock:
            self.failures.append(message)

    def pass_numbers(self) -> list[int]:
        return [data.number for data in self.passes]


@pytest.fixture
def recorder():
    return Recorder()


@pytest.fixture
def worker(fake, recorder):
    instrument = connect(fake)
    instrument.setup_channel()
    worker = FastWorker(instrument, recorder)
    yield worker
    if not recorder.failures:
        worker.close()


def averaging(fake, count: int):
    fake.averaging = True
    fake.average_count = count


def run_sweeps(fake, recorder, count: int):
    """Advance the fake one sweep at a time, each time waiting for the pass."""
    for _ in range(count):
        wait_until(lambda: fake.is_sweeping)
        published = len(recorder.passes)
        fake.advance_sweeps(1)
        wait_until(lambda: len(recorder.passes) > published)


# 5.1


def test_cache_is_filled_at_start(worker):
    assert worker.cached("points").value == 201
    assert worker.cached("calibration_active").value is False


def test_cache_follows_front_panel_changes(fake, worker):
    fake.if_bandwidth = 300.0
    wait_until(lambda: worker.cached("if_bandwidth").value == 300.0)
    assert worker.cached("if_bandwidth").age() < 1


def test_single_sweep(fake, recorder, worker):
    worker.start(Mode.SINGLE)
    run_sweeps(fake, recorder, 1)
    wait_until(lambda: recorder.run_ends)
    (data,) = recorder.passes
    assert (data.number, data.passes_total, data.is_final) == (1, 1, True)
    assert np.array_equal(data.s21, fake.displayed_trace(S21_TRACE))
    np.testing.assert_allclose(data.frequency, fake.stimulus())
    assert recorder.run_ends == [(HardwareFlag(0), None)]
    assert fake.sweep_count == 1


def test_passes_of_an_averaging_group(fake, recorder, worker):
    averaging(fake, 4)
    worker.start(Mode.SINGLE)
    run_sweeps(fake, recorder, 4)
    wait_until(lambda: recorder.run_ends)
    assert recorder.pass_numbers() == [1, 2, 3, 4]
    assert [data.is_final for data in recorder.passes] == [False] * 3 + [True]
    for data, history in zip(recorder.passes[:3], fake.history[S11_TRACE]):
        assert np.array_equal(data.s11, history)


def test_final_pass_is_the_instrument_average(fake, recorder, worker):
    averaging(fake, 3)
    worker.start(Mode.SINGLE)
    run_sweeps(fake, recorder, 3)
    final = recorder.passes[-1]
    assert np.allclose(final.s21, fake.displayed_trace(S21_TRACE))
    assert np.allclose(final.s11, fake.displayed_trace(S11_TRACE))


def test_passes_missed_between_polls_are_published(fake, recorder, worker):
    averaging(fake, 4)
    worker.start(Mode.SINGLE)
    wait_until(lambda: fake.is_sweeping)
    fake.advance_sweeps(4)
    wait_until(lambda: recorder.run_ends)
    assert recorder.pass_numbers() == [1, 2, 3, 4]


def test_groups_are_independent(fake, recorder, worker):
    averaging(fake, 2)
    for run in range(1, 3):
        worker.start(Mode.SINGLE)
        run_sweeps(fake, recorder, 2)
        wait_until(lambda: len(recorder.run_ends) == run)
    assert fake._averaged_sweeps == 2  # the average restarted


def test_hardware_flags_are_reported(fake, recorder, worker):
    averaging(fake, 2)
    worker.start(Mode.SINGLE)
    run_sweeps(fake, recorder, 1)
    fake.inject_hardware_flags(HardwareFlag.RECEIVER_OVERLOAD)
    run_sweeps(fake, recorder, 1)
    wait_until(lambda: recorder.run_ends)
    assert recorder.passes[0].hardware_flags == HardwareFlag(0)
    assert recorder.passes[1].hardware_flags == HardwareFlag.RECEIVER_OVERLOAD
    assert recorder.run_ends == [(HardwareFlag.RECEIVER_OVERLOAD, None)]


def test_flags_start_empty_for_each_measurement(fake, recorder, worker):
    fake.inject_hardware_flags(HardwareFlag.POWER_UNLEVELED)
    worker.start(Mode.SINGLE)
    run_sweeps(fake, recorder, 1)
    worker.start(Mode.SINGLE)
    wait_until(lambda: len(recorder.run_ends) == 1)
    run_sweeps(fake, recorder, 1)
    wait_until(lambda: len(recorder.run_ends) == 2)
    assert recorder.run_ends[1] == (HardwareFlag(0), None)


def test_free_run_repeats_groups(fake, recorder, worker):
    averaging(fake, 2)
    worker.start(Mode.FREE_RUN)
    run_sweeps(fake, recorder, 5)
    assert recorder.pass_numbers() == [1, 2, 1, 2, 1]
    assert recorder.group_starts == [2, 2, 2]
    assert not recorder.run_ends
    wait_until(lambda: fake.is_sweeping)


def test_communication_failure_mid_group(fake, recorder, worker):
    averaging(fake, 3)
    worker.start(Mode.SINGLE)
    run_sweeps(fake, recorder, 1)
    fake.disconnect()
    wait_until(lambda: recorder.failures)
    assert "VI_ERROR_CONN_LOST" in recorder.failures[0]
    assert recorder.pass_numbers() == [1]
    with pytest.raises(CommunicationError):
        worker.start(Mode.SINGLE)


def test_instrument_error_ends_the_measurement(fake, recorder, worker):
    averaging(fake, 700)
    fake.points = 100001
    worker.start(Mode.SINGLE)
    wait_until(lambda: recorder.run_ends)
    flags, error = recorder.run_ends[0]
    assert "Out of memory" in error
    assert not fake.is_sweeping


# 5.2


def test_stop_mid_group(fake, recorder, worker):
    averaging(fake, 4)
    worker.start(Mode.SINGLE)
    run_sweeps(fake, recorder, 1)
    worker.stop()
    wait_until(lambda: recorder.run_ends)
    fake.advance_sweeps(3)
    time.sleep(0.05)
    assert recorder.pass_numbers() == [1]
    assert not fake.is_sweeping


def test_no_pass_published_after_stop_returns(fake, recorder, worker):
    averaging(fake, 4)
    worker.start(Mode.FREE_RUN)
    run_sweeps(fake, recorder, 1)
    fake.hold()  # the worker cannot stop the instrument yet
    worker.stop()
    published = len(recorder.passes)
    fake.release()
    fake.advance_sweeps(3)
    wait_until(lambda: recorder.run_ends)
    assert len(recorder.passes) == published


def test_stop_while_idle(recorder, worker):
    worker.stop()
    time.sleep(0.05)
    assert not recorder.run_ends


def test_write_while_idle_returns_the_read_back(fake, worker):
    settings = worker.write("if_bandwidth", 1.1)
    assert settings["if_bandwidth"] == 1.5
    assert worker.cached("if_bandwidth").value == 1.5


def test_write_returns_the_coupled_range(worker):
    settings = worker.write("center_frequency", 3e9)
    assert (settings["start_frequency"], settings["stop_frequency"]) == (2.5e9, 3.5e9)
    assert worker.cached("span").value == 1e9


def test_rejected_write_raises_the_instrument_error(worker):
    with pytest.raises(InstrumentError, match="-222"):
        worker.write("source_power", 30)


def test_write_during_free_run_restarts_the_group(fake, recorder, worker):
    averaging(fake, 3)
    worker.start(Mode.FREE_RUN)
    run_sweeps(fake, recorder, 1)
    worker.write("center_frequency", 3e9)
    run_sweeps(fake, recorder, 1)
    assert recorder.pass_numbers() == [1, 1]  # the old group got no final pass
    assert recorder.passes[1].frequency[0] == 2.5e9
    assert "INIT1:CONT ON" in fake.log
    assert not recorder.run_ends


def test_write_during_acquire_is_refused(fake, recorder, worker):
    averaging(fake, 3)
    worker.start(Mode.SINGLE)
    wait_until(lambda: fake.is_sweeping)
    with pytest.raises(MeasurementRunningError):
        worker.write("source_power", -20)
    assert fake.source_power == -10.0


def test_write_while_the_instrument_pauses_is_busy(fake, worker):
    fake.hold()
    # The worker is stuck once its cache refresh is overdue.
    wait_until(lambda: worker.cached("points").age() > 0.05)
    started = time.monotonic()
    with pytest.raises(BusyError):
        worker.write("source_power", -20)
    assert 0.4 < time.monotonic() - started < 1.0
    fake.release()
    time.sleep(0.1)
    assert fake.source_power == -10.0
    assert "SOUR1:POW -20.0" not in fake.log


def test_close_stops_the_group_and_the_session(fake, recorder):
    instrument = connect(fake)
    instrument.setup_channel()
    worker = FastWorker(instrument, recorder)
    averaging(fake, 3)
    worker.start(Mode.FREE_RUN)
    wait_until(lambda: fake.is_sweeping)
    worker.close()
    fake.advance_sweeps(3)
    assert not fake.is_sweeping
    assert not fake.is_continuous
    assert instrument._resource.is_closed


def test_close_makes_no_instrument_calls_after_closing(fake, instrument):
    recorder = Recorder()
    worker = FastWorker(instrument, recorder)
    worker.refresh_interval_s = 0  # a refresh is always due, also at closing
    time.sleep(0.05)
    worker.close()
    assert not worker._thread.is_alive()
    assert recorder.failures == []
