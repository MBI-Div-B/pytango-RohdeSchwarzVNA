"""SCPI access to channel 1 of a Rohde & Schwarz ZNL vector network analyzer.

`RohdeSchwarzInstrument` wraps one VISA session. It is used by one thread only
(the instrument worker, design D2), so it has no lock and no threads.
"""

import enum
from contextlib import contextmanager
from dataclasses import dataclass

import numpy as np
import pyvisa

from .conversion import interleaved_to_complex

S21_TRACE = "Trc_S21"
S11_TRACE = "Trc_S11"
TRACE_PARAMETERS = {S21_TRACE: "S21", S11_TRACE: "S11"}

BASE_TIMEOUT_S = 5.0
# The first INIT after a settings change blocks the instrument for about
# 55 µs per point (design.md, Bench results); the timeout allows for it.
TIMEOUT_S_PER_POINT = 100e-6
NO_ERROR_PREFIX = "0,"
MAX_QUEUED_ERRORS = 100
ESR_OPERATION_COMPLETE = 1


class InstrumentError(Exception):
    """The instrument rejected a command; the message holds its error text."""


class CommunicationError(Exception):
    """The instrument could not be reached or did not answer in time."""


class HardwareFlag(enum.IntFlag):
    """Bits of the STATus:QUEStionable:INTegrity:HARDware register."""

    REFERENCE_UNLOCKED = 1 << 1
    POWER_UNLEVELED = 1 << 2
    RECEIVER_OVERLOAD = 1 << 3


@dataclass(frozen=True)
class Setting:
    """A channel 1 setting and how its SCPI value is written and parsed."""

    header: str
    dtype: type
    is_writable: bool = True

    def parse(self, answer: str):
        if self.dtype is bool:
            return answer.strip().upper() in ("1", "ON")
        return self.dtype(float(answer))

    def format(self, value) -> str:
        if self.dtype is bool:
            return "ON" if value else "OFF"
        return repr(self.dtype(value))


SETTINGS = {
    "center_frequency": Setting("SENS1:FREQ:CENT", float),
    "span": Setting("SENS1:FREQ:SPAN", float),
    "start_frequency": Setting("SENS1:FREQ:STAR", float),
    "stop_frequency": Setting("SENS1:FREQ:STOP", float),
    "points": Setting("SENS1:SWE:POIN", int),
    "if_bandwidth": Setting("SENS1:BAND", float),
    "source_power": Setting("SOUR1:POW", float),
    "rf_output": Setting("OUTP", bool),
    "averaging": Setting("SENS1:AVER", bool),
    "average_count": Setting("SENS1:AVER:COUN", int),
    "calibration_active": Setting("SENS1:CORR", bool, is_writable=False),
}


def setup_commands() -> list[str]:
    """Commands that take over channel 1 (design D4). No *RST, no sweep settings."""
    commands = [
        "*CLS",
        "SYST:DISP:UPD ON",
        "FORM:DATA REAL,64",
        "FORM:BORD SWAP",
        "INIT1:CONT OFF",
        "CALC1:PAR:DEL:CALL",
    ]
    commands += [
        f"CALC1:PAR:SDEF '{trace}', '{parameter}'"
        for trace, parameter in TRACE_PARAMETERS.items()
    ]
    commands.append("DISP:WIND1:STAT ON")
    commands += [
        f"DISP:WIND1:TRAC{number}:FEED '{trace}'"
        for number, trace in enumerate(TRACE_PARAMETERS, start=1)
    ]
    commands.append("SENS1:AVER:MODE RED")
    return commands


@contextmanager
def _communication():
    """Turn VISA and socket failures into CommunicationError."""
    try:
        yield
    except (pyvisa.errors.VisaIOError, OSError) as error:
        raise CommunicationError(str(error)) from error


class RohdeSchwarzInstrument:
    """Channel 1 of an R&S ZNL in VNA mode, through one VISA session."""

    def __init__(self, resource):
        self._resource = resource
        resource.read_termination = "\n"
        resource.write_termination = "\n"
        self._set_timeout(points=0)

    @classmethod
    def open(cls, resource_name: str) -> "RohdeSchwarzInstrument":
        """Open `resource_name` with the pure-Python pyvisa-py backend."""
        try:
            manager = pyvisa.ResourceManager("@py")
            resource = manager.open_resource(resource_name)
        except (pyvisa.errors.Error, OSError, ValueError) as error:
            message = f"cannot reach {resource_name}: {error}"
            raise CommunicationError(message) from error
        return cls(resource)

    def close(self):
        with _communication():
            self._resource.close()

    # I/O

    def write(self, command: str):
        """Send a command; raise InstrumentError if the instrument rejects it."""
        self._write(command)
        self.check_errors()

    def query(self, command: str) -> str:
        with _communication():
            return self._resource.query(command).strip()

    def check_errors(self):
        errors = self.read_errors()
        if errors:
            raise InstrumentError("; ".join(errors))

    def read_errors(self) -> list[str]:
        """Empty the instrument's error queue and return its entries."""
        errors = []
        for _ in range(MAX_QUEUED_ERRORS):
            entry = self.query("SYST:ERR?")
            if entry.startswith(NO_ERROR_PREFIX):
                break
            errors.append(entry)
        return errors

    def _write(self, command: str):
        with _communication():
            self._resource.write(command)

    def _query_values(self, command: str) -> np.ndarray:
        try:
            with _communication():
                return self._resource.query_binary_values(
                    command, datatype="d", is_big_endian=False, container=np.array
                )
        except ValueError as error:  # no data block, e.g. after an error
            self.check_errors()
            raise InstrumentError(f"no data for {command}") from error

    def _set_timeout(self, points: int):
        timeout_s = BASE_TIMEOUT_S + TIMEOUT_S_PER_POINT * points
        self._resource.timeout = timeout_s * 1000

    # identification and setup

    def identify(self) -> str:
        return self.query("*IDN?")

    def setup_channel(self):
        """Replace the channel 1 traces with S21 and S11 (design D4)."""
        for command in setup_commands():
            self.write(command)
        self.read_setting("points")

    # settings

    def read_setting(self, name: str):
        setting = SETTINGS[name]
        value = setting.parse(self.query(f"{setting.header}?"))
        if name == "points":
            self._set_timeout(value)
        return value

    def read_settings(self) -> dict:
        """Read every setting in `SETTINGS`."""
        return {name: self.read_setting(name) for name in SETTINGS}

    def write_setting(self, name: str, value):
        setting = SETTINGS[name]
        if not setting.is_writable:
            raise ValueError(f"{name} is read-only")
        self.write(f"{setting.header} {setting.format(value)}")

    def hardware_flags(self) -> HardwareFlag:
        """Data-quality problems since the last call (reading clears them)."""
        return HardwareFlag(int(self.query("STAT:QUES:INT:HARD?")))

    # measurement groups

    def start_group(self, sweeps: int):
        """Start a group of `sweeps` sweeps with an empty average (design D5)."""
        self.write("SENS1:AVER:CLE")
        self.write(f"SENS1:SWE:COUN {sweeps}")
        for command in ["*CLS", "INIT1", "*OPC"]:
            self._write(command)
        self.check_errors()

    def is_group_done(self) -> bool:
        return bool(int(self.query("*ESR?")) & ESR_OPERATION_COMPLETE)

    def sweeps_done(self) -> int:
        """Number of finished sweeps in the running group (needs > 1 sweep)."""
        answer = self.query("CALC1:DATA:NSW:COUN?")
        if not answer:  # e.g. -225 "Out of memory"
            self.check_errors()
            raise InstrumentError("the instrument did not return the sweep count")
        return int(answer)

    def history_sweep(self, trace: str, sweep: int) -> np.ndarray:
        """Complex data of `trace` after sweep `sweep` (1-based) of the group."""
        self.write(f"CALC1:PAR:SEL '{trace}'")
        values = self._query_values(f"CALC1:DATA:NSW:FIRS? SDAT, {sweep}")
        return interleaved_to_complex(values)

    def averaged_trace(self, trace: str) -> np.ndarray:
        """Complex data of `trace` as the instrument shows it (averaged)."""
        values = self._query_values(f"CALC1:DATA:TRAC? '{trace}', SDAT")
        return interleaved_to_complex(values)

    def stimulus(self) -> np.ndarray:
        """Frequencies of the sweep points in Hz."""
        return self._query_values("CALC1:DATA:STIM?")

    def stop_group(self):
        """Stop the sweeps; a device clear alone does not (design D7)."""
        with _communication():
            self._resource.clear()
        self._write("*CLS")
        self.write("INIT1:CONT ON")
        self.write("INIT1:CONT OFF")
