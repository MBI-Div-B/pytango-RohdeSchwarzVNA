import warnings

import numpy as np
import pytest

from tango_rohdeschwarz_vna.conversion import (
    interleaved_to_complex,
    magnitude_db,
    phase_deg,
)


def test_interleaved_to_complex():
    values = np.array([1.0, 2.0, -3.0, 0.5])
    np.testing.assert_array_equal(interleaved_to_complex(values), [1 + 2j, -3 + 0.5j])


def test_interleaved_to_complex_accepts_lists():
    assert interleaved_to_complex([0.0, 1.0]).tolist() == [1j]


@pytest.mark.parametrize(
    "value, expected_db",
    [(1, 0.0), (-1, 0.0), (1j, 0.0), (0.1, -20.0), (10 * np.exp(0.3j), 20.0)],
)
def test_magnitude_db(value, expected_db):
    assert magnitude_db(np.array([value]))[0] == pytest.approx(expected_db)


def test_zero_magnitude_is_minus_infinity_without_warning():
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        result = magnitude_db(np.array([0j, 1 + 0j]))
    assert result[0] == -np.inf
    assert result[1] == 0.0


@pytest.mark.parametrize("value, expected_deg", [(1, 0.0), (1j, 90.0), (-1j, -90.0)])
def test_phase_known_values(value, expected_deg):
    assert phase_deg(np.array([value]))[0] == pytest.approx(expected_deg)


def test_phase_of_minus_one_is_180():
    assert abs(phase_deg(np.array([-1 + 0j]))[0]) == pytest.approx(180.0)


def test_phase_is_wrapped():
    angles = np.linspace(-1000, 1000, 2001)
    phases = phase_deg(np.exp(1j * np.radians(angles)))
    assert np.all((phases >= -180) & (phases <= 180))
    wrapped_difference = (phases - angles + 180) % 360 - 180
    np.testing.assert_allclose(wrapped_difference, 0, atol=1e-9)
