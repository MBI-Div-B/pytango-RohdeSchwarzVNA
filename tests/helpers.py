"""Helpers shared by the tests."""

import time

import tango

from tango_rohdeschwarz_vna.acquisition import InstrumentWorker

WAIT_TIMEOUT_S = 3.0


def wait_until(condition, timeout_s: float = WAIT_TIMEOUT_S):
    """Poll `condition` until it is true; fail after `timeout_s` seconds."""
    deadline = time.monotonic() + timeout_s
    while not condition():
        if time.monotonic() > deadline:
            raise AssertionError("condition not met in time")
        time.sleep(0.002)


class FastWorker(InstrumentWorker):
    """A worker that polls and refreshes fast enough for tests."""

    poll_interval_s = 0.002
    idle_interval_s = 0.002
    refresh_interval_s = 0.02


class EventLog:
    """Collects change events of one attribute, without the initial event.

    Use as a context manager around the actions that push the events.
    """

    def __init__(self, device, attribute: str):
        self.device = device
        self.attribute = attribute
        self.values = []
        self.errors = []

    def __enter__(self):
        self._id = self.device.subscribe_event(
            self.attribute, tango.EventType.CHANGE_EVENT, self._receive
        )
        self.values.clear()  # the event sent on subscription
        return self

    def __exit__(self, *exc_info):
        self.device.unsubscribe_event(self._id)

    def _receive(self, event):
        if event.err:
            self.errors.append(event.errors)
        else:
            self.values.append(event.attr_value.value)
