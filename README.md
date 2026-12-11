# pytango-RohdeSchwarzVNA

Tango device server for the Rohde & Schwarz ZNL20 vector network analyzer
(VNA mode). It sets up the frequency sweep of channel 1, runs S21/S11
measurements on demand (`Acquire`) or continuously (`StartFreeRun`), and
publishes the traces as Tango attributes with change events after every
averaging pass.

The server talks plain SCPI through pyvisa with the pure-Python pyvisa-py
backend over HiSLIP, so no vendor VISA library is needed. It runs on Linux and
Windows with Python ≥ 3.11 and pytango ≥ 10.

> **Warning: Init replaces the channel 1 traces.** At every Init the server
> deletes all traces of VNA channel 1 and creates its own S21 and S11 traces.
> Anything set up by hand in channel 1 (other S-parameters, memory traces, trace
> math) is lost. The sweep settings and the calibration of channel 1 are kept,
> and other channels are not touched. The server never sends `*RST`.

## Installation

```sh
conda env create -f environment.yml
conda activate znl
pip install -e .
```

For development, install the test extra and run the tests:

```sh
pip install -e '.[test]'
pytest
```

The tests run against a simulated instrument. The hardware tests (marker `znl`) are skipped unless `ZNL_RESOURCE` names a real ZNL20. They replace the channel 1 traces and change sweep settings, then restore the settings:

```sh
ZNL_RESOURCE=TCPIP::<host>::hislip0 pytest -m znl
```

## Tango registration

Register one device of class `RohdeSchwarzVNA` in the server
`RohdeSchwarzVNA/<instance>` and set its `visa_resource` property to the
instrument's VISA resource string:

```python
import tango

device = "<domain>/<family>/<member>"
info = tango.DbDevInfo()
info.server, info._class, info.name = "RohdeSchwarzVNA/<instance>", "RohdeSchwarzVNA", device
db = tango.Database()
db.add_device(info)
db.put_device_property(device, {"visa_resource": "TCPIP::<host>::hislip0"})
```

| Property | Example | Meaning |
|---|---|---|
| `visa_resource` | `TCPIP::<host>::hislip0` | VISA resource of the ZNL20 (HiSLIP preferred) |

Then start the server:

```sh
RohdeSchwarzVNA <instance>
```

## States and status

| State | When | Status text |
|---|---|---|
| INIT | While Init connects to the instrument and sets up channel 1 | "Connecting to the instrument" |
| ON | Idle, and the last measurement had no data-quality problem | Identification, then "Ready" |
| MOVING | A measurement (`Acquire`) or a free run (`StartFreeRun`) is in progress, until the instrument has stopped after `Stop` | "Acquire running" or "Free run" |
| ALARM | Idle, and the last measurement saw receiver overload or unleveled source power. The next measurement without such a problem returns the device to ON. | "Data quality: … during the last measurement" |
| FAULT | Init failed (no `visa_resource`, instrument unreachable or not answering, not an R&S ZNL) or communication failed later. FAULT stays until the next Init, even if the instrument answers again. | The reason, e.g. "Init failed: …" or "Communication with the instrument failed: …" |

The status can add these lines in ON, MOVING and ALARM:

- "RF output is off": `rf_output` is false. Measurements still run.
- "Data quality: receiver overload, unleveled source power during this measurement": a problem seen during the running measurement.
- "The last measurement failed: …": the instrument reported an error during the last measurement, e.g. `-225 "Out of memory"`. This is not a communication failure, so the state is ON.

Instrument errors on writes and commands (the instrument refuses a value) fail the Tango call with the instrument's error text and do not change the state.

## Sweep settings

All settings belong to channel 1. Reads come from a cache that the device refreshes from the instrument every second, so they never wait for the instrument. A value not refreshed for more than 3 s has quality WARNING. This happens while the instrument prepares a sweep after a settings change (up to about 5.5 s at 100001 points). After a write, the attribute shows the value the instrument read back, which may be rounded or adjusted.

| Attribute | Unit | Range checked by the device | SCPI command | Notes |
|---|---|---|---|---|
| `center_frequency` | Hz | — | `SENS1:FREQ:CENT` | Coupled: keeps the center, shrinks the span to fit 5 kHz to 20 GHz |
| `span` | Hz | — | `SENS1:FREQ:SPAN` | Coupled: keeps the span, moves the center to fit |
| `start_frequency` | Hz | — | `SENS1:FREQ:STAR` | Coupled: a start above stop moves stop to start + 1 Hz |
| `stop_frequency` | Hz | — | `SENS1:FREQ:STOP` | Coupled: a stop below start moves start to stop − 1 Hz |
| `points` | | 1 to 100001 | `SENS1:SWE:POIN` | Averaging memory limit, see below |
| `if_bandwidth` | Hz | 1 to 500000 | `SENS1:BAND` | Rounded up to the next 1-1.5-2-3-5-7 step |
| `source_power` | dBm | — | `SOUR1:POW` | Limits depend on frequency and options; the instrument checks them |
| `rf_output` | | — | `OUTP` | When off, measurements still run and the status says so |
| `averaging` | | — | `SENS1:AVER` | Averaging memory limit, see below |
| `average_count` | | 1 to 1000 | `SENS1:AVER:COUN` | Sweeps per measurement when averaging is on |
| `calibration_active` | | read-only | `SENS1:CORR?` | The device never changes calibrations |

The four frequency attributes describe one range. After writing any of them, the device pushes change events on all four. Frequencies outside 5 kHz to 20 GHz are rejected by the instrument with "Data out of range".

**Averaging memory limit:** with averaging on, `points` × `average_count` must not exceed 60 000 000. The instrument keeps every sweep of a measurement and runs out of memory at about 63 million. Writes that would exceed the limit fail with the largest allowed value, and so does `Acquire` after a front-panel change.

**Writes while measuring:** during `Acquire`, writes fail. During a free run, a write abandons the current averaging group (no final event) and the next group uses the new setting. If the instrument is busy for more than 0.5 s, for example while preparing a sweep, the write fails with "instrument busy" and is not applied.

Nothing is memorized in the Tango database: after a restart, the attributes show the instrument's current settings.

There is no sweep time attribute. The instrument's sweep time counts only data capture, and real sweeps take far longer (18 times longer at 100001 points and 500 kHz IF bandwidth).

## Measurements

A measurement is one averaging group on the instrument. With `averaging` off it is a single sweep. With `averaging` on it is `average_count` sweeps, and the instrument averages them (mode REDuce).

- `Acquire` starts one measurement and returns at once. The state is MOVING until the measurement ends, then ON (or ALARM, see above). Settings can't be written meanwhile.
- `StartFreeRun` repeats measurements until `Stop`. Each measurement starts a new average. A settings write abandons the running measurement, and the next one uses the new setting.
- `Stop` ends either kind. When it returns, no more data events follow. A measurement stopped early does not get its final pass.

After every sweep of a measurement (a *pass*), the device updates `frequency`, `s21_db`, `s21_phase`, `s11_db` and `s11_phase` together and pushes a change event on each of them, then one on `passes_done`. Pass *k* holds the running average of the first *k* sweeps; the last pass (`passes_done` equal to `average_count`) is the finished measurement. `passes_done` is 0 at the start of each measurement. Before the first measurement, the data attributes are empty.

The magnitudes are in dB (20·log₁₀|S|) and the phases in degrees from −180 to 180. The data have the instrument's calibration applied if one is active (`calibration_active`).

Example client, measuring with 10 averages and following the passes:

```python
import threading

import tango

AVERAGES = 10

vna = tango.DeviceProxy("lab/vna/1")
vna.averaging = True
vna.average_count = AVERAGES

passes = []
finished = threading.Event()
is_measuring = False  # skip the event sent on subscription


def on_s21(event):
    if event.err or not is_measuring:
        return
    passes.append(event.attr_value.value)
    print(f"pass {len(passes)} of {AVERAGES}")
    if len(passes) == AVERAGES:
        finished.set()


event_id = vna.subscribe_event("s21_db", tango.EventType.CHANGE_EVENT, on_s21)
is_measuring = True
vna.Acquire()
finished.wait(timeout=60)
vna.unsubscribe_event(event_id)

frequency, s21_db = vna.frequency, vna.s21_db  # the finished measurement
```

For a free run, call `StartFreeRun` instead of `Acquire` and `Stop` when done. Events then keep coming, and `passes_done` restarts at 1 with every new average.
