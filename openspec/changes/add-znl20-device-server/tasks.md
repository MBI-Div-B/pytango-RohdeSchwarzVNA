# Tasks

## 1. Project scaffolding

- [x] 1.1 Create `pyproject.toml` (D12: setuptools, `src/` layout, deps `pytango>=10`, `numpy`, `pyvisa`, `pyvisa-py`, extra `test = [pytest]`, script `RohdeSchwarzVNA`, pytest markers `znl`), `environment.yml`, `LICENSE` (MIT), `.gitignore`, and empty modules `src/tango_rohdeschwarz_vna/{__init__,scpi,acquisition,conversion,device}.py`. Verify: `pip install -e .[test]` succeeds in a fresh conda env and `pytest` runs (0 tests, exit code 5 accepted).
- [x] 1.2 Write the `README.md` skeleton: purpose, installation (conda env + pip), Tango registration with the `visa_resource` property, and a warning that Init replaces the channel 1 traces. Verify: the install commands in the README work as written in a fresh env.

## 2. Bench probe (before any acquisition code)

- [x] 2.1 Write `tools/znl_probe.py <resource>` implementing checks P1 to P8 from design D10. Each check prints PASS/FAIL/INFO with the measured values, and the script restores the instrument's channel 1 sweep settings at the end. Verify: `python tools/znl_probe.py --help` runs, and the script runs against a ZNL20 without exceptions.
- [x] 2.2 Run the probe on the ZNL20 and add a "Bench results" section to `design.md` with the date, firmware (`*IDN?`), options (`*OPT?`) and the outcome of P1 to P8. Fix the decisions that depend on it: the `NSW_RETURNS_AVERAGE` value (D6), the stop method (D7), byte order (D3), and any points × N memory limit. Verify: every P row in D10 has a recorded result.
- [x] 2.3 If P2, P4 or P7 failed, revise the affected specs and design per the Risks section before starting group 5, and get the user's agreement. Verify: `openspec validate add-znl20-device-server` passes and the specs match the bench results (or the task is marked done because all three passed).

## 3. Conversion helpers

- [x] 3.1 Implement `conversion.py`: interleaved re/im → complex, 20·log10|S| in dB, and phase in degrees wrapped to -180..+180 (no running mean: the instrument's NSW data is already averaged, bench P1). Verify: `tests/test_conversion.py` covers known values (|S|=1 → 0 dB, S=-1 → ±180°, S=1j → 90°), wrapping, and zero magnitude (-inf dB handled without warnings).

## 4. Instrument layer and fake instrument

- [x] 4.1 Implement `tests/fakes.py` `FakeZnl` (D11): the SCPI subset used by the server, coupled frequencies, IF bandwidth rounding, value limits, an error queue (`SYST:ERR?`), trace catalog and delete/create, `*IDN?`/`*OPT?`, ESR/OPC, a sweep clock with `advance_sweeps(n)`, NSW counter and history returning the running average (P1), stop by `INIT1:CONT ON`/`OFF` (P3), a preparation pause that blocks queries until the test releases it, injectable hardware flags and communication failure, and the binary block format. Verify: `tests/test_fake.py` covers coupling, rounding, the error queue, NSW/OPC sequencing, and the stop toggle.
- [x] 4.2 Implement `scpi.py` `RohdeSchwarzInstrument` (D2, D3): open with `@py`, VISA timeout `5 s + 100 µs × points` updated whenever `points` is read, write with error check raising `InstrumentError`, typed getters/setters for all sweep settings, Init sequence helpers (D4), trace reads (SDAT, STIM, NSW), group start/OPC/ESR, hardware flag read, stop (device clear, `*CLS`, `INIT1:CONT ON`, `OFF`). Verify: `tests/test_scpi.py` runs it against `FakeZnl` through a fake VISA resource and checks command strings, read-back and error propagation.

## 5. Instrument worker

- [x] 5.1 Implement `acquisition.py` `InstrumentWorker` (D5, D6, D9): the one thread that uses `RohdeSchwarzInstrument`, a request queue, the settings cache with refresh every second (value + refresh time), single and free-run modes, the N = 1 path, per-pass publish callback with NSW data, the final pass from the instrument's average, hardware flag check per pass, communication failure → failure callback. Verify: `tests/test_acquisition.py` against `FakeZnl` covers the pass sequence for N = 1 and N = 4, the final pass equal to the fake's average, independent consecutive groups, data-quality flag reporting, cache refresh (including a front-panel change in the fake), and a communication failure mid-group.
- [x] 5.2 Implement stop and abandon (D7) and write requests (D8: claimed within 500 ms or cancelled and failed as busy; during free run the group is abandoned, the write applied, the new group started, the result returned to the caller). Verify: tests cover Stop mid-group (no publish after Stop, no further sweeps in the fake), Stop while idle, a write during free run (old group abandoned, next publish uses the new range), and a write during a preparation pause (busy after 500 ms, never applied).

## 6. Device: lifecycle and state

- [x] 6.1 Implement `RohdeSchwarzVNA` Init/delete in `device.py`: `visa_resource` property, `instrument_factory` class attribute, `*IDN?` check, Init sequence (D4) including display updates on, `calibration_active`, and FAULT handling with status texts. Verify: `tests/test_lifecycle.py` with `DeviceTestContext` + `FakeZnl` covers each device-lifecycle scenario (connection, unreachable, wrong instrument, missing property, channel 1 traces replaced, channel 2 and calibration untouched, settings kept, display on).
- [x] 6.2 Implement the state model and status composition (ON, MOVING, ALARM, FAULT sticky until Init, RF-off and data-quality notices), plus instrument errors → DevFailed without a state change. Verify: `tests/test_state.py` covers the State model, Data-quality reporting and Instrument errors scenarios.
- [x] 6.3 Add a README section on states and status meanings. Verify: the README lists every state the spec defines and when it occurs.

## 7. Device: sweep settings

- [x] 7.1 Add the sweep setting attributes (D9): units, ranges, reads from the cache with quality WARNING after 3 s, writes through the worker with read-back, coupled frequency events, no memorization, no sweep time attribute. Verify: `tests/test_settings.py` covers every sweep-settings scenario (read-back rounding, frequency outside the range rejected, center near the upper limit, coupling for center and start writes, range errors, front-panel change visible, WARNING quality during a preparation pause and VALID after it, busy write, averaging memory limit on `points`, `average_count` and `averaging` writes, no restore at startup, RF off notice).
- [x] 7.2 Add the write rules while measuring: rejected during Acquire, routed through the runner during free run (D8). Verify: tests for both "Writes while measuring" scenarios pass.
- [x] 7.3 Add an attribute table to the README (name, unit, range, SCPI command, coupling note). Verify: every attribute in the sweep-settings spec appears in the table.

## 8. Device: acquisition, data and events

- [x] 8.1 Add the `Acquire`, `StartFreeRun` and `Stop` commands with `is_allowed` rules, the data spectrum attributes (`max_dim_x=100001`), and `passes_done`, wired to the runner's callbacks. Verify: `tests/test_acquisition_device.py` covers the Acquire, Free run and Stop scenarios, array lengths, empty arrays before the first measurement, `Acquire` refused above the averaging memory limit, communication loss → FAULT, and a long preparation pause that is not a failure.
- [x] 8.2 Add change events for code pushes on data attributes and `passes_done`: store all values first, then push. Verify: `tests/test_events.py` subscribes to `s21_db` and receives one event per pass for N = 3, and reading `frequency` and `passes_done` inside the callback gives the same pass.
- [x] 8.3 Add a README section on running measurements (Acquire vs free run, averaging passes, events, a pytango client example). Verify: the example runs against the device in `DeviceTestContext` with `FakeZnl`.

## 9. Integration on the instrument

- [x] 9.1 Add hardware tests marked `znl` (run only with `ZNL_RESOURCE` set): Init on the real instrument, settings read-back, Acquire with N = 1 and N = 5 with per-pass events, the final pass matching `CALC:DATA:TRAC?`, Stop mid-group, free run with a center write, and reads during the preparation pause at 100001 points (WARNING quality, no client timeout). Verify: `ZNL_RESOURCE=TCPIP::<host>::hislip0 pytest -m znl` passes on the ZNL20, and `pytest` without the variable skips them.
- [ ] 9.2 Run the server under a Tango database: register `RohdeSchwarzVNA/<instance>`, start it with `RohdeSchwarzVNA <instance>`, watch `s21_db` events in a client during free run while the front panel shows the averaged traces converging. Verify: the observations are recorded in the README's "Tested with" line (firmware, date).

## Workflow follow-up

- Update the wiki page `projects/pytango-RohdeSchwarzVNA/pytango-RohdeSchwarzVNA.md` with the bench results and any design changes.
- Archive the change with `/opsx:archive` once all tasks are done.
