import datetime
import math
from typing import Optional

from sgp4.exporter import export_tle
from sgp4.functions import jday
from sgp4.model import Satrec
from sgp4.vallado_cpp import WGS72

from sat_com_constellation.utils import TwoLineElement, calculate_tle_line_checksum
from sat_com_model.constants import MU_KM3_S2, RE_KM

# Epoch of the TLEs when none is given: 1 January 2000, 00:00 UTC.
DEFAULT_TLE_EPOCH = datetime.datetime(2000, 1, 1)


def tle_epoch_field(epoch: datetime.datetime) -> str:
    """
    The epoch field of a TLE line 1 (columns 19-32): 2-digit year, then the day of the year
    with its fraction, e.g. 1 January 2026 06:00 UTC -> "26001.25000000".
    """
    start_of_year = datetime.datetime(epoch.year, 1, 1)
    day_of_year = 1 + (epoch - start_of_year).total_seconds() / 86400.0
    return f"{epoch.year % 100:02d}{day_of_year:012.8f}"


def _to_naive_utc(epoch: datetime.datetime) -> datetime.datetime:
    if epoch.tzinfo is not None:
        epoch = epoch.astimezone(datetime.timezone.utc).replace(tzinfo=None)
    return epoch


def generate_two_line_elements(
    constellation_name: str,
    number_of_orbits: int,
    number_of_satellites_per_plane: int,
    phase_difference: int,
    inclination_degree: float,
    mean_motion_revolution_per_day: float,
    eccentricity: float = 0.00001,
    argument_of_perigee_degree: float = 0.0,
    orbit_spreading_degree: float = 360,
    phasing_factor: Optional[int] = None,
    raan_offset_degree: float = 0.0,
    argument_of_latitude_offset_degree: float = 0.0,
    epoch: datetime.datetime | None = None,
) -> list[TwoLineElement]:
    """Generate Walker TLEs.

    Parameters
    ----------
    phasing_factor
        When provided, use the classical Walker Delta phasing
        ``360 * F * k / (P * Q)`` for plane ``k`` and disable the legacy
        odd-plane / polar tailoring.  When omitted, the historical
        ``phase_difference`` behaviour is kept for backward compatibility.
    raan_offset_degree, argument_of_latitude_offset_degree
        Global rotations of the pattern, used to reproduce a numerically
        designed constellation exactly.
    """
    """
    TLEs of a Walker constellation.

    `epoch`: the date the orbital elements hold at (RAAN, mean anomaly). Use the simulation
    start: the planes are then where the configuration puts them at the start of the
    simulation. Defaults to `DEFAULT_TLE_EPOCH` (1 January 2000): propagated to a later date,
    the Earth's flattening (J2) has rotated every plane by the same angle since.
    A timezone-aware epoch is converted to UTC.
    """
    epoch = _to_naive_utc(epoch if epoch is not None else DEFAULT_TLE_EPOCH)
    jd, fr = jday(
        epoch.year,
        epoch.month,
        epoch.day,
        epoch.hour,
        epoch.minute,
        epoch.second + epoch.microsecond / 1e6,
    )
    epoch_field = tle_epoch_field(epoch)

    satellite_counter = 0
    two_line_elements = []

    total_satellites = number_of_orbits * number_of_satellites_per_plane

    minimum_elevation_angle = 10

    for orbit in range(0, number_of_orbits):
        # Orbit-dependent
        raan_degree = (
            raan_offset_degree + orbit * orbit_spreading_degree / number_of_orbits
        )
        orbit_wise_shift = 0
        if phasing_factor is not None:
            # Classical Walker Delta phasing.  The odd-plane and polar
            # tailoring below are legacy heuristics and must not override it.
            orbit_wise_shift = 360.0 * phasing_factor * orbit / total_satellites
        elif orbit % 2 == 1:
            if phase_difference:
                orbit_wise_shift = orbit_spreading_degree / (
                    number_of_satellites_per_plane * 2.0
                )

        # For each satellite in the orbit
        for n_sat in range(0, number_of_satellites_per_plane):
            if (
                phasing_factor is None
                and inclination_degree > 80
                and inclination_degree < 100
                and (
                    number_of_satellites_per_plane > 1.3 * number_of_orbits
                    and number_of_satellites_per_plane < 2.2 * number_of_orbits
                )
            ):  # For polar orbits

                mean_motion_rad_per_second = (
                    mean_motion_revolution_per_day * 2 * math.pi / 86400
                )
                # WGS72 constants, the gravity model given to sgp4init below
                semi_major_axis = (
                    MU_KM3_S2 * (1 / mean_motion_rad_per_second) ** 2
                ) ** (1 / 3)
                altitude = (
                    semi_major_axis - RE_KM
                )  # We need the altitude to obtain half cone angle

                orbit_wise_shift = 180.0 / number_of_satellites_per_plane
                mean_anomaly_degree = n_sat * 360.0 / number_of_satellites_per_plane

                if orbit % 2 == 0:
                    mean_anomaly_degree += orbit_wise_shift

                mean_anomaly_degree %= 360.0

                half_cone_angle = math.degrees(
                    math.acos(
                        RE_KM
                        / (RE_KM + altitude)
                        * math.cos(math.radians(minimum_elevation_angle))
                    )
                )

                delta = (180.0 - (number_of_orbits - 1) * half_cone_angle) / (
                    number_of_orbits + 1
                )
                phi = half_cone_angle + delta

                raan_degree = raan_offset_degree + orbit * phi

            else:  # For non-polar orbits
                mean_anomaly_degree = (
                    argument_of_latitude_offset_degree
                    + orbit_wise_shift
                    + n_sat * 360 / number_of_satellites_per_plane
                )

            # sgp4's TLE exporter requires all angles in [0, 360).  With many
            # planes and a Walker phasing factor the accumulated phase easily
            # exceeds one revolution.
            raan_degree %= 360.0
            mean_anomaly_degree %= 360.0

            # Use SGP-4 to generate TLE
            sat_sgp4 = Satrec()

            # Based on: https://pypi.org/project/sgp4/
            sat_sgp4.sgp4init(
                WGS72,  # Gravity model [1]
                "i",  # Operating mode (a = old AFPSC mode, i = improved mode)
                satellite_counter + 1,  # satnum:  satellite number
                (jd + fr)
                - 2433281.5,  # epoch:   days since 1949 December 31 00:00 UT [2]
                0.0,  # bstar:   drag coefficient (kg/m2er)
                0.0,  # ndot:    ballistic coefficient (revs/day)
                0.0,  # nndot:   second derivative of mean motion (revs/day^3)
                eccentricity,  # ecco:    eccentricity
                math.radians(
                    argument_of_perigee_degree
                ),  # argpo:   argument or perigee (radians)
                math.radians(inclination_degree),  # inclo:    inclination(radians)
                math.radians(mean_anomaly_degree),  # mo:       mean anomaly (radians)
                mean_motion_revolution_per_day
                * 60
                / 13750.9870831397,  # no_kazai: mean motion (radians/minute) [3]
                math.radians(raan_degree),  # nodeo:    right ascension of
                #           ascending node (radians)
            )
            sat_sgp4.revnum = 0

            # Side notes:
            # [1] WGS72 is also used in the NS-3 model
            # [2] Due to a bug in sgp4init, the TLE below irrespective of the value here gives zeros.
            # [3] Conversion factor from:
            #     https://www.translatorscafe.com/unit-converter/en-US/ (continue on next line)
            #     velocity-angular/1-9/radian/second-revolution/day/
            #

            # Export TLE from the SGP-4 object
            line1, line2 = export_tle(sat_sgp4)

            # Line 1 has some problems: there are unknown characters entered for the international
            # designator, and the Julian date is not respected
            # As such, we set our own bogus international designator 00000ABC
            # and write the epoch ourselves (YYDDD.DDDDDDDD, e.g. 00001.00000000 for 1 January 2000)
            # Format: https://www.celestrak.com/columns/v04n03/#FAQ04
            tle_line1 = line1[:7] + f"U 00000ABC {epoch_field} " + line1[33:]
            tle_line1 = tle_line1[:68] + str(
                calculate_tle_line_checksum(tle_line1[:68])
            )
            tle_line2 = line2

            # Check that the checksum is correct
            if len(tle_line1) != 69 or calculate_tle_line_checksum(
                tle_line1[:68]
            ) != int(tle_line1[68]):
                raise ValueError("TLE line 1 checksum failed")
            if len(tle_line2) != 69 or calculate_tle_line_checksum(
                tle_line2[:68]
            ) != int(tle_line2[68]):
                raise ValueError("TLE line 2 checksum failed")

            two_line_element_set = TwoLineElement(
                satellite_name=f"{constellation_name} {satellite_counter}",
                line1=tle_line1,
                line2=tle_line2,
            )
            two_line_elements.append(two_line_element_set)

            # One more satellite there
            satellite_counter += 1

    return two_line_elements
