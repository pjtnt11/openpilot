import numpy as np
import pytest

from opendbc.car.interfaces import ACCEL_MAX, ACCEL_MIN
from opendbc.car.toyota.interface import CarInterface
from opendbc.car.toyota.values import CAR
from openpilot.common.constants import CV
from openpilot.selfdrive.controls.lib.longitudinal_mpc_lib.long_mpc import T_IDXS, LongitudinalPlanSource
from openpilot.selfdrive.controls.lib.longitudinal_planner import LongitudinalPlanner, get_max_accel, get_cruise_accel
from openpilot.selfdrive.controls.tests.test_lead_departure import PlannerMessages


@pytest.fixture
def cp():
  return CarInterface.get_non_essential_params(CAR.TOYOTA_COROLLA_TSS2)


def settled_cruise(cp, speed, cruise, angle=0., e2e=False, allow_throttle=True):
  accel = 0.
  for _ in range(200):
    accel = get_cruise_accel(e2e, cruise, speed, accel, angle, cp, .05, -.3, allow_throttle)
  return accel


@pytest.mark.parametrize('speed_mph', [0., 5., 15., 20.])
def test_full_low_speed_acceleration_available(cp, speed_mph):
  speed = speed_mph * CV.MPH_TO_MS
  assert get_max_accel(speed) == ACCEL_MAX
  assert settled_cruise(cp, speed, 85. / 3.6) == ACCEL_MAX


@pytest.mark.parametrize('speed_mph,requested_accel', [(7.2, 1.652), (14.9, 1.760), (20.1, 1.613), (24.9, 1.329), (34.2, 1.039)])
def test_recorded_departure_requests_fit_below_ceiling(cp, speed_mph, requested_accel):
  speed = speed_mph * CV.MPH_TO_MS
  assert settled_cruise(cp, speed, 85. / 3.6) >= requested_accel


def test_high_speed_uses_upstream_cruise_curve(cp):
  for speed in np.linspace(35. * CV.MPH_TO_MS, 40., 50):
    upstream = np.interp(speed, [0., 10., 25., 40.], [1.6, 1.2, .8, .6])
    assert get_max_accel(speed) == pytest.approx(upstream)
    assert settled_cruise(cp, speed, speed + 5.) == pytest.approx(upstream)


def test_transition_is_continuous():
  speeds = np.linspace(19. * CV.MPH_TO_MS, 36. * CV.MPH_TO_MS, 1000)
  caps = np.array([get_max_accel(v) for v in speeds])
  assert np.all(np.diff(caps) <= 0.)
  assert np.max(np.abs(np.diff(caps))) < .002
  for boundary in [20., 35.]:
    v = boundary * CV.MPH_TO_MS
    assert get_max_accel(v - 1e-6) == pytest.approx(get_max_accel(v + 1e-6), abs=1e-6)


@pytest.mark.parametrize('speed_mph', [0., 5., 15., 20., 30., 55.])
def test_upstream_set_speed_approach_is_preserved(cp, speed_mph):
  speed = speed_mph * CV.MPH_TO_MS
  assert settled_cruise(cp, speed, speed) == 0.
  assert settled_cruise(cp, speed, speed - 1.) == -1.
  assert settled_cruise(cp, speed, speed + .5) == .5


def test_normal_cruise_cornering_still_reduces_acceleration(cp):
  speed = 20. * CV.MPH_TO_MS
  ceilings = [settled_cruise(cp, speed, speed + 5., angle) for angle in [0., 15., 30., 45., 60.]]
  assert all(a > b for a, b in zip(ceilings, ceilings[1:], strict=False))
  assert ceilings[-1] == 0.
  assert settled_cruise(cp, speed, speed + 5., -30.) == ceilings[2]


@pytest.mark.parametrize('speed_mph', [15., 35., 55.])
def test_experimental_mode_keeps_upstream_acceleration_freedom(cp, speed_mph):
  speed = speed_mph * CV.MPH_TO_MS
  assert settled_cruise(cp, speed, speed + 5., angle=90., e2e=True, allow_throttle=False) == ACCEL_MAX


@pytest.mark.parametrize('condition', ['accelerate', 'brake', 'experimental', 'throttle_restricted', 'near_set_speed'])
def test_planner_output_preserves_other_constraints(cp, monkeypatch, condition):
  speed = 15. * CV.MPH_TO_MS
  requested_accel = -.8 if condition == 'brake' else 1.8
  planner = LongitudinalPlanner(cp, init_v=speed)
  sm = PlannerMessages()
  sm['carState'].vEgo = speed
  sm['carState'].standstill = False
  sm['carControl'].orientationNED = [0., 0., 0.]
  sm['controlsState'].longControlState = 'pid'
  sm['selfdriveState'].experimentalMode = condition == 'experimental'
  sm['modelV2'].action.desiredAcceleration = .4
  sm['modelV2'].action.shouldStop = condition == 'experimental'
  sm['modelV2'].meta.disengagePredictions.gasPressProbs = [0. if condition == 'throttle_restricted' else 1.] * 6
  if condition == 'near_set_speed':
    sm['carState'].vCruise = (speed + 1.) * 3.6

  def planned_acceleration(*args, **kwargs):
    planner.mpc.v_solution = speed + requested_accel * T_IDXS
    planner.mpc.a_solution[:] = requested_accel
    planner.mpc.j_solution[:] = 0.
    planner.mpc.source = LongitudinalPlanSource.lead0

  monkeypatch.setattr(planner.mpc, 'update', planned_acceleration)
  for _ in range(200):
    planner.update(sm)

  expected = {'accelerate': 1.8, 'brake': -.8, 'experimental': .4, 'throttle_restricted': -.3, 'near_set_speed': 1.}[condition]
  assert planner.output_a_target == pytest.approx(expected, abs=1e-5)
  assert ACCEL_MIN <= planner.output_a_target <= ACCEL_MAX
  assert planner.output_should_stop == (condition == 'experimental')
