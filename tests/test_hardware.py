"""Tests on a real ZNL20 (task 9.1); run with ZNL_RESOURCE set.

They replace the channel 1 traces and change the sweep settings. The
settings are restored when the module ends.
"""

import time

import numpy as np
import pytest
import pyvisa
import tango
from tango import AttrQuality, DevState
from tango.test_context import DeviceTestContext

from conftest import ZNL_RESOURCE
from helpers import EventLog, wait_until
from tango_rohdeschwarz_vna.conversion import interleaved_to_complex, magnitude_db
from tango_rohdeschwarz_vna.device import RohdeSchwarzVNA

pytestmark = pytest.mark.znl

# Restored in this order: span before center keeps the range reachable.
RESTORED_SETTINGS = (
    "SENS1:FREQ:SPAN",
    "SENS1:FREQ:CENT",
    "SENS1:SWE:POIN",
    "SENS1:BAND",
    "SOUR1:POW",
    "OUTP",
    "SENS1:AVER",
    "SENS1:AVER:COUN",
    "SENS1:SWE:COUN",
    "SYST:DISP:UPD",
    "FORM:DATA",
    "INIT1:CONT",
)
VISA_TIMEOUT_MS = 30_000
MEASUREMENT_TIMEOUT_S = 60.0
CLIENT_TIMEOUT_MS = 3000  # the Tango default
PAUSE_POINTS = 100001
FAST_IF_BANDWIDTH = 500e3


def open_session() -> pyvisa.resources.MessageBasedResource:
    session = pyvisa.ResourceManager("@py").open_resource(ZNL_RESOURCE)
    session.timeout = VISA_TIMEOUT_MS
    return session


@pytest.fixture(scope="module")
def restored_instrument():
    """Record the instrument's settings and restore them at the end."""
    session = open_session()
    recorded = {
        header: session.query(f"{header}?").strip() for header in RESTORED_SETTINGS
    }
    session.close()
    yield
    session = open_session()
    for header, value in recorded.items():
        session.write(f"{header} {value}")
    session.query("*OPC?")
    session.close()


@pytest.fixture(scope="module")
def server(restored_instrument):
    properties = {"visa_resource": ZNL_RESOURCE}
    with DeviceTestContext(
        RohdeSchwarzVNA, properties=properties, process=True
    ) as proxy:
        proxy.set_timeout_millis(CLIENT_TIMEOUT_MS)
        yield proxy


@pytest.fixture
def vna(server):
    """The device after Init, with a short, fast sweep."""
    server.init()
    server.points = 201
    server.if_bandwidth = 10e3
    server.center_frequency, server.span = 5e9, 1e9
    server.averaging = False
    return server


def averaging(vna, count: int):
    vna.average_count = count
    vna.averaging = True


def wait_until_idle(vna):
    wait_until(lambda: vna.state() != DevState.MOVING, MEASUREMENT_TIMEOUT_S)


def instrument_trace(trace: str) -> np.ndarray:
    """The averaged trace, read through a session of its own."""
    session = open_session()
    try:
        values = session.query_binary_values(
            f"CALC1:DATA:TRAC? '{trace}', SDAT", datatype="d", container=np.array
        )
    finally:
        session.close()
    return interleaved_to_complex(values)


# Init and settings


def test_init(vna):
    assert vna.state() == DevState.ON
    identification = vna.status().splitlines()[0].upper()
    assert "ROHDE" in identification and "ZNL" in identification


def test_settings_read_back(vna):
    vna.if_bandwidth = 1100
    assert vna.if_bandwidth == 1500
    vna.center_frequency = 19.9e9
    assert (vna.start_frequency, vna.stop_frequency) == (19.8e9, 20e9)
    with pytest.raises(tango.DevFailed, match="out of range"):
        vna.stop_frequency = 25e9
    vna.points = 401
    assert vna.points == 401


# Acquire


@pytest.mark.parametrize("count", [1, 5])
def test_acquire_with_events(vna, count):
    averaging(vna, count)
    with EventLog(vna, "passes_done") as passes, EventLog(vna, "s21_db") as s21:
        vna.Acquire()
        wait_until_idle(vna)
        wait_until(lambda: len(s21.values) == count)
    assert vna.state() == DevState.ON
    assert [value for value in passes.values if value] == list(range(1, count + 1))
    expected = magnitude_db(instrument_trace("Trc_S21"))
    np.testing.assert_allclose(s21.values[-1], expected)
    np.testing.assert_allclose(vna.s21_db, expected)
    assert len(vna.frequency) == 201


def test_stop_mid_group(vna):
    averaging(vna, 50)
    with EventLog(vna, "s21_db") as s21:
        vna.Acquire()
        wait_until(lambda: len(s21.values) >= 2, MEASUREMENT_TIMEOUT_S)
        vna.Stop()  # returns at once; MOVING until the instrument has stopped
        received = len(s21.values)
        wait_until_idle(vna)
        assert vna.state() == DevState.ON
        time.sleep(1.0)
        assert len(s21.values) == received
    assert vna.passes_done < 50
    averaging(vna, 2)
    vna.Acquire()  # the instrument is ready again
    wait_until_idle(vna)
    assert vna.passes_done == 2


# Free run


def test_free_run_with_a_center_write(vna):
    averaging(vna, 3)
    with EventLog(vna, "frequency") as frequency:
        vna.StartFreeRun()
        wait_until(lambda: len(frequency.values) >= 4, MEASUREMENT_TIMEOUT_S)
        vna.center_frequency = 8e9
        received = len(frequency.values)
        wait_until(lambda: len(frequency.values) > received + 1, MEASUREMENT_TIMEOUT_S)
        vna.Stop()
    assert frequency.values[0][0] == 4.5e9
    assert frequency.values[-1][0] == 7.5e9
    wait_until_idle(vna)
    assert vna.state() == DevState.ON


# Preparation pause


def test_reads_during_the_preparation_pause(vna):
    vna.if_bandwidth = FAST_IF_BANDWIDTH
    vna.points = PAUSE_POINTS
    vna.Acquire()
    qualities = []
    while vna.state() == DevState.MOVING:
        started = time.monotonic()
        qualities.append(vna.read_attribute("center_frequency").quality)
        assert time.monotonic() - started < 0.5
        time.sleep(0.2)
    assert AttrQuality.ATTR_WARNING in qualities
    assert vna.state() == DevState.ON
    assert len(vna.s21_db) == PAUSE_POINTS
    wait_until(
        lambda: vna.read_attribute("center_frequency").quality == AttrQuality.ATTR_VALID
    )
