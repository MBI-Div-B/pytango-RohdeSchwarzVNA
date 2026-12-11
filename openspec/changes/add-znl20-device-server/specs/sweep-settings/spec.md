# Spec Delta

## Purpose

Defines the Tango attributes that configure the channel 1 frequency sweep (frequency range, points, IF bandwidth, source power, RF output, averaging), how their values relate to the instrument's actual settings, and when they can be written.

## ADDED Requirements

### Requirement: Sweep setting attributes
The device SHALL provide these READ_WRITE attributes for channel 1: `center_frequency`, `span`, `start_frequency`, `stop_frequency` (Hz), `points`, `if_bandwidth` (Hz), `source_power` (dBm), `rf_output` (bool), `averaging` (bool), `average_count`. It SHALL NOT provide a sweep time attribute: the instrument's sweep time counts only data capture and can be far below the real duration of a sweep.

#### Scenario: Read settings
- **WHEN** a client reads the sweep setting attributes
- **THEN** each value equals the instrument's channel 1 setting as of the last cache refresh

#### Scenario: Setting changed on the front panel
- **WHEN** a user changes the IF bandwidth on the front panel and a client reads `if_bandwidth` more than 1 s later
- **THEN** the client gets the new front-panel value

### Requirement: Reads are served from a cache
Client reads of setting attributes SHALL NOT wait for the instrument. The device SHALL keep the values in a cache that it refreshes from the instrument at least once per second, also while a measurement runs. A read SHALL return the cached value. When the value has not been refreshed for more than 3 s, for example because the instrument does not answer while it prepares a sweep after a settings change, the read SHALL return it with quality WARNING.

#### Scenario: Instrument busy preparing a sweep
- **WHEN** `points` is 100001, a measurement starts after a settings change, and the instrument does not answer queries for 5 s
- **THEN** a client reading `center_frequency` gets the last known value at once, with quality WARNING once it is older than 3 s, and the client does not time out

#### Scenario: Cache refreshed
- **WHEN** the instrument answers again after such a pause
- **THEN** the next refresh returns the setting attributes to quality VALID

### Requirement: Values are read back from the instrument
After every write, the device SHALL read the setting back from the instrument and report the read-back value, not the requested one. This covers values the instrument rounds (IF bandwidth to its 1-1.5-2-3-5-7 steps) and coupled values it adjusts (the frequency range, see below). Frequencies outside the instrument's range (5 kHz to 20 GHz on the ZNL20) are rejected by the instrument, not limited.

#### Scenario: IF bandwidth rounded
- **WHEN** a client writes 1.1 Hz to `if_bandwidth`
- **THEN** reading `if_bandwidth` returns 1.5 Hz

#### Scenario: Frequency outside the range
- **WHEN** a client writes 25 GHz to `stop_frequency`
- **THEN** the write fails with the instrument's "Data out of range" error and `stop_frequency` is unchanged

#### Scenario: Center near the upper limit
- **WHEN** start is 1 GHz, stop is 2 GHz, and a client writes 19.9 GHz to `center_frequency`
- **THEN** `center_frequency` reads 19.9 GHz and the span is reduced to fit: `start_frequency` 19.8 GHz, `stop_frequency` 20 GHz

### Requirement: Frequency range attributes are coupled
`center_frequency`, `span`, `start_frequency` and `stop_frequency` SHALL describe the same range. A write to any one SHALL leave all four consistent with the instrument. The device SHALL push change events for all four after any of them is written.

#### Scenario: Write center
- **WHEN** start is 1 GHz, stop is 2 GHz, and a client writes 3 GHz to `center_frequency`
- **THEN** `span` reads 1 GHz, `start_frequency` 2.5 GHz, `stop_frequency` 3.5 GHz, and change events are pushed for all four

#### Scenario: Write start
- **WHEN** start is 1 GHz, stop is 2 GHz, and a client writes 1.5 GHz to `start_frequency`
- **THEN** `stop_frequency` still reads 2 GHz, `center_frequency` reads 1.75 GHz, and `span` reads 0.5 GHz

### Requirement: Value ranges
The device SHALL reject writes outside these ranges with a DevFailed that names the allowed range: `points` 1 to 100001, `if_bandwidth` 1 Hz to 500 kHz, `average_count` 1 to 1000. Other limits SHALL be left to the instrument (see instrument errors in device-lifecycle).

#### Scenario: Too many points
- **WHEN** a client writes 200000 to `points`
- **THEN** the write fails with a message stating the range 1 to 100001, and `points` is unchanged

### Requirement: Averaging memory limit
With `averaging` true, the device SHALL keep `points` × `average_count` at or below 60 000 000, because the instrument stores every sweep of a group and runs out of memory above that. A write to `points`, `average_count` or `averaging` that would exceed it SHALL fail with a DevFailed that states the limit and the largest allowed value. `Acquire` and `StartFreeRun` SHALL fail with the same message when front-panel changes exceed it.

#### Scenario: Limit exceeded on the front panel
- **WHEN** a user sets 700 averages at 100001 points on the front panel and a client executes `Acquire`
- **THEN** the command fails with the limit message and the state stays ON

#### Scenario: Too many averages at the maximum number of points
- **WHEN** `averaging` is true, `points` is 100001, and a client writes 700 to `average_count`
- **THEN** the write fails with a message naming the limit of 60 000 000 points × sweeps and the largest allowed `average_count` (599), and `average_count` is unchanged

#### Scenario: Averaging off
- **WHEN** `averaging` is false, `points` is 100001, and a client writes 1000 to `average_count`
- **THEN** the write succeeds, and switching `averaging` on afterwards fails with the limit message

### Requirement: No memorized settings
The device SHALL NOT restore sweep settings from the Tango database at startup. The instrument's current settings SHALL remain in effect after Init.

#### Scenario: Restart keeps instrument settings
- **WHEN** the center frequency was changed on the front panel while the server was stopped, and the server then starts
- **THEN** `center_frequency` reads the front-panel value

### Requirement: Writes when the instrument is busy
A write SHALL be applied by the device's instrument worker. If the worker cannot start applying the write within 500 ms, for example because the instrument is still preparing a sweep, the write SHALL fail with a DevFailed saying that the instrument is busy, and the setting SHALL stay unchanged. A write that has started SHALL complete, including its read-back, before it returns.

#### Scenario: Write during the preparation pause
- **WHEN** a client writes `source_power` while the instrument does not answer for several seconds
- **THEN** the write fails after about 500 ms with a message that the instrument is busy, and the source power is not changed later

### Requirement: Writes while measuring
While an `Acquire` measurement runs, writes to sweep setting attributes SHALL fail with a DevFailed saying that a measurement is running. During a free run, writes SHALL be accepted. The device SHALL then abandon the current averaging group and start a new group with the new settings.

#### Scenario: Write during Acquire
- **WHEN** a client writes `source_power` while an `Acquire` measurement runs
- **THEN** the write fails, the setting is unchanged, and the measurement continues

#### Scenario: Write during free run
- **WHEN** a client writes `center_frequency` during a free run
- **THEN** the write succeeds, the current group is abandoned without a final event, and the next data events use the new range

### Requirement: RF output
`rf_output` SHALL switch the instrument's RF source on or off. When it is off, measurements SHALL still run, and the device SHALL say in the status that RF is off.

#### Scenario: Measure with RF off
- **WHEN** `rf_output` is false and a client executes `Acquire`
- **THEN** the measurement runs, data events are pushed, and the status mentions that RF output is off
