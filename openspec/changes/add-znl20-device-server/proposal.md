# Proposal

## Why

The R&S ZNL20 vector network analyzer can be controlled only from its front panel or from ad-hoc scripts. To use it in Tango/Sardana measurements, it needs a device server that sets up the frequency sweep, starts measurements on demand or in free run, and publishes S21 and S11 traces as Tango attributes and events. No Python driver from R&S exists, so the server talks to the instrument in plain SCPI.

## What Changes

- New pip-installable package `tango-rohdeschwarz-vna` (import name `tango_rohdeschwarz_vna`) with a Tango device class `RohdeSchwarzVNA` and a console script `RohdeSchwarzVNA`. It runs on Linux and Windows.
- **Connection**: pyvisa with the pyvisa-py backend over HiSLIP. The resource string comes from the device property `visa_resource` (e.g. `TCPIP::<host>::hislip0`).
- **Instrument setup**: the server owns VNA channel 1. At Init it replaces the channel 1 traces with one S21 trace and one S11 trace, both measured in one port-1 sweep, and switches the channel to single-sweep mode. It never sends `*RST`, so calibration and other channels stay untouched.
- **Sweep settings** as Tango attributes: center, span, start and stop frequency (coupled, all four kept consistent), number of points, IF bandwidth, source power, RF output on/off, averaging on/off, and average count. There is no sweep time attribute: the instrument's sweep time excludes processing and can be far too low. Values are always reported as read back from the instrument; no attribute is memorized.
- **Instrument worker**: one thread owns all instrument I/O. Client reads come from a settings cache it refreshes every second, so they never wait for the instrument, which can stop answering for seconds while it prepares a sweep. Stale values are flagged WARNING; writes fail as busy if the worker cannot take them within 500 ms.
- **Acquisition**:
  - `Acquire` runs one measurement (one averaging group) without blocking the client; the state goes ON → MOVING → ON.
  - `StartFreeRun` repeats measurements until `Stop`.
  - Averaging is done by the instrument in REDuce mode, so the front panel shows the averaged trace.
- **Data**: `frequency`, `s21_db`, `s21_phase`, `s11_db`, `s11_phase` as 1-D arrays computed from the complex trace data. A change event follows every averaging pass, together with a pass counter.
- **Diagnostics**: communication failures set FAULT; instrument errors and data-quality flags (receiver overload, unleveled source power) are reported through the Tango state and status. A read-only attribute shows whether calibration is active.
- **Bench probe**: a `tools/` script that checks the instrument behaviors the design depends on but the manual does not specify.

## Capabilities

### New Capabilities

- `device-lifecycle`: connection, device properties, Init/delete behavior, channel 1 trace setup, the Tango state and status model, error and data-quality reporting, platform and packaging.
- `sweep-settings`: Tango attributes for the frequency range, points, IF bandwidth, source power, RF output and averaging; read-back and coupling rules; which writes are allowed while measuring.
- `trace-acquisition`: the `Acquire`, `StartFreeRun` and `Stop` commands, averaging groups and passes, the S21/S11 data attributes, counters and change events.

### Modified Capabilities

None (no existing specs).

## Impact

- New code: the package under `src/tango_rohdeschwarz_vna/`, tests under `tests/` (against a fake SCPI instrument, plus tests that are skipped without hardware), a probe script in `tools/`, `pyproject.toml`, `environment.yml`, `README.md`.
- Dependencies: Python ≥3.11, pytango ≥10, numpy, pyvisa, pyvisa-py.
- Instrument: ZNL20 in VNA mode (no B1 option needed), reachable over LAN with HiSLIP. Firmware 1.80 manuals are the reference. Whatever is set up by hand in channel 1 is replaced when the server starts.
- Tango database: one new device class `RohdeSchwarzVNA` with the property `visa_resource`.
