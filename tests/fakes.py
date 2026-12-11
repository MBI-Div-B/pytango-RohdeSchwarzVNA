"""A fake R&S ZNL20 at the SCPI level, for tests without the instrument (D11).

`FakeZnl` interprets the SCPI subset that `RohdeSchwarzInstrument` sends and
behaves as the bench probe found (design.md, Bench results): NSW returns the
running average, a device clear does not stop sweeps, toggling continuous
mode does. Tests run its sweeps explicitly with `advance_sweeps`, and change
its settings directly as a user on the front panel would.

`FakeVisaResource` connects a `FakeZnl` to `RohdeSchwarzInstrument` in place of
a pyvisa resource. Trace data passes through real IEEE 488.2 binary blocks.
"""

import threading

import numpy as np
from pyvisa import constants, errors, util

from tango_rohdeschwarz_vna.scpi import RohdeSchwarzInstrument

IDN = "Rohde-Schwarz,ZNL20-2Port,1323.0012K20/200371,1.80"
OPTIONS = "ZNL20-B22,"
MIN_FREQUENCY = 5e3
MAX_FREQUENCY = 20e9
MIN_SPAN = 1.0  # a start above stop moves stop to start + 1 Hz
MAX_POINTS = 100001
MAX_AVERAGE_COUNT = 1000
MIN_SOURCE_POWER = -40.0
MAX_SOURCE_POWER = 3.0
# Points x sweeps of a group that still fit into the sweep history (bench P8).
HISTORY_CAPACITY = 63_000_000
IF_BANDWIDTHS = sorted(
    mantissa * 10**exponent
    for exponent in range(6)
    for mantissa in (1, 1.5, 2, 3, 5, 7)
    if mantissa * 10**exponent <= 500e3
)
NOISE_AMPLITUDE = 0.01

NO_ERROR = '0,"No error"'
UNDEFINED_HEADER = '-113,"Undefined header"'
SETTINGS_CONFLICT = '-221,"Settings conflict"'
DATA_OUT_OF_RANGE = '-222,"Data out of range"'
OUT_OF_MEMORY = '-225,"Out of memory"'
OPERATION_COMPLETE = 1

# Delay of each fake trace, giving S21 and S11 different phase slopes.
TRACE_MODELS = {"S21": (0.5, 1e-9), "S11": (0.2, 0.3e-9)}


def format_value(value) -> str:
    if isinstance(value, bool):
        return "1" if value else "0"
    if isinstance(value, float):
        return f"{value:.12g}"
    return str(value)


def parse_bool(argument: str) -> bool:
    return argument.upper() in ("1", "ON")


def unquote(argument: str) -> str:
    return argument.strip().strip("'\"")


def split_arguments(argument: str) -> list[str]:
    return [unquote(part) for part in argument.split(",")]


class FakeZnl:
    """Channel 1 of a ZNL20 in VNA mode, plus other channels left alone."""

    def __init__(self):
        self.lock = threading.RLock()
        self.log: list[str] = []
        self.errors: list[str] = []
        self.rng = np.random.default_rng(0)
        self._answering = threading.Event()
        self._answering.set()
        self.is_connected = True
        self.identification = IDN
        self.history_capacity = HISTORY_CAPACITY
        self._init_settings()
        self._init_traces()
        self._init_status()
        self._init_group()

    def _init_settings(self):
        self.start_frequency = 1e9
        self.stop_frequency = 2e9
        self.points = 201
        self.if_bandwidth = 10e3
        self.source_power = -10.0
        self.rf_output = True
        self.averaging = False
        self.average_count = 10
        self.average_mode = "AUTO"
        self.sweep_count = 1
        self.is_continuous = True
        self.data_format = "ASC,0"
        self.byte_order = "SWAP"
        self.display_update = False
        self.calibration_active = False

    def _init_traces(self):
        self.traces = {1: {"Trc1": "S21"}}  # channel -> {trace name: parameter}
        self.selected_trace = "Trc1"
        self.window_traces: dict[int, str] = {}

    def _init_status(self):
        self.event_status = 0
        self.is_opc_pending = False
        self.hardware_events = 0

    def _init_group(self):
        self.is_sweeping = False
        self.group_size = 0
        self.sweeps_in_group = 0
        self.history: dict[str, list[np.ndarray]] = {}
        self._clear_average()

    # test controls

    @property
    def center_frequency(self) -> float:
        return (self.start_frequency + self.stop_frequency) / 2

    @property
    def span(self) -> float:
        return self.stop_frequency - self.start_frequency

    def hold(self):
        """Stop answering, as during the preparation pause after INIT."""
        self._answering.clear()

    def release(self):
        self._answering.set()

    def wait_until_answering(self, timeout_s: float) -> bool:
        return self._answering.wait(timeout_s)

    def disconnect(self):
        self.is_connected = False

    def inject_hardware_flags(self, bits: int):
        with self.lock:
            self.hardware_events |= bits

    def advance_sweeps(self, count: int = 1):
        """Finish up to `count` sweeps of the running group."""
        with self.lock:
            for _ in range(count):
                if not self.is_sweeping:
                    return
                self._finish_sweep()

    def device_clear(self):
        # A device clear discards the pending *OPC but not the sweeps (P3).
        with self.lock:
            self.is_opc_pending = False

    # SCPI

    def handle(self, command: str) -> str | bytes | None:
        """Run one SCPI command; return the answer of a query, else None."""
        with self.lock:
            self.log.append(command)
            header, _, argument = command.strip().partition(" ")
            handler = self._handlers().get(header.upper())
            if handler is None:
                self.errors.append(UNDEFINED_HEADER)
                return None
            return handler(argument.strip())

    def _handlers(self) -> dict:
        return {
            **self._common_handlers(),
            **self._setting_handlers(),
            **self._trace_handlers(),
            **self._group_handlers(),
        }

    def _common_handlers(self) -> dict:
        return {
            "*IDN?": lambda _: self.identification,
            "*OPT?": lambda _: OPTIONS,
            "*CLS": self._clear_status,
            "*ESR?": self._read_event_status,
            "*OPC": self._set_operation_complete,
            "SYST:ERR?": self._pop_error,
            "SYST:DISP:UPD": self._set_display_update,
            "FORM:DATA": self._set_data_format,
            "FORM:BORD": self._set_byte_order,
            "STAT:QUES:INT:HARD?": self._read_hardware_events,
            "SENS1:CORR?": lambda _: format_value(self.calibration_active),
        }

    def _setting_handlers(self) -> dict:
        setters = {
            "SENS1:FREQ:CENT": self._set_center,
            "SENS1:FREQ:SPAN": self._set_span,
            "SENS1:FREQ:STAR": self._set_start,
            "SENS1:FREQ:STOP": self._set_stop,
            "SENS1:SWE:POIN": self._set_points,
            "SENS1:BAND": self._set_if_bandwidth,
            "SOUR1:POW": self._set_source_power,
            "OUTP": self._set_rf_output,
            "SENS1:AVER": self._set_averaging,
            "SENS1:AVER:COUN": self._set_average_count,
            "SENS1:AVER:MODE": self._set_average_mode,
            "SENS1:SWE:COUN": self._set_sweep_count,
            "INIT1:CONT": self._set_continuous,
        }
        values = {
            "SENS1:FREQ:CENT": "center_frequency",
            "SENS1:FREQ:SPAN": "span",
            "SENS1:FREQ:STAR": "start_frequency",
            "SENS1:FREQ:STOP": "stop_frequency",
            "SENS1:SWE:POIN": "points",
            "SENS1:BAND": "if_bandwidth",
            "SOUR1:POW": "source_power",
            "OUTP": "rf_output",
            "SENS1:AVER": "averaging",
            "SENS1:AVER:COUN": "average_count",
            "SENS1:AVER:MODE": "average_mode",
            "SENS1:SWE:COUN": "sweep_count",
            "INIT1:CONT": "is_continuous",
        }
        queries = {f"{header}?": self._getter(name) for header, name in values.items()}
        return {**setters, **queries}

    def _getter(self, name: str):
        return lambda _: format_value(getattr(self, name))

    def _trace_handlers(self) -> dict:
        return {
            "CALC1:PAR:DEL:CALL": self._delete_traces,
            "CALC1:PAR:SDEF": self._define_trace,
            "CALC1:PAR:SEL": self._select_trace,
            "DISP:WIND1:STAT": lambda _: None,
            "DISP:WIND1:TRAC1:FEED": lambda argument: self._feed(1, argument),
            "DISP:WIND1:TRAC2:FEED": lambda argument: self._feed(2, argument),
            "CALC1:DATA:STIM?": lambda _: util.to_ieee_block(self.stimulus(), "d"),
            "CALC1:DATA:TRAC?": self._read_trace,
        }

    def _group_handlers(self) -> dict:
        return {
            "SENS1:AVER:CLE": lambda _: self._clear_average(),
            "INIT1": self._start_group,
            "CALC1:DATA:NSW:COUN?": self._read_sweep_count,
            "CALC1:DATA:NSW:FIRS?": self._read_history,
        }

    # status

    def _clear_status(self, _):
        self.errors.clear()
        self.event_status = 0
        self.is_opc_pending = False

    def _read_event_status(self, _) -> str:
        value, self.event_status = self.event_status, 0
        return str(value)

    def _set_operation_complete(self, _):
        if self.is_sweeping:
            self.is_opc_pending = True
        else:
            self.event_status |= OPERATION_COMPLETE

    def _pop_error(self, _) -> str:
        return self.errors.pop(0) if self.errors else NO_ERROR

    def _read_hardware_events(self, _) -> str:
        value, self.hardware_events = self.hardware_events, 0
        return str(value)

    def _set_display_update(self, argument: str):
        self.display_update = parse_bool(argument)

    def _set_data_format(self, argument: str):
        self.data_format = argument.upper()

    def _set_byte_order(self, argument: str):
        self.byte_order = argument.upper()

    # settings

    # Frequency coupling as measured on the ZNL20 (design.md, Bench results).

    def _set_center(self, argument: str):
        center = float(argument)
        if not self._accepts_frequency(center):
            return
        # Keeps the center and shrinks the span to fit.
        half_span = min(self.span / 2, center - MIN_FREQUENCY, MAX_FREQUENCY - center)
        self._set_range(center - half_span, center + half_span)

    def _set_span(self, argument: str):
        span = float(argument)
        if not 0 <= span <= MAX_FREQUENCY - MIN_FREQUENCY:
            self.errors.append(DATA_OUT_OF_RANGE)
            return
        # Keeps the span and moves the center to fit.
        start = self.center_frequency - span / 2
        start = min(max(start, MIN_FREQUENCY), MAX_FREQUENCY - span)
        self._set_range(start, start + span)

    def _set_start(self, argument: str):
        start = float(argument)
        if self._accepts_frequency(start):
            self._set_range(start, max(self.stop_frequency, start + MIN_SPAN))

    def _set_stop(self, argument: str):
        stop = float(argument)
        if self._accepts_frequency(stop):
            self._set_range(min(self.start_frequency, stop - MIN_SPAN), stop)

    def _accepts_frequency(self, frequency: float) -> bool:
        if MIN_FREQUENCY <= frequency <= MAX_FREQUENCY:
            return True
        self.errors.append(DATA_OUT_OF_RANGE)
        return False

    def _set_range(self, start: float, stop: float):
        self.start_frequency = float(start)
        self.stop_frequency = float(stop)

    def _set_points(self, argument: str):
        self._set_in_range("points", int(float(argument)), 1, MAX_POINTS)

    def _set_if_bandwidth(self, argument: str):
        requested = float(argument)
        if not IF_BANDWIDTHS[0] <= requested <= IF_BANDWIDTHS[-1]:
            self.errors.append(DATA_OUT_OF_RANGE)
            return
        # The instrument rounds up to the next 1-1.5-2-3-5-7 step.
        self.if_bandwidth = float(next(b for b in IF_BANDWIDTHS if b >= requested))

    def _set_source_power(self, argument: str):
        self._set_in_range(
            "source_power", float(argument), MIN_SOURCE_POWER, MAX_SOURCE_POWER
        )

    def _set_rf_output(self, argument: str):
        self.rf_output = parse_bool(argument)

    def _set_averaging(self, argument: str):
        self.averaging = parse_bool(argument)

    def _set_average_count(self, argument: str):
        count = int(float(argument))
        self._set_in_range("average_count", count, 1, MAX_AVERAGE_COUNT)

    def _set_average_mode(self, argument: str):
        self.average_mode = argument.upper()

    def _set_sweep_count(self, argument: str):
        self._set_in_range("sweep_count", int(float(argument)), 1, 100000)

    def _set_in_range(self, name: str, value, minimum, maximum):
        if minimum <= value <= maximum:
            setattr(self, name, value)
        else:
            self.errors.append(DATA_OUT_OF_RANGE)

    def _set_continuous(self, argument: str):
        self.is_continuous = parse_bool(argument)
        if self.is_continuous:
            self._abort_group()

    # traces

    def _delete_traces(self, _):
        self.traces[1] = {}
        self.window_traces.clear()

    def _define_trace(self, argument: str):
        name, parameter = split_arguments(argument)
        self.traces[1][name] = parameter.upper()

    def _select_trace(self, argument: str):
        name = unquote(argument)
        if name not in self.traces[1]:
            self.errors.append(DATA_OUT_OF_RANGE)
            return
        self.selected_trace = name

    def _feed(self, number: int, argument: str):
        self.window_traces[number] = unquote(argument)

    def stimulus(self) -> np.ndarray:
        """Frequencies of the sweep points in Hz."""
        return np.linspace(self.start_frequency, self.stop_frequency, self.points)

    def displayed_trace(self, name: str) -> np.ndarray:
        """The trace as the display shows it: the average, or the last sweep."""
        if self.averaging and self._averaged_sweeps:
            return self._average_sum[name] / self._averaged_sweeps
        return self._last_sweep.get(name, np.zeros(self.points, complex))

    def _read_trace(self, argument: str) -> bytes | str:
        name, data_format = split_arguments(argument)
        if name not in self.traces[1] or data_format.upper() != "SDAT":
            self.errors.append(DATA_OUT_OF_RANGE)
            return ""
        return complex_block(self.displayed_trace(name))

    # groups and sweeps

    def _clear_average(self):
        self._average_sum: dict[str, np.ndarray] = {}
        self._averaged_sweeps = 0
        self._last_sweep: dict[str, np.ndarray] = {}

    def _start_group(self, _):
        self.is_sweeping = True
        self.group_size = self.sweep_count
        self.sweeps_in_group = 0
        self.history = {name: [] for name in self.traces[1]}

    def _abort_group(self):
        self.is_sweeping = False
        self.is_opc_pending = False
        self.sweeps_in_group = 0
        self.history = {}

    def _finish_sweep(self):
        for name, sweep in self._measure_sweep().items():
            self._accumulate(name, sweep)
        self._averaged_sweeps += 1
        for name, entries in self.history.items():
            entries.append(self.displayed_trace(name))
        self.sweeps_in_group += 1
        if self.sweeps_in_group == self.group_size:
            self._complete_group()

    def _accumulate(self, name: str, sweep: np.ndarray):
        if self._average_sum.get(name, sweep).shape != sweep.shape:
            self._clear_average()  # the number of points changed
        self._average_sum[name] = self._average_sum.get(name, 0) + sweep
        self._last_sweep[name] = sweep

    def _measure_sweep(self) -> dict[str, np.ndarray]:
        frequencies = self.stimulus()
        return {
            name: self._model(parameter, frequencies)
            for name, parameter in self.traces[1].items()
        }

    def _model(self, parameter: str, frequencies: np.ndarray) -> np.ndarray:
        magnitude, delay = TRACE_MODELS.get(parameter, (0.1, 0.0))
        noise = self.rng.normal(size=(2, len(frequencies))) * NOISE_AMPLITUDE
        response = magnitude * np.exp(-2j * np.pi * frequencies * delay)
        return response + noise[0] + 1j * noise[1]

    def _complete_group(self):
        self.is_sweeping = False
        if self.is_opc_pending:
            self.is_opc_pending = False
            self.event_status |= OPERATION_COMPLETE

    def _history_error(self) -> str | None:
        """The error a history query gets, or None if it can be answered."""
        if self.group_size <= 1:
            return SETTINGS_CONFLICT
        if self.points * self.group_size > self.history_capacity:
            return OUT_OF_MEMORY
        return None

    def _read_sweep_count(self, _) -> str:
        if error := self._history_error():
            self.errors.append(error)
            return ""
        return str(self.sweeps_in_group)

    def _read_history(self, argument: str) -> bytes | str:
        data_format, sweep_text = split_arguments(argument)
        sweep = int(sweep_text)
        error = self._history_error()
        if error is None and not 1 <= sweep <= self.sweeps_in_group:
            error = DATA_OUT_OF_RANGE
        if error:
            self.errors.append(error)
            return ""
        return complex_block(self.history[self.selected_trace][sweep - 1])


def complex_block(trace: np.ndarray) -> bytes:
    """Encode complex data as interleaved re/im float64 in an IEEE block."""
    return util.to_ieee_block(trace.astype(np.complex128).view(np.float64), "d")


class FakeVisaResource:
    """Stands in for a pyvisa message-based resource connected to a FakeZnl."""

    def __init__(self, fake: FakeZnl):
        self.fake = fake
        self.timeout = 2000.0  # ms, as in pyvisa
        self.read_termination = None
        self.write_termination = None
        self.is_closed = False

    def write(self, command: str):
        self._exchange(command)

    def query(self, command: str) -> str:
        answer = self._exchange(command)
        if answer is None:
            raise errors.VisaIOError(constants.StatusCode.error_timeout)
        if isinstance(answer, bytes):
            return answer.decode("latin-1")
        return answer

    def query_binary_values(
        self, command, datatype="f", is_big_endian=False, container=list
    ):
        answer = self._exchange(command)
        if answer is None:
            raise errors.VisaIOError(constants.StatusCode.error_timeout)
        if isinstance(answer, str):
            answer = answer.encode()
        return util.from_ieee_block(answer, datatype, is_big_endian, container)

    def clear(self):
        self._check_connection()
        self.fake.device_clear()

    def close(self):
        self.is_closed = True

    def _exchange(self, command: str):
        self._check_connection()
        if not self.fake.wait_until_answering(self.timeout / 1000):
            raise errors.VisaIOError(constants.StatusCode.error_timeout)
        self._check_connection()
        return self.fake.handle(command)

    def _check_connection(self):
        if not self.fake.is_connected or self.is_closed:
            raise errors.VisaIOError(constants.StatusCode.error_connection_lost)


def connect(fake: FakeZnl) -> RohdeSchwarzInstrument:
    """Return an instrument talking to `fake` through a FakeVisaResource."""
    return RohdeSchwarzInstrument(FakeVisaResource(fake))
