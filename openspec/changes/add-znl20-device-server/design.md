# Design

## Context

The repository is empty: this change creates the whole device server. See proposal.md for motivation and the specs for the required behavior.

Instrument facts that shape the design (ZNL/ZNLE user manual v23, FW 1.80; copy in the personal wiki, `projects/pytango-RohdeSchwarzVNA/assets/`):

- Settings: `SENS1:FREQ:CENT|SPAN|STAR|STOP`, `SENS1:SWE:POIN` (1 to 100001), `SENS1:BAND` (1 Hz to 500 kHz, rounded to 1-1.5-2-3-5-7 steps), `SOUR1:POW`, `OUTP`, `SENS1:AVER[:STAT]`, `SENS1:AVER:COUN` (1 to 1000), `SENS1:AVER:MODE RED`, `SENS1:AVER:CLE`, `SENS1:SWE:TIME?`, `SENS1:CORR?`.
- **No remote signal marks the end of a sweep in continuous mode.** The OPERation status register is unused, and there is no ABORt in the VNA command set. In single-sweep mode, `INIT1; *OPC` sets ESR bit 0 at the end of the group, and `CALC1:DATA:NSW:COUN?` counts the finished sweeps of a group with `SWE:COUN > 1`.
- `CALC1:DATA:NSW:FIRS? SDAT, k` reads sweep k of the group for the **active** trace. The manual shows forward reading during the group without synchronization (p. 1141).
- Remote display updates are off by default (`SYST:DISP:UPD`, *RST OFF).
- `STAT:QUES:INT:HARD[:EVEN]?` contains receiver overload (bit 3), unleveled output power (bit 2) and reference lock failure (bit 1). Reading it clears it.

The user's LightField device server (`pytango-LightField`) sets the house style: `src/` package, pytango ≥10 high-level API, a worker thread that owns acquisition, an injectable backend factory for tests against a fake, MOVING as the busy state for Sardana.

## Goals / Non-Goals

**Goals:**
- Keep instrument I/O, acquisition logic and Tango glue in separate modules, so acquisition can be tested without Tango and the device can be tested without hardware.
- Every published trace comes from complete sweeps.
- Instrument behavior that the manual leaves open is checked on the bench before the acquisition code depends on it.

**Non-Goals:**
- Channels other than 1, segmented, power or CW sweeps, S12/S22, time-domain.
- Calibration procedures, cal-set loading, Touchstone export.
- Spectrum analyzer mode (no B1 option).
- A Sardana controller (a separate project can wrap this device).

## Decisions

### D1. Package layout

```
src/tango_rohdeschwarz_vna/
  scpi.py         RohdeSchwarzInstrument: VISA session, write+error check, queries,
                  binary trace reads, setting helpers. No Tango, no threads.
  acquisition.py  InstrumentWorker: the one thread that talks to the
                  instrument. Settings cache, write requests, groups, passes,
                  stop/abandon. Reports through callbacks. No Tango.
  conversion.py   complex -> dB / wrapped phase (pure).
  device.py       RohdeSchwarzVNA(Device): attributes, commands, state/status, events.
tools/znl_probe.py  bench probe (D10)
tests/fakes.py      FakeZnl: SCPI-level fake instrument (D11)
```

Alternative: one module like the old LightField server. Rejected, because the acquisition thread logic is the hard part and needs tests without Tango.

### D2. VISA access: pyvisa + pyvisa-py over HiSLIP, owned by one worker thread

`RohdeSchwarzInstrument` opens `visa_resource` with the `@py` backend, so no NI-VISA is needed on Linux. Only the `InstrumentWorker` thread (D5) uses it, so it needs no lock. Client threads never wait on the instrument: they read from the settings cache (D9) and hand writes to the worker (D8). This follows from the bench results: after a settings change, the first `INIT` blocks the instrument's remote interface for about 55 µs per point (5.5 s at 100001 points), longer than the default 3 s Tango client timeout.

Writes are followed by `SYST:ERR?` until "No error". An error raises `InstrumentError(message)`, which the device turns into a DevFailed (spec: instrument errors on commands).

The VISA timeout is `5 s + 100 µs × points`, which covers that pause with margin. `RohdeSchwarzInstrument` updates it whenever it reads `points` (at Init, after writes, at every cache refresh). A VISA error or timeout is a communication failure: the worker reports it and the device enters FAULT. There is no separate measurement deadline (spec: measurement failure).

Alternative: raw socket on port 5025. It is simpler, but HiSLIP gives device clear (needed for D7) and proper message termination.

### D3. Trace data transfer

At Init: `FORM REAL,64`. Traces are read with `query_binary_values(..., datatype='d')`. The byte order is little-endian (`FORM:BORD SWAP`, bench P8), the pyvisa default. `SDAT` returns interleaved re/im, which is reshaped to complex128. `frequency` comes from `CALC1:DATA:STIM?` once per group, since settings cannot change within a group (D8).

### D4. Init sequence (channel 1 ownership)

```
*IDN? -> must contain "ZNL"           else FAULT
*CLS
SYST:DISP:UPD ON
FORM REAL,64
INIT1:CONT OFF
CALC1:PAR:DEL:CALL                    (delete all channel 1 traces)
CALC1:PAR:SDEF 'Trc_S21','S21'        CALC1:PAR:SDEF 'Trc_S11','S11'
DISP:WIND1:STAT ON; DISP:WIND1:TRAC1:FEED 'Trc_S21'; DISP:WIND1:TRAC2:FEED 'Trc_S11'
SENS1:AVER:MODE RED
```

There is no `*RST`, and sweep settings are not written (spec: sweep settings kept). Whether the calibration survives deleting and re-creating traces is bench check P7. If it does not, Init must re-apply the active cal set, which would need a spec change.

### D5. Instrument worker: requests, cache refresh, group and pass loop

`InstrumentWorker` runs one thread with this loop:

```
loop:
  take the next request (write, start, stop), waiting up to the poll
  interval (50 ms while a group runs, 200 ms idle), and run it
  group running: poll the group (below)
  refresh due (every 1 s, also during groups): read all settings
  and SENS1:CORR? into the cache (D9)
```

A group (N = `AVER:COUN` if averaging, else 1):

```
start:  SENS1:AVER:CLE; SENS1:SWE:COUN N; *CLS; INIT1; *OPC
        frequency <- CALC1:DATA:STIM?
poll:
  N > 1:  m <- min(CALC1:DATA:NSW:COUN?, N-1)
          for k in (done+1 .. m):
              for trace in (S21, S11):
                  CALC1:PAR:SEL trace; data_k <- CALC1:DATA:NSW:FIRS? SDAT,k
              check STAT:QUES:INT:HARD?; publish(pass k)
  *ESR? bit 0 set -> group done:
          S21, S11 <- CALC1:DATA:TRAC? '<trc>', SDAT   (instrument's average)
          publish the passes the last poll missed, then
          publish(pass N, final)  (pass N never comes from NSW)
```

With N = 1 the NSW commands are unavailable (they need `SWE:COUN > 1`), so only the ESR branch runs.

Hardware flags are read once per pass (reading clears them) and accumulated for the measurement, which decides ALARM at its end. An `InstrumentError` during a measurement (for example `-225 Out of memory`) stops the group and ends the measurement with the error text, which the device shows in the status. It is not a communication failure, so the state does not become FAULT.

`*OPC` (not `*OPC?` or `*WAI`) keeps the instrument answering queries during the group (bench check P2). `SWE:TIME?` is not used for timing: it counts only data capture (bench P6 and the follow-up measurements).

### D6. Per-pass data: the instrument's running average

With averaging on, `NSW:FIRS? SDAT,k` returns the instrument's REDuce average after sweep k (bench P1), so the worker publishes it directly. The final pass comes from the instrument's averaged trace (D5), so the last event always matches the display. The server computes no averages.

Alternative: average only in the server, with instrument averaging off. Rejected, because the front panel must show averaged data (user decision).

### D7. Stop and abandoning a group

There is no ABORt in the VNA command set. Bench check P3 found that a device clear alone does not stop the sweeps (it only discards the pending `*OPC`), while toggling continuous mode does. Stop:
1. sets the discard flag under the device's publish lock, so no event of the running group is pushed after `Stop` returns;
2. queues a stop request. The worker sends a VISA device clear (`resource.clear()`), `*CLS`, `INIT1:CONT ON` and `INIT1:CONT OFF`, and reports the group as stopped. The device then leaves MOVING.

Toggling continuous mode resets the NSW count to 0. If the worker is blocked in the instrument's preparation pause, the stop runs when the pause ends; the state stays MOVING until then.

### D8. Writes

- During `Acquire`, `is_allowed` hooks reject writes to sweep attributes (spec).
- Otherwise the write handler checks the range and the averaging memory limit (`points × average_count ≤ 60 000 000` with averaging on, against the cached values), then submits a write request to the worker and waits for it. If the worker has not claimed the request within 500 ms, the handler cancels it and fails with "instrument busy" (spec: writes when the instrument is busy). Claiming and cancelling are done under one lock, so a cancelled request is never applied. Once claimed, the handler waits for the result: the write, the error check and the read-back, which take milliseconds.
- During free run the worker abandons the group (D7; it publishes nothing more for it), applies the write, reads back the coupled values, updates the cache, and starts the next group. All instrument access stays on one thread, so a setting can never change halfway through a group the server is reading from.

### D9. Tango device

- States as in the spec: INIT, ON, MOVING, ALARM, FAULT. Status is built from parts: identification, RF-off notice, data-quality notice, failure text.
- Data attributes are `DevDouble` spectrum with `max_dim_x=100001`. Change events are enabled for code pushes with `set_change_event(name, True, False)` on all data attributes, `passes_done` and the four frequency attributes.
- Event publishing: cppTango takes the device monitor for every `push_change_event`, and Tango requests hold it while they run. A request that waits for the worker (Stop, a write) would deadlock with a worker that pushes events, until the 3.2 s monitor timeout (seen in a test). So the worker never calls Tango: its listener callbacks only queue jobs. A publisher thread runs each job under `tango.AutoTangoMonitor`, storing all values first and then pushing the events (spec: consistent set). Run-bound jobs carry a token; Stop replaces it after the worker has stopped publishing, so queued passes of the stopped run are dropped. All device state is touched only under the monitor, so the device needs no lock of its own. Init starts a new job queue and publisher; the old publisher drops what is left in its queue, so a late failure of the closed session cannot put the new one into FAULT. The worker makes no instrument call after closing the session and fails requests still queued.
- Setting attributes and `calibration_active` are read from the worker's cache. Each cache entry holds the value and the time of its last refresh. The read method returns `(value, time, quality)` with quality WARNING when the entry is older than 3 s (spec: reads are served from a cache). Not INVALID: Tango does not transmit the value of an INVALID attribute, so the client would get None (user decision 2026-12-11). The refresh interval (1 s) and the validity (3 s) are class attributes, so tests can shorten them.
- Coupled frequency writes: the worker reads all four back after a write, updates the cache, and the device pushes four events.
- Writable attributes are not memorized.
- `RohdeSchwarzVNA.instrument_factory` is a class attribute (`RohdeSchwarzInstrument` by default) that tests override with `FakeZnl`, as `lightfield_factory` does in pytango-LightField.

### D10. Bench probe first

`tools/znl_probe.py <resource>` runs these checks and prints a report. They come first in tasks.md, because D4 to D7 depend on the answers:

| # | Check | Design affected |
|---|---|---|
| P1 | NSW data with AVER ON: raw or running average? | D6 constant |
| P2 | `NSW:COUN?` answers during `INIT; *OPC`; sweep k is complete when counted | D5 |
| P3 | How to stop a running single-sweep group | D7 |
| P4 | `CALC:PAR:SEL` + NSW read of both traces mid-group | D5 (see risks) |
| P5 | Computed REDuce mean equals the instrument's final average | D6 |
| P6 | Sweep time with two traces vs one | spec note only |
| P7 | Calibration kept after trace delete/create | D4 |
| P8 | Binary byte order; `*IDN?`; `*OPT?`; sweep history memory at 100001 pts × large N | D3, limits |

### D11. Tests

- `FakeZnl` interprets the SCPI subset used by `RohdeSchwarzInstrument` (string parsing, no VISA). It has coupled frequencies, IF bandwidth rounding, an error queue, a sweep clock that the test advances step by step (`advance_sweeps(n)`), NSW counters returning the running average, the ESR OPC bit, stop by continuous-mode toggle, and hardware flags that can be injected. A test can make it stop answering until released (preparation pause) or fail (communication loss). Its behavior follows the probe results.
- Unit tests: `conversion.py` (pure), `InstrumentWorker` against `FakeZnl` (pass sequence, final pass, stop, abandon, cache refresh, busy writes, communication failure, N = 1).
- Device tests: `DeviceTestContext` with a `FakeZnl` factory (states, attributes, read-back, events, write rules).
- Hardware tests marked `znl`, which run only when `ZNL_RESOURCE` is set.

### D12. Packaging

`pyproject.toml` (setuptools, `src/` layout), dependencies `pytango>=10`, `numpy`, `pyvisa`, `pyvisa-py`; optional `test = [pytest]`; console script `RohdeSchwarzVNA = tango_rohdeschwarz_vna.device:main`. `environment.yml` for conda-forge like the LightField project. MIT license, as in the LightField project.

## Bench results

Runs on 2026-12-11 with `tools/znl_probe.py` (default arguments: 201 points, 1 kHz IF bandwidth, 5 sweeps per group), plus follow-up timing measurements with scratch scripts. Channel 1 had no calibration.

- `*IDN?`: `Rohde-Schwarz,ZNL20-2Port,1323.0012K20/200371,1.80`, so firmware 1.80, which matches the manuals.
- `*OPT?`: `ZNL20-B22` (extended power range), no B1.

| # | Result | Decision |
|---|---|---|
| P1 | With AVER ON, `NSW:FIRS? SDAT,k` returns the **running average** after sweep k, not the raw sweep. The last history entry equals the final averaged trace exactly; the mean of the history entries does not (4 % off, sweep-to-sweep scatter 9 %). | D6: per-pass data comes straight from NSW. The server computes no averages. |
| P2 | PASS. `NSW:COUN?` answers during `INIT; *OPC` within 3 ms and counts 0, 1, 2, 3, 4 before ESR bit 0 is set. Sweep k read as soon as it is counted equals the same entry read after the group. | D5 as designed. |
| P3 | Device clear + `*CLS` alone: `*OPC?` returns after 3 ms, but the **sweeps go on** (count 1, then 4 three sweep times later). Adding `INIT1:CONT ON`, `OFF`: stopped, `*OPC?` after 17 ms, count reset to 0 and stays there. `SWE:COUN 1` + `INIT1`: one more sweep (0.31 s), then stopped. | D7: device clear, `*CLS`, `INIT1:CONT ON`, `INIT1:CONT OFF`. |
| P4 | PASS. Switching `CALC1:PAR:SEL` between Trc_S21 and Trc_S11 and reading NSW for both mid-group: no errors, all 5 sweeps run, reads equal the history, S21 and S11 differ, the group takes 0.99× as long as in P2. | D5 as designed; no S21-only fallback. |
| P5 | Trivially PASS (deviation 0), because NSW returns the average (P1). | No server-side mean to check. |
| P6 | One and two traces give the same `SWE:TIME?` (24 ms) and the same measured single sweep (66 ms). `SWE:TIME?` counts only data capture (as the manual says), so real sweeps take much longer; see the timing table below. No sweep time attribute (user decision 2026-12-11: it would mislead). No timing is derived from `SWE:TIME?` (D5). |
| P7 | Skipped: the unit has no calibration yet (`SENS1:CORR?` 0, `SENS1:CORR:DATE?` empty, before and after the trace setup). User decision to skip. | Open (Risks). `calibration_active` is read from `SENS1:CORR?`; check `SENS1:CORR:DATE?` too once a calibration exists. |
| P8 | Byte order PASS: `FORM:BORD?` is `SWAP` (little-endian), and the stimulus reads 5 kHz to 20 GHz. History memory, with both traces: groups start and the history reads fine up to 600 sweeps at 100001 points (6.0·10⁷ points × sweeps), 900 at 70001 (6.3·10⁷) and 1000 at 50001. They fail at 650 × 100001 (6.5·10⁷) and 1000 × 70001 (7.0·10⁷): `NSW:COUN?` returns an empty string and the error queue holds `-225,"Out of memory"`. | D3: little-endian. Limit `points × N ≤ 60 000 000` (D8, spec: averaging memory limit). |

Timing at 500 kHz IF bandwidth, groups of 3 sweeps (per-sweep time from the instants the NSW count goes up):

| Points | `SWE:TIME?` | Real time per sweep | First answer after the first `INIT` after a settings change |
|---|---|---|---|
| 201 | 0.4 ms | ≈ 30 ms | 0.03 s |
| 1001 | 2.1 ms | ≈ 105 ms | 0.07 s |
| 10001 | 21 ms | ≈ 0.50 s | 0.55 s |
| 30001 | 62 ms | ≈ 1.22 s | 1.64 s |
| 100001 | 0.21 s | ≈ 3.7 s | 5.4 s |

- Real sweep time ≈ `SWE:TIME?` + 25 ms + 35 µs × points (rough fit). At 1 kHz IF bandwidth and 201 points, the factor is only 1.15.
- The pause before the first answer happens only at the first `INIT` after a settings change (5.5 s at 100001 points); repeated `INIT`s with unchanged settings answer within 20 ms. Changing only the IF bandwidth and back also causes it (4.6 s), and so does a new `SWE:COUN` (5 s to 8.6 s at 100001 points). During the pause the instrument answers no query (D2).
- Frequency coupling (checked with `RohdeSchwarzInstrument`): a frequency outside 5 kHz to 20 GHz, or a span above 20 GHz − 5 kHz, is rejected with `-222 "Data out of range"`. A center write keeps the center and shrinks the span to fit; a span write keeps the span and moves the center; a start above stop moves stop to start + 1 Hz, and a stop below start moves start to stop − 1 Hz.
- Stopping a group (D7) takes longer with a larger history: at 100001 points, 0.95 s for N = 100 and 5 s for N = 600; at 50001 points, 4.5 s for N = 1000.

## Risks / Trade-offs

- [Preparation pause after settings changes] → Up to about 5.5 s at 100001 points without answers. Handled by the worker and the cache (D2, D8, D9): reads return WARNING quality, writes fail as busy after 500 ms, and the VISA timeout allows for it.
- [Sweep history memory at large points × N (P8)] → The instrument fails between 6.3·10⁷ and 6.5·10⁷ points × sweeps (two traces). The device keeps `points × N ≤ 60 000 000` (spec: averaging memory limit). The limit was measured on one unit with firmware 1.80; other firmware or more traces may lower it.
- [Calibration lost when traces are recreated (P7)] → Not checked: the unit has no calibration yet (user decision 2026-12-11 to skip). Check it once a calibration exists. If it fails, Init must re-apply the active cal set, which needs a spec change.
- [Front-panel changes during a group] → The final pass still comes from the instrument, and the next group reads the settings fresh. Not prevented. The front panel stays usable on purpose.
- [Init replaces manual channel 1 setups] → Accepted (user decision); documented in the README.
- [Polling load at short sweeps] → The poll interval is 50 ms. For very fast sweeps, several passes are published per poll, and events can lag up to one poll interval.

## Migration Plan

New server, so nothing to migrate. Deployment:
1. Create the conda environment and `pip install` the package.
2. Register `RohdeSchwarzVNA/<instance>` with the `visa_resource` property.
3. Start it with `RohdeSchwarzVNA <instance>` (or Starter).

To roll back, stop the server; the instrument stays usable from its front panel (channel 1 keeps the server's traces until changed by hand).
