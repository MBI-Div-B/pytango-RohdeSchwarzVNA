"""Check the ZNL20 behaviors that the device server design depends on.

Runs bench checks P1 to P8 of design.md D10 (change add-znl20-device-server)
and prints one PASS/FAIL/INFO line per finding, with the measured values:

    P1  NSW history with averaging on: raw sweeps or running average?
    P2  NSW:COUN? answers during INIT; *OPC, and sweep k is complete when counted
    P3  how to stop a running single-sweep group
    P4  switching the active trace and reading NSW for S21 and S11 mid-group
    P5  the computed REDuce mean equals the instrument's final average
    P6  sweep time with two traces vs one
    P7  channel 1 calibration kept after deleting and creating traces
    P8  *IDN?, *OPT?, binary byte order, sweep history memory

The probe sets up channel 1 like the device server's Init: it deletes all
channel 1 traces and creates Trc_S21 and Trc_S11. It restores the channel 1
sweep settings at the end, but not the traces. For a conclusive P7, activate a
channel 1 calibration before running it. For P1, the S21 trace must be noisy
(open ports, or a low source power).

Run from the repository root, e.g.:

    python tools/znl_probe.py TCPIP::<host>::hislip0
"""

import argparse
import statistics
import time
from dataclasses import dataclass, field

import numpy as np
import pyvisa

S21 = "Trc_S21"
S11 = "Trc_S11"
TRACES = {S21: "S21", S11: "S11"}

VISA_TIMEOUT_S = 5.0
# P8 run 1: the instrument did not answer within 5 s during a group at
# 100001 points, so the history test allows slow answers and times them.
SLOW_TIMEOUT_S = 120.0
POLL_INTERVAL_S = 0.02
SWEEP_TIMING_REPEATS = 3
STOP_TEST_SWEEPS = 20
STOP_SETTLE_SWEEPS = 3
SWEEP_OVERHEAD_S = 0.025
PROCESSING_S_PER_POINT = 35e-6
PREPARATION_S_PER_POINT = 55e-6
HISTORY_IF_BANDWIDTH_HZ = 500e3
MAX_POINTS = 100001
# Relative deviation below which two traces count as equal; the instrument
# averages and stores in floating point, not necessarily in double precision.
EQUAL_TOLERANCE = 1e-5
ESR_OPERATION_COMPLETE = 1
CALIBRATION_QUERIES = ["SENS1:CORR?", "SENS1:CORR:DATE?"]

# Channel 1 settings changed by the probe, in restore order. INIT1:CONT comes
# last so that a continuous sweep does not start while settings change.
SAVED_SETTINGS = [
    "FORM:DATA",
    "FORM:BORD",
    "SENS1:SWE:POIN",
    "SENS1:FREQ:STAR",
    "SENS1:FREQ:STOP",
    "SENS1:BAND",
    "SENS1:AVER:MODE",
    "SENS1:AVER:COUN",
    "SENS1:AVER",
    "SENS1:SWE:COUN",
    "INIT1:CONT",
]


class ProbeError(Exception):
    pass


def report(check: str, verdict: str, details: str):
    print(f"{check}  {verdict:<4}  {details}", flush=True)


def relative_deviation(actual: np.ndarray, expected: np.ndarray) -> float:
    return float(np.max(np.abs(actual - expected)) / np.max(np.abs(expected)))


def interleaved_to_complex(values: np.ndarray) -> np.ndarray:
    return values[0::2] + 1j * values[1::2]


class Znl:
    """Minimal SCPI session for the probe; commands are sent unchecked."""

    def __init__(self, resource_name: str):
        manager = pyvisa.ResourceManager("@py")
        self.session = manager.open_resource(resource_name)
        self.session.read_termination = "\n"
        self.session.write_termination = "\n"
        self.is_big_endian = False
        self.longest_query_s = 0.0
        self.set_timeout(VISA_TIMEOUT_S)

    def set_timeout(self, timeout_s: float):
        """Set the VISA timeout of all following reads."""
        self.timeout_s = timeout_s
        self.session.timeout = timeout_s * 1000

    def write(self, command: str):
        self.session.write(command)

    def query(self, command: str, timeout_s: float | None = None) -> str:
        """Query and keep track of the longest time an answer took."""
        self.session.timeout = (timeout_s or self.timeout_s) * 1000
        started = time.monotonic()
        try:
            return self.session.query(command).strip()
        finally:
            self.longest_query_s = max(self.longest_query_s, time.monotonic() - started)
            self.session.timeout = self.timeout_s * 1000

    def errors(self) -> list[str]:
        """Empty the error queue and return its entries."""
        errors = []
        while not (error := self.query("SYST:ERR?")).startswith("0"):
            errors.append(error)
        return errors

    def complex_trace(self, command: str) -> np.ndarray:
        values = self.session.query_binary_values(
            command, datatype="d", is_big_endian=self.is_big_endian, container=np.array
        )
        return interleaved_to_complex(values)

    def sweep_time(self) -> float:
        return float(self.query("SENS1:SWE:TIME?"))

    def start_group(self, sweeps: int):
        for command in ["SENS1:AVER:CLE", f"SENS1:SWE:COUN {sweeps}", "*CLS"]:
            self.write(command)
        self.write("INIT1")
        self.write("*OPC")

    def is_group_done(self) -> bool:
        return bool(int(self.query("*ESR?")) & ESR_OPERATION_COMPLETE)

    def sweeps_done(self) -> int:
        return int(self.query("CALC1:DATA:NSW:COUN?"))

    def history_sweep(self, trace: str, sweep: int) -> np.ndarray:
        self.write(f"CALC1:PAR:SEL '{trace}'")
        return self.complex_trace(f"CALC1:DATA:NSW:FIRS? SDAT, {sweep}")

    def averaged_trace(self, trace: str) -> np.ndarray:
        return self.complex_trace(f"CALC1:DATA:TRAC? '{trace}', SDAT")

    def wait_group(self, timeout_s: float) -> float:
        """Wait for the running group to end and return the time it took."""
        started = time.monotonic()
        while not self.is_group_done():
            if time.monotonic() - started > timeout_s:
                raise ProbeError(f"group did not end within {timeout_s:.1f} s")
            time.sleep(POLL_INTERVAL_S)
        return time.monotonic() - started


@dataclass
class GroupLog:
    """What happened while a group ran and the probe read its passes."""

    duration_s: float = 0.0
    max_query_s: float = 0.0
    counts: list[int] = field(default_factory=list)
    passes: dict[str, list[np.ndarray]] = field(default_factory=dict)


def group_timeout(znl: Znl, sweeps: int) -> float:
    # SWE:TIME? counts only data capture; the real duration also includes
    # processing per point and a preparation pause after settings changes
    # (bench results in design.md).
    points = int(znl.query("SENS1:SWE:POIN?"))
    sweep_s = znl.sweep_time() + SWEEP_OVERHEAD_S + points * PROCESSING_S_PER_POINT
    return sweeps * sweep_s * 2 + points * PREPARATION_S_PER_POINT + 10


def run_group_reading_passes(znl: Znl, sweeps: int, traces: list[str]) -> GroupLog:
    """Run a group and read each sweep of `traces` as soon as it is counted."""
    log = GroupLog(passes={trace: [] for trace in traces})
    deadline = time.monotonic() + group_timeout(znl, sweeps)
    started = time.monotonic()
    znl.start_group(sweeps)
    while not znl.is_group_done():
        if time.monotonic() > deadline:
            raise ProbeError("group did not end before the deadline")
        read_new_passes(znl, log)
        time.sleep(POLL_INTERVAL_S)
    log.duration_s = time.monotonic() - started
    return log


def read_new_passes(znl: Znl, log: GroupLog):
    query_started = time.monotonic()
    count = znl.sweeps_done()
    log.max_query_s = max(log.max_query_s, time.monotonic() - query_started)
    log.counts.append(count)
    for trace, passes in log.passes.items():
        for sweep in range(len(passes) + 1, count + 1):
            passes.append(znl.history_sweep(trace, sweep))


def read_history(znl: Znl, sweeps: int, trace: str) -> list[np.ndarray]:
    return [znl.history_sweep(trace, sweep) for sweep in range(1, sweeps + 1)]


def passes_match_history(znl: Znl, log: GroupLog) -> bool:
    """Whether the passes read mid-group equal the history read afterwards."""
    for trace, passes in log.passes.items():
        history = read_history(znl, len(passes), trace)
        if not all(np.array_equal(a, b) for a, b in zip(passes, history)):
            return False
    return True


def is_monotonic(counts: list[int]) -> bool:
    return all(a <= b for a, b in zip(counts, counts[1:]))


# P8: identification and transfer format


def check_identity(znl: Znl):
    report("P8", "INFO", f"*IDN? = {znl.query('*IDN?')}")
    report("P8", "INFO", f"*OPT? = {znl.query('*OPT?')}")


def check_byte_order(znl: Znl):
    znl.write("FORM:DATA REAL,64")
    byte_order = znl.query("FORM:BORD?")
    znl.is_big_endian = byte_order.upper().startswith("NORM")
    values = znl.session.query_binary_values(
        "CALC1:DATA:STIM?", datatype="d", is_big_endian=znl.is_big_endian
    )
    is_plausible = 1e3 < values[0] <= values[-1] < 30e9
    verdict = "PASS" if is_plausible else "FAIL"
    details = (
        f"FORM:BORD? = {byte_order}, is_big_endian={znl.is_big_endian}, "
        f"stimulus {values[0]:.6g} .. {values[-1]:.6g} Hz"
    )
    report("P8", verdict, details)


# P6, P7: trace setup like the device server's Init


def query_or_error(znl: Znl, command: str) -> str:
    """Answer to a query the firmware may not know, or the error it caused."""
    try:
        return znl.query(command)
    except pyvisa.VisaIOError:
        return f"no answer, errors {znl.errors()}"


def calibration_state(znl: Znl) -> dict[str, str]:
    # CORR? may stay ON without a calibration; the date shows whether one exists.
    return {query: query_or_error(znl, query) for query in CALIBRATION_QUERIES}


def add_trace(znl: Znl, trace: str, window_trace: int):
    znl.write(f"CALC1:PAR:SDEF '{trace}', '{TRACES[trace]}'")
    znl.write(f"DISP:WIND1:TRAC{window_trace}:FEED '{trace}'")


def measured_sweep_time(znl: Znl) -> float:
    """Median duration of a single sweep, timed from INIT to OPC."""
    durations = []
    for _ in range(SWEEP_TIMING_REPEATS):
        znl.start_group(1)
        durations.append(znl.wait_group(group_timeout(znl, 1)))
    return statistics.median(durations)


def check_trace_setup(znl: Znl):
    calibration_before = calibration_state(znl)
    for command in ["INIT1:CONT OFF", "SENS1:AVER OFF", "CALC1:PAR:DEL:CALL"]:
        znl.write(command)
    znl.write("DISP:WIND1:STAT ON")
    add_trace(znl, S21, 1)
    one_trace = (znl.sweep_time(), measured_sweep_time(znl))
    add_trace(znl, S11, 2)
    two_traces = (znl.sweep_time(), measured_sweep_time(znl))
    errors = znl.errors()
    report_sweep_times(one_trace, two_traces, errors)
    report_calibration(calibration_before, calibration_state(znl))


def report_sweep_times(one_trace, two_traces, errors: list[str]):
    details = (
        f"one trace: SWE:TIME? {one_trace[0]:.4g} s, measured {one_trace[1]:.4g} s; "
        f"two traces: SWE:TIME? {two_traces[0]:.4g} s, measured {two_traces[1]:.4g} s"
    )
    report("P6", "INFO", details)
    if errors:
        report("P6", "FAIL", f"errors during trace setup: {errors}")


def report_calibration(before: dict[str, str], after: dict[str, str]):
    details = f"before {before}, after {after}"
    if before["SENS1:CORR?"] in ("0", "OFF"):
        report("P7", "INFO", details + " (no calibration was active: inconclusive)")
        return
    report("P7", "PASS" if before == after else "FAIL", details)


# P1, P2, P4, P5: groups with per-pass reads


def configure_test_sweep(znl: Znl, points: int, if_bandwidth: float, sweeps: int):
    for command in [
        "INIT1:CONT OFF",
        f"SENS1:SWE:POIN {points}",
        f"SENS1:BAND {if_bandwidth}",
        "SENS1:AVER:MODE RED",
        f"SENS1:AVER:COUN {sweeps}",
        "SENS1:AVER ON",
    ]:
        znl.write(command)
    report("--", "INFO", f"test sweep: SWE:TIME? = {znl.sweep_time():.4g} s")


def check_counting_during_group(znl: Znl, sweeps: int) -> GroupLog:
    """P2: run a group, reading S21 sweep k as soon as NSW:COUN? shows k."""
    log = run_group_reading_passes(znl, sweeps, [S21])
    is_complete_when_counted = passes_match_history(znl, log)
    is_live = len(set(log.counts)) > 2 and is_monotonic(log.counts)
    is_responsive = log.max_query_s < znl.sweep_time()
    errors = znl.errors()
    passed = is_complete_when_counted and is_live and is_responsive and not errors
    details = (
        f"counts seen {sorted(set(log.counts))}, longest NSW:COUN? {log.max_query_s:.3f} s, "
        f"group {log.duration_s:.3f} s, mid-group reads equal history: "
        f"{is_complete_when_counted}, errors {errors}"
    )
    report("P2", "PASS" if passed else "FAIL", details)
    return log


def check_history_averaging(znl: Znl, sweeps: int):
    """P1 and P5, from the history and the final average of the last group."""
    history = np.array(read_history(znl, sweeps, S21))
    final = znl.averaged_trace(S21)
    scatter = relative_deviation(history[1], history[0])
    if_raw = relative_deviation(history.mean(axis=0), final)
    if_averaged = relative_deviation(history[-1], final)
    details = (
        f"sweep-to-sweep scatter {scatter:.3g}; final vs mean(history) {if_raw:.3g}, "
        f"final vs last history entry {if_averaged:.3g}"
    )
    if scatter < EQUAL_TOLERANCE:
        report("P1", "INFO", details + " (too little noise: inconclusive)")
        return
    returns_average = if_averaged < if_raw
    report("P1", "INFO", details + f" -> NSW_RETURNS_AVERAGE = {returns_average}")
    deviation = min(if_raw, if_averaged)
    verdict = "PASS" if deviation < EQUAL_TOLERANCE else "FAIL"
    report("P5", verdict, f"computed mean vs instrument average: {deviation:.3g}")


def check_both_traces_mid_group(znl: Znl, sweeps: int, reference: GroupLog):
    """P4: alternate the active trace while the group runs."""
    log = run_group_reading_passes(znl, sweeps, [S21, S11])
    errors = znl.errors()
    is_complete = znl.sweeps_done() == sweeps
    matches_history = passes_match_history(znl, log)
    traces_differ = not np.array_equal(log.passes[S21][0], log.passes[S11][0])
    slowdown = log.duration_s / reference.duration_s
    passed = is_complete and matches_history and traces_differ and not errors
    details = (
        f"all {sweeps} sweeps: {is_complete}, reads equal history: {matches_history}, "
        f"S21 != S11: {traces_differ}, duration {slowdown:.2f}x of P2, errors {errors}"
    )
    report("P4", "PASS" if passed else "FAIL", details)


# P3: stopping a group


def stop_by_device_clear(znl: Znl):
    pass  # the device clear and *CLS that precede every method


def stop_by_continuous_toggle(znl: Znl):
    znl.write("INIT1:CONT ON")
    znl.write("INIT1:CONT OFF")


def stop_by_single_sweep(znl: Znl):
    znl.write("SENS1:SWE:COUN 1")
    znl.write("INIT1")


STOP_METHODS = {
    "device clear + *CLS": stop_by_device_clear,
    "+ INIT1:CONT ON, OFF": stop_by_continuous_toggle,
    "+ SWE:COUN 1, INIT1": stop_by_single_sweep,
}


def wait_for_first_sweep(znl: Znl, timeout_s: float):
    deadline = time.monotonic() + timeout_s
    while znl.sweeps_done() < 1:
        if time.monotonic() > deadline:
            raise ProbeError("no sweep counted before the deadline")
        time.sleep(POLL_INTERVAL_S)


def check_stop_method(znl: Znl, name: str, stop):
    sweep_time = znl.sweep_time()
    znl.start_group(STOP_TEST_SWEEPS)
    wait_for_first_sweep(znl, group_timeout(znl, 1))
    count_at_stop = znl.sweeps_done()
    znl.session.clear()
    znl.write("*CLS")
    stop(znl)
    started = time.monotonic()
    znl.query("*OPC?", timeout_s=group_timeout(znl, STOP_TEST_SWEEPS))
    settle_s = time.monotonic() - started
    count_after = znl.sweeps_done()
    # A sweep still running after *OPC? would show up in the count later.
    time.sleep(STOP_SETTLE_SWEEPS * sweep_time)
    count_later = znl.sweeps_done()
    errors = znl.errors()
    is_stopped = settle_s < 2 * sweep_time and count_later == count_after
    details = (
        f"{name}: *OPC? after {settle_s:.3f} s (sweep {sweep_time:.3f} s), "
        f"NSW:COUN? {count_at_stop} at stop, {count_after} after, "
        f"{count_later} after {STOP_SETTLE_SWEEPS} more sweep times, errors {errors}"
    )
    report("P3", "PASS" if is_stopped else "FAIL", details)


def check_stop_methods(znl: Znl):
    for name, stop in STOP_METHODS.items():
        try:
            check_stop_method(znl, name, stop)
        except (ProbeError, pyvisa.VisaIOError) as error:
            report("P3", "FAIL", f"{name}: {error}")
            znl.query("*OPC?", timeout_s=group_timeout(znl, STOP_TEST_SWEEPS))


# P8: sweep history memory


def check_history_memory(znl: Znl, sweeps: int):
    """Run a group of `sweeps` sweeps at the maximum number of points."""
    for command in [
        "SENS1:AVER OFF",
        f"SENS1:SWE:POIN {MAX_POINTS}",
        f"SENS1:BAND {HISTORY_IF_BANDWIDTH_HZ}",
    ]:
        znl.write(command)
    report("P8", "INFO", f"history test: {sweeps} sweeps of {znl.sweep_time():.3g} s")
    timeout_s = group_timeout(znl, sweeps)
    znl.set_timeout(SLOW_TIMEOUT_S)
    try:
        run_history_group(znl, sweeps, timeout_s)
    except (ProbeError, pyvisa.VisaIOError) as error:
        details = f"{error}; longest answer before {znl.longest_query_s:.3f} s"
        report("P8", "FAIL", details)
    finally:
        znl.set_timeout(VISA_TIMEOUT_S)


def run_history_group(znl: Znl, sweeps: int, timeout_s: float):
    znl.longest_query_s = 0.0
    znl.start_group(sweeps)
    duration_s = znl.wait_group(timeout_s)
    longest_query_s = znl.longest_query_s
    count = znl.sweeps_done()
    read_started = time.monotonic()
    first, last = znl.history_sweep(S21, 1), znl.history_sweep(S21, sweeps)
    read_s = (time.monotonic() - read_started) / 2
    errors = znl.errors()
    is_complete = count == sweeps and len(first) == len(last) == MAX_POINTS
    details = (
        f"{MAX_POINTS} points x {sweeps} sweeps: group {duration_s:.1f} s, "
        f"longest *ESR? answer during the group {longest_query_s:.3f} s, "
        f"NSW:COUN? {count}, read of one sweep {read_s:.3f} s, errors {errors}"
    )
    report("P8", "PASS" if is_complete and not errors else "FAIL", details)


# settings


def save_settings(znl: Znl) -> dict[str, str]:
    return {header: znl.query(f"{header}?") for header in SAVED_SETTINGS}


def restore_settings(znl: Znl, settings: dict[str, str]):
    znl.session.clear()
    znl.write("*CLS")
    stop_by_continuous_toggle(znl)  # a device clear alone does not stop (P3)
    for header, value in settings.items():
        znl.write(f"{header} {value}")
    errors = znl.errors()
    report("--", "FAIL" if errors else "INFO", f"settings restored, errors {errors}")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("resource", help="VISA resource, e.g. TCPIP::<host>::hislip0")
    parser.add_argument("--points", type=int, default=201)
    parser.add_argument("--if-bandwidth", type=float, default=1e3, help="Hz")
    parser.add_argument("--sweeps", type=int, default=5, help="sweeps per group (>= 2)")
    parser.add_argument("--history-sweeps", type=int, default=100,
                        help=f"sweeps at {MAX_POINTS} points for P8, 0 to skip")  # fmt: skip
    args = parser.parse_args()
    if args.sweeps < 2:
        parser.error("--sweeps must be at least 2, NSW needs SWE:COUN > 1")
    return args


def run_checks(znl: Znl, args: argparse.Namespace):
    check_trace_setup(znl)
    configure_test_sweep(znl, args.points, args.if_bandwidth, args.sweeps)
    reference = check_counting_during_group(znl, args.sweeps)
    check_history_averaging(znl, args.sweeps)
    check_both_traces_mid_group(znl, args.sweeps, reference)
    check_stop_methods(znl)
    if args.history_sweeps > 0:
        check_history_memory(znl, args.history_sweeps)


def main():
    args = parse_args()
    znl = Znl(args.resource)
    check_identity(znl)
    settings = save_settings(znl)
    try:
        check_byte_order(znl)
        run_checks(znl, args)
    finally:
        restore_settings(znl, settings)


if __name__ == "__main__":
    main()
