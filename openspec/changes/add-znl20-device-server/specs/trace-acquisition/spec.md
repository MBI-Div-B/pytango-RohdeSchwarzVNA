# Spec Delta

## Purpose

Defines how clients run S21/S11 measurements, either one at a time or continuously, how averaging divides a measurement into passes, what the data attributes contain, and how clients are notified of new data.

## ADDED Requirements

### Requirement: Measurement group
A measurement SHALL consist of one averaging group of N sweeps: N is `average_count` when `averaging` is true, otherwise 1. Each group SHALL start with an empty average, independent of earlier groups. While it runs, the instrument display SHALL show the averaged S21 and S11 traces.

#### Scenario: Averaging off
- **WHEN** `averaging` is false and a client executes `Acquire`
- **THEN** the instrument performs exactly one sweep

#### Scenario: Averaging on
- **WHEN** `averaging` is true, `average_count` is 10, and a client executes `Acquire`
- **THEN** the instrument performs 10 sweeps and its display shows the average of the sweeps measured so far

#### Scenario: Independent groups
- **WHEN** two `Acquire` measurements run one after the other with averaging on
- **THEN** the second measurement's data does not include sweeps from the first

### Requirement: Acquire command
`Acquire` SHALL start one measurement and return without waiting for it to finish. The state SHALL be MOVING until the measurement ends, then ON (or ALARM, see device-lifecycle). `Acquire` SHALL fail with a DevFailed when the state is MOVING or FAULT.

#### Scenario: Start and finish
- **WHEN** a client executes `Acquire` while the state is ON
- **THEN** the command returns at once, the state is MOVING, and after the last pass the state returns to ON

#### Scenario: Acquire while measuring
- **WHEN** a client executes `Acquire` while the state is MOVING
- **THEN** the command fails and the running measurement continues unaffected

#### Scenario: Long measurement
- **WHEN** a measurement lasts longer than the client's Tango timeout
- **THEN** the client receives no timeout, because `Acquire` has already returned

### Requirement: Free run
`StartFreeRun` SHALL repeat measurements back to back until `Stop` is executed. The state SHALL be MOVING throughout. It SHALL fail with a DevFailed when the state is MOVING or FAULT.

#### Scenario: Continuous groups
- **WHEN** a client executes `StartFreeRun` with averaging on and `average_count` 5
- **THEN** groups of 5 sweeps follow one another, and data events are pushed after every sweep until `Stop`

### Requirement: Stop command
`Stop` SHALL be allowed in every state except FAULT. It SHALL return without waiting for the instrument. From the moment it returns, no further data events SHALL be pushed for the running group. The device SHALL then stop the instrument's sweep, so that it starts no further sweeps, and leave MOVING once the instrument has stopped. When nothing is running, `Stop` SHALL do nothing and SHALL NOT fail.

#### Scenario: Stop free run
- **WHEN** a client executes `Stop` during a free run
- **THEN** no further data events are pushed, the instrument stops sweeping, and the state returns to ON

#### Scenario: Stop while idle
- **WHEN** a client executes `Stop` while the state is ON
- **THEN** the command succeeds and nothing changes

### Requirement: Data attributes
The device SHALL provide the READ spectrum attributes `frequency` (Hz), `s21_db`, `s21_phase`, `s11_db` and `s11_phase`, each with one value per sweep point. Magnitudes SHALL be 20·log10|S| in dB. Phases SHALL be in degrees, wrapped to the range -180 to +180. Values SHALL be computed from the complex measurement data, so the display format on the instrument does not affect them.

#### Scenario: Array lengths
- **WHEN** `points` is 401 and a measurement has finished
- **THEN** all five data attributes have 401 values

#### Scenario: Display format ignored
- **WHEN** the S21 trace is shown as a Smith chart on the instrument and a measurement finishes
- **THEN** `s21_db` and `s21_phase` still contain magnitude in dB and phase in degrees

#### Scenario: Before the first measurement
- **WHEN** no measurement has finished since Init
- **THEN** the data attributes are empty arrays

### Requirement: Data after each pass
After pass k of a group (1 ≤ k ≤ N), the data attributes SHALL hold the complex average of sweeps 1 to k of that group, converted to dB and phase. After the last pass, they SHALL equal the averaged S21 and S11 traces shown by the instrument. Each update SHALL come from complete sweeps only.

#### Scenario: Converging average
- **WHEN** a group with N = 4 runs
- **THEN** the data attributes are updated 4 times, the last update matching the instrument's averaged traces

#### Scenario: Never a partial sweep
- **WHEN** a client reads the data attributes in the middle of a sweep
- **THEN** every value it gets comes from completed sweeps

### Requirement: Pass counter
The READ attribute `passes_done` SHALL hold the number of passes completed in the current or last group (0 to N). It SHALL be 0 at the start of each group.

#### Scenario: Progress
- **WHEN** pass 3 of a group with N = 10 has completed
- **THEN** `passes_done` reads 3

### Requirement: Change events after each pass
After every pass, the device SHALL first update all data attributes and `passes_done`, then push a change event on each of them. Clients SHALL receive one event per pass and attribute without configuring polling or event thresholds.

#### Scenario: Subscribed client
- **WHEN** a client subscribes to change events on `s21_db` and a group with N = 3 runs
- **THEN** the client receives three events with the data of passes 1, 2 and 3

#### Scenario: Consistent set
- **WHEN** a client reads `frequency` and `passes_done` while handling an `s21_db` event
- **THEN** it gets the values from the same pass as the event

### Requirement: Measurement failure
When communication with the instrument fails during a measurement (a VISA error, or no answer within the communication timeout), the device SHALL end the measurement and enter FAULT with a status that describes the failure. The communication timeout SHALL allow for the instrument's pause while it prepares a sweep. The device SHALL NOT impose a measurement deadline derived from the instrument's sweep time.

#### Scenario: Communication lost during a measurement
- **WHEN** the instrument stops answering while an `Acquire` runs
- **THEN** the state becomes FAULT, the measurement ends, and the status names the communication failure

#### Scenario: Long preparation is not a failure
- **WHEN** `points` is 100001 and the instrument does not answer for 5 s after a measurement starts
- **THEN** the measurement continues and the state stays MOVING
