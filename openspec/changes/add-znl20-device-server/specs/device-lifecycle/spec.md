# Spec Delta

## Purpose

Defines how the ZNL20 device server connects to the instrument, which part of the instrument setup it owns, and how it reports its condition through the Tango state and status.

## ADDED Requirements

### Requirement: Instrument connection
The device SHALL connect to the instrument through the VISA resource given in the device property `visa_resource` (for example `TCPIP::<host>::hislip0`). At Init it SHALL verify that the connected instrument identifies as an R&S ZNL. Init SHALL fail into FAULT, with the reason in the status, when the property is missing, the instrument cannot be reached, or it is not a ZNL.

#### Scenario: Successful connection
- **WHEN** the device is initialized with `visa_resource` pointing at a reachable ZNL20
- **THEN** the state becomes ON and the status contains the instrument identification

#### Scenario: Instrument unreachable
- **WHEN** the device is initialized and the instrument does not answer
- **THEN** the state becomes FAULT and the status names the resource that could not be reached

#### Scenario: Wrong instrument
- **WHEN** the resource answers `*IDN?` with an identification that is not an R&S ZNL
- **THEN** the state becomes FAULT and the status quotes the identification received

#### Scenario: Property missing
- **WHEN** the device is initialized without a `visa_resource` property
- **THEN** the state becomes FAULT and the status says that `visa_resource` must be set

### Requirement: Channel 1 is owned by the device
At Init the device SHALL delete all traces of VNA channel 1 and create exactly two: one measuring S21 and one measuring S11, both shown on the display. It SHALL set channel 1 to single-sweep mode and the average mode to REDuce. It SHALL NOT send `*RST`, and SHALL NOT change other channels or the channel 1 calibration.

#### Scenario: Manual traces in channel 1
- **WHEN** channel 1 holds traces set up by hand (for example S22 and a memory trace) and the device is initialized
- **THEN** channel 1 holds only the S21 and S11 traces afterwards

#### Scenario: Other channels untouched
- **WHEN** channel 2 holds a trace set up by hand and the device is initialized
- **THEN** channel 2 and its trace are unchanged

#### Scenario: Calibration kept
- **WHEN** channel 1 has an active calibration and the device is initialized
- **THEN** the calibration is still active afterwards

#### Scenario: Sweep settings kept
- **WHEN** the device is initialized
- **THEN** the frequency range, points, IF bandwidth, source power and averaging settings of channel 1 are the same as before Init

### Requirement: Display stays live under remote control
At Init the device SHALL switch on display updates during remote operation, so the front panel keeps showing traces while the server controls the instrument.

#### Scenario: Remote session
- **WHEN** the device has been initialized and a measurement runs
- **THEN** the instrument display shows the S21 and S11 traces updating

### Requirement: Calibration state
The device SHALL provide a READ attribute `calibration_active` (bool) that is true when a calibration is applied to channel 1. It is served from the settings cache like the sweep settings (see sweep-settings). The device SHALL NOT create, load or change calibrations.

#### Scenario: Calibrated channel
- **WHEN** a calibration is active for channel 1
- **THEN** `calibration_active` reads true

#### Scenario: Uncalibrated channel
- **WHEN** no calibration is applied to channel 1
- **THEN** `calibration_active` reads false

### Requirement: State model
The device SHALL use these states: INIT while connecting and setting up; ON when idle; MOVING while a measurement or free run is in progress; ALARM when idle and the last measurement had a data-quality problem; FAULT when communication with the instrument has failed. FAULT SHALL persist until the next Init.

#### Scenario: Idle after start
- **WHEN** Init has completed without error
- **THEN** the state is ON

#### Scenario: Communication lost
- **WHEN** the instrument stops answering for longer than the communication timeout during operation
- **THEN** the state becomes FAULT, any running measurement ends, and the status describes the failure

#### Scenario: FAULT is sticky
- **WHEN** the device is in FAULT and the instrument becomes reachable again
- **THEN** the state stays FAULT until a client executes Init

### Requirement: Data-quality reporting
After each averaging pass, the device SHALL check the instrument's questionable-hardware flags. When receiver overload or unleveled source power occurred during a measurement, the device SHALL name the problem in the status and enter ALARM once the measurement ends. The next measurement without such a problem SHALL return the device to ON.

#### Scenario: Receiver overload
- **WHEN** the receiver is overloaded during an `Acquire`
- **THEN** after the measurement the state is ALARM and the status mentions receiver overload

#### Scenario: Problem cleared
- **WHEN** the device is in ALARM and the next measurement has no data-quality problem
- **THEN** the state returns to ON after that measurement

### Requirement: Instrument errors on commands
When the instrument rejects a setting or command (its error queue reports an error), the Tango write or command SHALL fail with a DevFailed whose description contains the instrument's error message. Such a rejection SHALL NOT change the state.

#### Scenario: Rejected value
- **WHEN** a client writes a value the instrument refuses
- **THEN** the write fails with the instrument's error text and the state is unchanged

### Requirement: Shutdown
Deleting the device or running Init again SHALL stop any running measurement and close the VISA session before the device is set up again. It SHALL leave channel 1 in single-sweep mode.

#### Scenario: Init during free run
- **WHEN** a client executes Init during a free run
- **THEN** the free run stops, the device reconnects, and the state becomes ON

### Requirement: Packaging and platform
The device server SHALL be installable with pip as the package `tango-rohdeschwarz-vna`. It SHALL provide a console script `RohdeSchwarzVNA` that starts the Tango server `RohdeSchwarzVNA`. It SHALL run on Linux and Windows with Python 3.11 or newer and pytango 10 or newer, without needing a vendor VISA library.

#### Scenario: Start from the command line
- **WHEN** a user runs `RohdeSchwarzVNA <instance>` in the environment where the package is installed
- **THEN** the Tango server `RohdeSchwarzVNA/<instance>` starts
