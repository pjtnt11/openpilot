import numpy as np
import pytest

from opendbc.car.interfaces import ACCEL_MAX
from openpilot.common.constants import CV
from openpilot.selfdrive.controls.lib.longitudinal_planner import (
  A_CRUISE_MIN, J_CRUISE_BP, J_CRUISE_VALS, get_cruise_accel,
)


def settled_cruise(speed, cruise):
  accel = 0.
  for _ in range(400):
    accel = get_cruise_accel(cruise, speed, accel, accel, .05)
  return accel


@pytest.mark.parametrize('speed_mph', [0., 5., 15., 20.])
def test_nightly_cruise_retains_low_speed_headroom(speed_mph):
  speed = speed_mph * CV.MPH_TO_MS
  assert settled_cruise(speed, speed + 8.) == pytest.approx(ACCEL_MAX)


@pytest.mark.parametrize('speed_mph,requested_accel', [(7.2, 1.652), (14.9, 1.760), (20.1, 1.613), (24.9, 1.329), (34.2, 1.039)])
def test_recorded_departure_requests_fit_below_cruise_ceiling(speed_mph, requested_accel):
  speed = speed_mph * CV.MPH_TO_MS
  assert settled_cruise(speed, 85. / 3.6) >= requested_accel


@pytest.mark.parametrize('speed_mph', [0., 5., 15., 20., 30., 55.])
def test_nightly_cruise_keeps_jerk_and_set_speed_limits(speed_mph):
  speed = speed_mph * CV.MPH_TO_MS
  dt = .05
  assert get_cruise_accel(speed + 8., speed, 0., 0., dt) <= np.interp(speed, J_CRUISE_BP, J_CRUISE_VALS) * dt
  assert settled_cruise(speed, speed) == 0.
  assert settled_cruise(speed, speed - 1.) == pytest.approx(A_CRUISE_MIN)
  assert settled_cruise(speed, speed + .5) == pytest.approx(.5)
