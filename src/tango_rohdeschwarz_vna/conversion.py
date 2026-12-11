"""Conversions from the instrument's complex trace data to Tango attribute values."""

import numpy as np


def interleaved_to_complex(values: np.ndarray) -> np.ndarray:
    """Turn the re, im, re, im, ... values of an SDAT read into complex values."""
    return np.ascontiguousarray(values, dtype=np.float64).view(np.complex128)


def magnitude_db(trace: np.ndarray) -> np.ndarray:
    """Return 20·log10|S|; a zero magnitude gives -inf."""
    with np.errstate(divide="ignore"):
        return 20 * np.log10(np.abs(trace))


def phase_deg(trace: np.ndarray) -> np.ndarray:
    """Return the phase in degrees, wrapped to the range -180 to +180."""
    return np.angle(trace, deg=True)
