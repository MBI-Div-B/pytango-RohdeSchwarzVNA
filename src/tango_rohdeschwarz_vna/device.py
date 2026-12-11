"""Tango device server for the Rohde & Schwarz ZNL20 vector network analyzer.

Channel 1 of the instrument measures S21 and S11. The `InstrumentWorker` owns
all instrument I/O; this module maps it to Tango attributes, commands, state,
status and events (design D9).
"""

import queue
import threading
import time
from dataclasses import dataclass, field

import numpy as np
import tango
from tango import AttrQuality, AttrWriteType, DevState
from tango.server import Device, attribute, command, device_property

from .acquisition import (
    NO_FLAGS,
    BusyError,
    CachedValue,
    InstrumentWorker,
    MeasurementRunningError,
    Mode,
    PassData,
)
from .conversion import magnitude_db, phase_deg
from .scpi import (
    CommunicationError,
    HardwareFlag,
    InstrumentError,
    RohdeSchwarzInstrument,
)

MAX_POINTS = 100001
# The instrument runs out of sweep history memory above about 6.3e7
# points x sweeps (design.md, Bench results); the device keeps a margin.
MAX_HISTORY_POINTS = 60_000_000
HISTORY_SETTINGS = ("points", "average_count", "averaging")
FREQUENCY_SETTINGS = ("center_frequency", "span", "start_frequency", "stop_frequency")
DATA_ATTRIBUTES = ("frequency", "s21_db", "s21_phase", "s11_db", "s11_phase")
QUALITY_PROBLEMS = {
    HardwareFlag.RECEIVER_OVERLOAD: "receiver overload",
    HardwareFlag.POWER_UNLEVELED: "unleveled source power",
}
QUALITY_FLAGS = HardwareFlag.RECEIVER_OVERLOAD | HardwareFlag.POWER_UNLEVELED
NOT_CONNECTED_STATES = (DevState.FAULT, DevState.INIT)
MODE_TEXT = {Mode.SINGLE: "Acquire running", Mode.FREE_RUN: "Free run"}
STOP_PUBLISHING = None


class StartupError(Exception):
    pass


@dataclass(frozen=True)
class SettingAttribute:
    """A channel 1 setting exposed as a Tango attribute (spec: sweep-settings)."""

    name: str
    dtype: type
    unit: str
    label: str
    min_value: float | None = None
    max_value: float | None = None
    is_writable: bool = True

    def check_range(self, value):
        if self.min_value is None or self.min_value <= value <= self.max_value:
            return
        allowed = f"{self.min_value:g} to {self.max_value:g} {self.unit}".strip()
        fail("OutOfRange", f"{self.name} must be {allowed}, not {value:g}")


SETTING_ATTRIBUTES = [
    SettingAttribute("center_frequency", float, "Hz", "center frequency"),
    SettingAttribute("span", float, "Hz", "span"),
    SettingAttribute("start_frequency", float, "Hz", "start frequency"),
    SettingAttribute("stop_frequency", float, "Hz", "stop frequency"),
    SettingAttribute("points", int, "", "number of points", 1, MAX_POINTS),
    SettingAttribute("if_bandwidth", float, "Hz", "IF bandwidth", 1, 500e3),
    SettingAttribute("source_power", float, "dBm", "source power"),
    SettingAttribute("rf_output", bool, "", "RF output on"),
    SettingAttribute("averaging", bool, "", "averaging on"),
    SettingAttribute("average_count", int, "", "sweeps per average", 1, 1000),
    SettingAttribute(
        "calibration_active", bool, "", "calibration active", is_writable=False
    ),
]


def _empty() -> np.ndarray:
    return np.zeros(0)


@dataclass(frozen=True)
class Traces:
    """The data attributes of one pass, in Tango units."""

    frequency: np.ndarray = field(default_factory=_empty)
    s21_db: np.ndarray = field(default_factory=_empty)
    s21_phase: np.ndarray = field(default_factory=_empty)
    s11_db: np.ndarray = field(default_factory=_empty)
    s11_phase: np.ndarray = field(default_factory=_empty)

    @classmethod
    def from_pass(cls, data: PassData) -> "Traces":
        return cls(
            frequency=data.frequency,
            s21_db=magnitude_db(data.s21),
            s21_phase=phase_deg(data.s21),
            s11_db=magnitude_db(data.s11),
            s11_phase=phase_deg(data.s11),
        )

    def values(self) -> dict[str, np.ndarray]:
        return {name: getattr(self, name) for name in DATA_ATTRIBUTES}


def fail(reason: str, message: str):
    tango.Except.throw_exception(reason, message, "RohdeSchwarzVNA")


def is_znl(identification: str) -> bool:
    upper = identification.upper()
    return "ROHDE" in upper and "ZNL" in upper


def quality_text(flags: HardwareFlag) -> str:
    return ", ".join(text for flag, text in QUALITY_PROBLEMS.items() if flag in flags)


def history_limit_message(name: str, settings: dict) -> str:
    """Explain the averaging memory limit for a write of `name` (or a start)."""
    if name == "points":
        largest = f"points {MAX_HISTORY_POINTS // settings['average_count']}"
    else:
        largest = f"average_count {MAX_HISTORY_POINTS // settings['points']}"
    return (
        f"With averaging on, points x average_count must not exceed "
        f"{MAX_HISTORY_POINTS} (the instrument's sweep history memory); "
        f"the largest allowed value is {largest}"
    )


def exceeds_history_limit(settings: dict) -> bool:
    history_points = settings["points"] * settings["average_count"]
    return settings["averaging"] and history_points > MAX_HISTORY_POINTS


def _setting_attribute(setting: SettingAttribute) -> attribute:
    def read(device):
        return device.read_setting(setting.name)

    def write(device, value):
        device.write_setting(setting, value)

    options = dict(name=setting.name, dtype=setting.dtype, unit=setting.unit,
                   label=setting.label, fget=read)  # fmt: skip
    if setting.is_writable:
        options.update(access=AttrWriteType.READ_WRITE, fset=write)
    return attribute(**options)


def _data_attribute(name: str, unit: str, label: str) -> attribute:
    def read(device):
        return device.read_trace(name)

    return attribute(name=name, dtype=(float,), max_dim_x=MAX_POINTS, unit=unit,
                     label=label, fget=read)  # fmt: skip


class RohdeSchwarzVNA(Device):
    """S21 and S11 sweeps in channel 1 of an R&S ZNL20 network analyzer.

    Device state is only touched under the Tango device monitor: requests run
    under it, and the publisher thread takes it for each job. The worker
    thread never calls Tango; it only queues jobs for the publisher, so no
    request waiting on the worker can deadlock with an event push (D9).
    """

    visa_resource = device_property(
        dtype=str, default_value="",
        doc="VISA resource of the instrument, e.g. TCPIP::<host>::hislip0",
    )  # fmt: skip

    # Replaced by tests with a fake instrument and faster timing.
    instrument_factory = staticmethod(RohdeSchwarzInstrument.open)
    worker_class = InstrumentWorker
    cache_validity_s = 3.0

    locals().update({s.name: _setting_attribute(s) for s in SETTING_ATTRIBUTES})
    frequency = _data_attribute("frequency", "Hz", "frequency")
    s21_db = _data_attribute("s21_db", "dB", "|S21|")
    s21_phase = _data_attribute("s21_phase", "deg", "phase S21")
    s11_db = _data_attribute("s11_db", "dB", "|S11|")
    s11_phase = _data_attribute("s11_phase", "deg", "phase S11")

    # lifecycle

    def init_device(self):
        super().init_device()
        self._fault: str | None = None
        self._identification = ""
        self._instrument: RohdeSchwarzInstrument | None = None
        self._worker: InstrumentWorker | None = None
        self._mode: Mode | None = None
        self._run_flags = NO_FLAGS  # of the running or the last measurement
        self._run_error: str | None = None
        self._traces = Traces()
        self._passes_done = 0
        self._run_token = object()  # replaced to drop queued jobs of a run
        self._start_publisher()
        for name in (*DATA_ATTRIBUTES, "passes_done", *FREQUENCY_SETTINGS):
            self.set_change_event(name, True, False)
        try:
            self._connect()
        except Exception as error:
            self._enter_fault(f"Init failed: {error}")

    def _connect(self):
        if not self.visa_resource:
            raise StartupError("the device property visa_resource must be set")
        self._instrument = self.instrument_factory(self.visa_resource)
        self._identification = self._identify()
        self._instrument.setup_channel()
        self._worker = self.worker_class(self._instrument, self)

    def _identify(self) -> str:
        try:
            identification = self._instrument.identify()
        except CommunicationError as error:
            raise StartupError(f"{self.visa_resource} does not answer: {error}")
        if not is_znl(identification):
            raise StartupError(
                f"{self.visa_resource} is not an R&S ZNL; it identifies as "
                f"{identification!r}"
            )
        return identification

    def delete_device(self):
        try:
            self._close()
        except CommunicationError as error:
            self.warn_stream(f"Closing the instrument session failed: {error}")
        self._worker = None
        self._instrument = None
        self._stop_publisher()

    def _close(self):
        if self._worker is not None:
            self._worker.close()  # stops a measurement, closes the session
        elif self._instrument is not None:
            self._instrument.close()

    # state and status

    def dev_state(self) -> DevState:
        if self._fault is not None:
            return DevState.FAULT
        if self._worker is None:
            return DevState.INIT
        if self._mode is not None:
            return DevState.MOVING
        if self._run_flags & QUALITY_FLAGS:
            return DevState.ALARM
        return DevState.ON

    def dev_status(self) -> str:
        state = self.dev_state()
        if state is DevState.FAULT:
            return self._fault
        if state is DevState.INIT:
            return "Connecting to the instrument"
        return "\n".join([self._identification, *self._status_lines()])

    def _status_lines(self) -> list[str]:
        lines = [MODE_TEXT.get(self._mode, "Ready")]
        if not self._cached("rf_output").value:
            lines.append("RF output is off")
        if self._run_flags & QUALITY_FLAGS:
            when = "the last" if self._mode is None else "this"
            problems = quality_text(self._run_flags)
            lines.append(f"Data quality: {problems} during {when} measurement")
        if self._run_error:
            lines.append(f"The last measurement failed: {self._run_error}")
        return lines

    def _enter_fault(self, status: str):
        """FAULT persists until the next Init (spec: state model)."""
        self.error_stream(status)
        self._fault = status
        self._mode = None

    # settings

    def read_setting(self, name: str):
        cached = self._cached(name)
        age_s = cached.age()
        if age_s > self.cache_validity_s:
            quality = AttrQuality.ATTR_WARNING  # stale: see design D9
        else:
            quality = AttrQuality.ATTR_VALID
        return cached.value, time.time() - age_s, quality

    def write_setting(self, setting: SettingAttribute, value):
        self._require_writable()
        setting.check_range(value)
        self._check_history_limit(setting.name, value)
        settings = self._call_worker(lambda: self._worker.write(setting.name, value))
        if setting.name in FREQUENCY_SETTINGS:
            for name in FREQUENCY_SETTINGS:
                self.push_change_event(name, settings[name])

    def _cached(self, name: str) -> CachedValue:
        if self._worker is None:
            fail("NotConnected", self.dev_status())
        return self._worker.cached(name)

    def _require_writable(self):
        if self.dev_state() in NOT_CONNECTED_STATES:
            fail("NotConnected", self.dev_status())
        if self._mode is Mode.SINGLE:
            fail("MeasurementRunning", "An Acquire measurement is running")

    def _check_history_limit(self, name: str, value):
        if name not in HISTORY_SETTINGS:
            return
        settings = {other: self._cached(other).value for other in HISTORY_SETTINGS}
        settings[name] = value
        if exceeds_history_limit(settings):
            fail("HistoryLimit", history_limit_message(name, settings))

    def _call_worker(self, action):
        """Run `action` on the worker, turning its errors into DevFailed."""
        try:
            return action()
        except BusyError as error:
            fail("InstrumentBusy", str(error))
        except InstrumentError as error:
            fail("InstrumentError", str(error))
        except MeasurementRunningError as error:
            fail("MeasurementRunning", str(error))
        except CommunicationError as error:
            fail("CommunicationFailed", str(error))

    # data

    def read_trace(self, name: str) -> np.ndarray:
        return getattr(self._traces, name)

    @attribute(dtype=int, label="passes done in the current group")
    def passes_done(self) -> int:
        return self._passes_done

    # commands

    @command
    def Acquire(self):
        """Run one measurement (one averaging group); returns at once."""
        self._start(Mode.SINGLE)

    @command
    def StartFreeRun(self):
        """Repeat measurements until Stop."""
        self._start(Mode.FREE_RUN)

    @command
    def Stop(self):
        """End a running measurement; no further data events follow."""
        if self.dev_state() is DevState.FAULT:
            fail("NotConnected", self.dev_status())
        if self._mode is None:
            return
        self._call_worker(self._worker.stop)  # the worker publishes no more
        self._run_token = object()  # drop what it queued before

    def _start(self, mode: Mode):
        self._require_startable()
        self._mode = mode
        self._run_flags = NO_FLAGS
        self._run_error = None
        self._passes_done = 0
        try:
            self._call_worker(lambda: self._worker.start(mode))
        except tango.DevFailed:
            self._mode = None
            raise

    def _require_startable(self):
        state = self.dev_state()
        if state is DevState.MOVING:
            fail("MeasurementRunning", "A measurement is running")
        if state in NOT_CONNECTED_STATES:
            fail("NotConnected", self.dev_status())
        settings = {name: self._cached(name).value for name in HISTORY_SETTINGS}
        if exceeds_history_limit(settings):
            fail("HistoryLimit", history_limit_message("average_count", settings))

    # worker listener: called on the worker thread, only queues jobs

    def on_group_start(self, passes_total: int):
        self._queue_for_run(self._publish_group_start)

    def on_pass(self, data: PassData):
        traces = Traces.from_pass(data)
        flags = data.hardware_flags
        self._queue_for_run(lambda: self._publish_pass(traces, data.number, flags))

    def on_run_end(self, flags: HardwareFlag, error: str | None):
        self._jobs.put(lambda: self._end_run(flags, error))

    def on_failure(self, message: str):
        status = f"Communication with the instrument failed: {message}"
        self._jobs.put(lambda: self._enter_fault(status))

    def _queue_for_run(self, publish):
        token = self._run_token

        def publish_if_current():
            if token is self._run_token:
                publish()

        self._jobs.put(publish_if_current)

    # publisher thread: runs the jobs under the device monitor

    def _start_publisher(self):
        self._jobs = queue.Queue()
        publisher = threading.Thread(target=self._run_jobs, args=(self._jobs,),
                                     name="RohdeSchwarzVNA-events", daemon=True)  # fmt: skip
        publisher.start()

    def _stop_publisher(self):
        # No join: the publisher may be waiting for the monitor this holds.
        self._run_token = object()
        self._jobs.put(STOP_PUBLISHING)

    def _run_jobs(self, jobs: queue.Queue):
        with tango.EnsureOmniThread():
            while (job := jobs.get()) is not STOP_PUBLISHING:
                with tango.AutoTangoMonitor(self):
                    if jobs is self._jobs:  # else Init replaced the session
                        self._run_job(job)

    def _run_job(self, job):
        try:
            job()
        except Exception as error:
            self.error_stream(f"Publishing failed: {error!r}")

    def _publish_group_start(self):
        self._passes_done = 0
        self.push_change_event("passes_done", 0)

    def _publish_pass(self, traces: Traces, number: int, flags: HardwareFlag):
        self._traces = traces  # the whole set first, then the events (spec)
        self._passes_done = number
        self._run_flags = flags
        for name, value in traces.values().items():
            self.push_change_event(name, value)
        self.push_change_event("passes_done", number)

    def _end_run(self, flags: HardwareFlag, error: str | None):
        self._mode = None
        self._run_flags = flags
        self._run_error = error


def main():
    """Run the device server; installed as the `RohdeSchwarzVNA` command."""
    RohdeSchwarzVNA.run_server()


if __name__ == "__main__":
    main()
