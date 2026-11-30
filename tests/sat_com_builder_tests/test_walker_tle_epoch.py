"""
Walker shells: the TLEs are generated at the simulation start (or at the configured epoch),
not on 1 January 2000. Otherwise, propagated to the simulation date, every plane has been
rotated by the J2 precession since 2000, and the configuration no longer tells where the
planes are.
"""

import datetime
import math

import numpy as np
import pytest
from pyorbital.astronomy import gmst
from sgp4.api import Satrec

from sat_com_builder.configuration_manager import BaseConfigurationManager
from sat_com_builder.models import SimulationProperty
from sat_com_constellation.walker_constellation.walker_propagation import (
    generate_two_line_elements,
    tle_epoch_field,
)

# 12 satellites per plane: not the "polar" branch of the generator, which shifts the mean anomaly.
PLANES, PER_PLANE = 4, 12


def _simulation_property(
    start: datetime.datetime, shell_type: str = "star", epoch=None
) -> SimulationProperty:
    constellation_property = {
        "identifier": "Test",
        "amount_of_orbit_plane": PLANES,
        "amount_of_satellite_per_orbit_plane": PER_PLANE,
        "inclination": 87.9,
        "phase_difference_between_satellites": False,
        "mean_revolution_per_day": 13.0,
    }
    if epoch is not None:
        constellation_property["epoch"] = epoch
    return SimulationProperty(
        simulation_name="walker epoch",
        start_date=f"{start:%Y-%m-%d %H:%M:%S}.000000",
        end_date=f"{start + datetime.timedelta(minutes=10):%Y-%m-%d %H:%M:%S}.000000",
        movement_model="pyorbital",
        distance_model="sklearn",
        ground_objects_properties=[],
        walker_shells=[
            {
                "type": shell_type,
                "static_addressing_plan": "EMPTY",
                "constellation_property": constellation_property,
                "orbital_connectivity_property": {
                    "adjacent_inter_satellite_shifting": 0
                },
            }
        ],
    )


def _epoch_of(line1: str, line2: str) -> datetime.datetime:
    satellite = Satrec.twoline2rv(line1, line2)
    year = (
        2000 + satellite.epochyr if satellite.epochyr < 57 else 1900 + satellite.epochyr
    )
    return datetime.datetime(year, 1, 1) + datetime.timedelta(
        days=satellite.epochdays - 1
    )


@pytest.mark.parametrize(
    "epoch, expected",
    [
        (datetime.datetime(2000, 1, 1), "00001.00000000"),
        (datetime.datetime(2026, 1, 1, 6), "26001.25000000"),
        (datetime.datetime(2024, 12, 31, 12), "24366.50000000"),  # leap year
    ],
)
def test_tle_epoch_field(epoch, expected):
    assert tle_epoch_field(epoch) == expected


def test_default_epoch_is_still_2000():
    """Direct callers of the generator keep the previous TLEs."""
    for tle in generate_two_line_elements("T", PLANES, PER_PLANE, False, 70.0, 15.0):
        assert tle.line1[18:32] == "00001.00000000"


def test_given_epoch_is_written_and_read_back():
    epoch = datetime.datetime(2026, 3, 14, 15, 9, 26)
    tles = generate_two_line_elements(
        "T", PLANES, PER_PLANE, False, 70.0, 15.0, epoch=epoch
    )
    for tle in tles:
        assert len(tle.line1) == 69 and len(tle.line2) == 69
        assert abs((_epoch_of(tle.line1, tle.line2) - epoch).total_seconds()) < 1e-3
    # The RAAN of the elements is still the configured one.
    raans = sorted({round(float(tle.line2[17:25]), 4) for tle in tles})
    assert raans == [0.0, 90.0, 180.0, 270.0]


def test_timezone_aware_epoch_is_converted_to_utc():
    paris = datetime.timezone(datetime.timedelta(hours=1))
    aware = datetime.datetime(2026, 1, 1, 7, tzinfo=paris)
    tle = generate_two_line_elements("T", 1, 1, False, 70.0, 15.0, epoch=aware)[0]
    assert tle.line1[18:32] == "26001.25000000"


def test_walker_shell_epoch_defaults_to_simulation_start():
    start = datetime.datetime(2026, 1, 1, 4, 30)
    manager = BaseConfigurationManager(
        simulation_property=_simulation_property(start)
    ).load_simulation()
    for satellite in manager.get_satellites():
        model = satellite.get_movement_model()
        assert model.line1[18:32] == tle_epoch_field(start)
    assert manager.get_walker_shells()[0].epoch == start


def test_walker_shell_keeps_a_configured_epoch():
    start = datetime.datetime(2026, 1, 1, 4, 30)
    epoch = datetime.datetime(2025, 6, 1)
    manager = BaseConfigurationManager(
        simulation_property=_simulation_property(start, epoch=epoch)
    ).load_simulation()
    assert manager.get_satellites()[0].get_movement_model().line1[
        18:32
    ] == tle_epoch_field(epoch)


@pytest.mark.parametrize("shell_type", ["star", "delta"])
def test_planes_are_at_their_configured_raan_at_the_simulation_start(shell_type):
    """
    The first satellite of each plane has a mean anomaly of 0 (no phase difference): at the
    simulation start it is on the ascending node of its plane, above longitude RAAN - GMST.
    """
    start = datetime.datetime(2026, 1, 1, 4, 30)
    manager = BaseConfigurationManager(
        simulation_property=_simulation_property(start, shell_type=shell_type)
    ).load_simulation()
    spreading = 180.0 if shell_type == "star" else 360.0
    start_gmst = math.degrees(gmst(np.datetime64(start))) % 360
    satellites = sorted(
        manager.get_satellites(), key=lambda satellite: satellite.object_id
    )

    for plane in range(PLANES):
        coordinates = satellites[plane * PER_PLANE].get_coordinates()
        expected_longitude = (plane * spreading / PLANES - start_gmst + 180) % 360 - 180
        longitude_error = (coordinates.longitude - expected_longitude + 180) % 360 - 180
        assert abs(coordinates.latitude) < 0.5
        assert abs(longitude_error) < 0.5, (
            plane,
            coordinates.longitude,
            expected_longitude,
        )
