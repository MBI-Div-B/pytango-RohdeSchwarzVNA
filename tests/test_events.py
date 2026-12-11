"""Change events after each pass (spec: trace-acquisition)."""

import threading
from contextlib import ExitStack

import numpy as np
import tango
from tango import DevState

from helpers import EventLog, wait_until
from tango_rohdeschwarz_vna.conversion import magnitude_db
from tango_rohdeschwarz_vna.scpi import S21_TRACE

DATA_ATTRIBUTES = ("frequency", "s21_db", "s21_phase", "s11_db", "s11_phase")


def run_passes(fake, device, count: int, log: EventLog):
    """Start an Acquire of `count` passes, one sweep per received event."""
    fake.averaging, fake.average_count = True, count
    wait_until(lambda: device.average_count == count and device.averaging)
    device.Acquire()
    for received in range(1, count + 1):
        wait_until(lambda: fake.is_sweeping)
        fake.advance_sweeps(1)
        wait_until(lambda: len(log.values) == received)


def test_one_event_per_pass(fake, device):
    with EventLog(device, "s21_db") as log:
        run_passes(fake, device, 3, log)
    wait_until(lambda: device.state() == DevState.ON)
    assert len(log.values) == 3
    expected = [magnitude_db(entry) for entry in fake.history[S21_TRACE]]
    for event, history in zip(log.values[:2], expected):
        np.testing.assert_allclose(event, history)
    final = magnitude_db(fake.displayed_trace(S21_TRACE))
    np.testing.assert_allclose(log.values[2], final)


def test_every_data_attribute_has_events(fake, device):
    with ExitStack() as stack:
        logs = [stack.enter_context(EventLog(device, name)) for name in DATA_ATTRIBUTES]
        with EventLog(device, "s21_db") as pacer:
            run_passes(fake, device, 2, pacer)
        wait_until(lambda: all(len(log.values) == 2 for log in logs))


def test_consistent_set_in_the_callback(fake, device):
    seen = []
    lock = threading.Lock()

    def on_s21(event):
        if event.err:
            return
        reading = (
            len(event.attr_value.value),
            len(device.frequency),
            device.passes_done,
        )
        with lock:
            seen.append(reading)

    event_id = device.subscribe_event("s21_db", tango.EventType.CHANGE_EVENT, on_s21)
    try:
        seen.clear()  # the event sent on subscription
        fake.averaging, fake.average_count = True, 3
        wait_until(lambda: device.average_count == 3 and device.averaging)
        device.Acquire()
        for count in range(1, 4):
            wait_until(lambda: fake.is_sweeping)
            fake.advance_sweeps(1)
            wait_until(lambda: len(seen) == count)
    finally:
        device.unsubscribe_event(event_id)
    assert seen == [(201, 201, 1), (201, 201, 2), (201, 201, 3)]
