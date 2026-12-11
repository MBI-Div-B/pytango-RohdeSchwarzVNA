"""The instrument worker: the one thread that talks to the instrument.

It serves requests (start, stop, setting writes), runs measurement groups and
publishes each averaging pass, and keeps a cache of the settings that clients
read without waiting for the instrument (design D2, D5 to D8). It knows nothing
about Tango; it reports to a `WorkerListener`.
"""

import queue
import threading
import time
from concurrent.futures import Future
from dataclasses import dataclass
from enum import Enum, auto
from typing import Callable, Protocol

import numpy as np

from .scpi import (
    S11_TRACE,
    S21_TRACE,
    CommunicationError,
    HardwareFlag,
    InstrumentError,
    RohdeSchwarzInstrument,
)

NO_FLAGS = HardwareFlag(0)
CLOSE_TIMEOUT_S = 30.0


class BusyError(Exception):
    """The worker did not take a request in time."""


class MeasurementRunningError(Exception):
    """A request is not allowed while an Acquire measurement runs."""


class Mode(Enum):
    SINGLE = auto()  # one group (Acquire)
    FREE_RUN = auto()  # groups until stopped


@dataclass(frozen=True)
class CachedValue:
    value: object
    refreshed_at: float  # time.monotonic()

    def age(self) -> float:
        return time.monotonic() - self.refreshed_at


@dataclass(frozen=True)
class PassData:
    """Data after pass `number` of a group of `passes_total` sweeps."""

    number: int
    passes_total: int
    frequency: np.ndarray
    s21: np.ndarray  # complex
    s11: np.ndarray  # complex
    hardware_flags: HardwareFlag  # seen since the measurement started

    @property
    def is_final(self) -> bool:
        return self.number == self.passes_total


class WorkerListener(Protocol):
    """What the worker reports. All methods run on the worker thread."""

    def on_group_start(self, passes_total: int):
        """A group starts; not called after `stop()` returned."""

    def on_pass(self, data: PassData):
        """A pass is done; not called after `stop()` returned."""

    def on_run_end(self, flags: HardwareFlag, error: str | None):
        """A measurement ended, with the hardware flags seen during it and
        the instrument's error text if it failed."""

    def on_failure(self, message: str):
        """Communication failed. The worker then stops."""


@dataclass
class Group:
    size: int
    frequency: np.ndarray
    passes_published: int = 0


class InstrumentWorker:
    """Owns a set-up `RohdeSchwarzInstrument` and runs it on its own thread."""

    # Class attributes, so tests can shorten them.
    poll_interval_s = 0.05
    idle_interval_s = 0.2
    refresh_interval_s = 1.0
    write_claim_timeout_s = 0.5

    def __init__(
        self,
        instrument: RohdeSchwarzInstrument,
        listener: WorkerListener,
    ):
        self._instrument = instrument
        self._listener = listener
        self._requests: queue.Queue = queue.Queue()
        self._cache: dict[str, CachedValue] = {}
        self._cache_lock = threading.Lock()
        self._publish_lock = threading.Lock()
        self._is_publishing = False
        self._failure: str | None = None
        self._should_exit = False
        self._mode: Mode | None = None
        self._group: Group | None = None
        self._run_flags = NO_FLAGS
        self._next_refresh = 0.0
        self._refresh_cache()
        self._thread = threading.Thread(target=self._run, name="InstrumentWorker")
        self._thread.daemon = True
        self._thread.start()

    # client side

    def cached(self, name: str) -> CachedValue:
        with self._cache_lock:
            return self._cache[name]

    def start(self, mode: Mode):
        """Start a measurement; the result comes through the callbacks."""
        self._submit(lambda: self._start_run(mode))

    def stop(self):
        """End the measurement. No pass is published after this returns."""
        with self._publish_lock:
            self._is_publishing = False
        self._submit(self._stop_run)

    def write(self, name: str, value) -> dict:
        """Write a setting and return all settings as read back afterwards.

        Raises BusyError if the worker does not take the write within
        `write_claim_timeout_s`; the write is then never applied.
        """
        future = self._submit(lambda: self._apply_write(name, value))
        try:
            return future.result(timeout=self.write_claim_timeout_s)
        except TimeoutError:
            if future.cancel():
                raise BusyError("the instrument is busy, try again") from None
        return future.result()  # taken in time: wait until it is done

    def close(self):
        """Stop any measurement and close the instrument session."""
        if self._failure is not None:
            self._close_instrument()
            return
        self._submit(self._shut_down)
        self._thread.join(CLOSE_TIMEOUT_S)

    def _submit(self, action: Callable) -> Future:
        if self._failure is not None:
            raise CommunicationError(self._failure)
        future = Future()
        self._requests.put((future, action))
        return future

    # worker thread

    def _run(self):
        try:
            self._serve_until_shut_down()
        except CommunicationError as error:
            self._fail(str(error))
        else:
            self._fail_queued_requests("the instrument session is closed")

    def _serve_until_shut_down(self):
        while True:
            self._serve_requests()
            if self._should_exit:
                return  # the session is closed: no more instrument calls
            self._poll_group()
            self._refresh_if_due()

    def _serve_requests(self):
        if self._group is None:
            timeout_s = self.idle_interval_s
        else:
            timeout_s = self.poll_interval_s
        try:
            request = self._requests.get(timeout=timeout_s)
        except queue.Empty:
            return
        self._serve(*request)
        while not self._should_exit and not self._requests.empty():
            self._serve(*self._requests.get())

    def _serve(self, future: Future, action: Callable):
        if not future.set_running_or_notify_cancel():
            return  # cancelled by a client that gave up waiting
        try:
            future.set_result(action())
        except CommunicationError as error:
            future.set_exception(error)
            raise
        except Exception as error:
            future.set_exception(error)

    def _fail(self, message: str):
        self._failure = message
        with self._publish_lock:
            self._is_publishing = False
        self._mode = None
        self._group = None
        self._fail_queued_requests(message)
        self._listener.on_failure(message)

    def _fail_queued_requests(self, message: str):
        while not self._requests.empty():
            future, _ = self._requests.get()
            if future.set_running_or_notify_cancel():
                future.set_exception(CommunicationError(message))

    def _shut_down(self):
        self._should_exit = True
        try:
            self._abandon_group()
        except InstrumentError:
            pass  # closing anyway
        finally:
            self._close_instrument()

    def _close_instrument(self):
        try:
            self._instrument.close()
        except CommunicationError:
            pass  # the session is gone already

    # settings cache

    def _refresh_cache(self) -> dict:
        settings = self._instrument.read_settings()
        now = time.monotonic()
        with self._cache_lock:
            for name, value in settings.items():
                self._cache[name] = CachedValue(value, now)
        self._next_refresh = now + self.refresh_interval_s
        return settings

    def _refresh_if_due(self):
        if time.monotonic() < self._next_refresh:
            return
        try:
            self._refresh_cache()
        except InstrumentError:
            # Values keep aging and are reported stale; try again later.
            self._next_refresh = time.monotonic() + self.refresh_interval_s

    def _apply_write(self, name: str, value) -> dict:
        if self._mode is Mode.SINGLE:
            raise MeasurementRunningError("a measurement is running")
        is_restarting = self._group is not None
        self._abandon_group()
        try:
            self._instrument.write_setting(name, value)
        finally:
            settings = self._refresh_cache()
            if is_restarting:
                self._start_group_or_end_run()
        return settings

    # measurements

    def _start_run(self, mode: Mode):
        if self._mode is not None:
            raise MeasurementRunningError("a measurement is running")
        self._mode = mode
        self._run_flags = NO_FLAGS
        with self._publish_lock:
            self._is_publishing = True
        self._start_group_or_end_run()

    def _stop_run(self):
        if self._mode is None:
            return
        self._abandon_group()
        self._end_run()

    def _end_run(self, error: str | None = None):
        self._mode = None
        self._group = None
        self._listener.on_run_end(self._run_flags, error)

    def _start_group_or_end_run(self):
        try:
            self._start_group()
        except InstrumentError as error:
            self._end_run(str(error))

    def _start_group(self):
        settings = self._refresh_cache()
        size = settings["average_count"] if settings["averaging"] else 1
        self._instrument.start_group(size)
        self._group = Group(size, self._instrument.stimulus())
        with self._publish_lock:
            if self._is_publishing:
                self._listener.on_group_start(size)

    def _abandon_group(self):
        if self._group is None:
            return
        self._group = None
        self._instrument.stop_group()

    def _poll_group(self):
        group = self._group
        if group is None:
            return
        try:
            self._publish_history(group)
            if self._instrument.is_group_done():
                self._finish_group(group)
        except InstrumentError as error:
            self._abandon_group()
            self._end_run(str(error))

    def _publish_history(self, group: Group):
        """Publish passes 1 to N-1 from the history as they finish (D5, D6)."""
        if group.size <= 1:
            return
        count = min(self._instrument.sweeps_done(), group.size - 1)
        for number in range(group.passes_published + 1, count + 1):
            s21 = self._instrument.history_sweep(S21_TRACE, number)
            s11 = self._instrument.history_sweep(S11_TRACE, number)
            self._publish(group, number, s21, s11)

    def _finish_group(self, group: Group):
        # Passes the last poll missed come first; pass N is the displayed average.
        self._publish_history(group)
        s21 = self._instrument.averaged_trace(S21_TRACE)
        s11 = self._instrument.averaged_trace(S11_TRACE)
        self._publish(group, group.size, s21, s11)
        if self._mode is Mode.FREE_RUN:
            self._start_group_or_end_run()
        else:
            self._end_run()

    def _publish(self, group: Group, number: int, s21, s11):
        self._run_flags |= self._instrument.hardware_flags()
        group.passes_published = number
        data = PassData(number, group.size, group.frequency, s21, s11, self._run_flags)
        with self._publish_lock:
            if self._is_publishing:
                self._listener.on_pass(data)
