import pytest

from openpilot.cereal import log
from openpilot.common.parameterized import parameterized
from openpilot.common.test import OpenpilotTestCase
from openpilot.selfdrive.controls.lib.longitudinal_mpc_lib.long_mpc import LongitudinalMpc, get_T_FOLLOW, get_jerk_factor
from openpilot.selfdrive.test.longitudinal_maneuvers.maneuver import Maneuver


PERSONALITIES = [log.LongitudinalPersonality.relaxed, log.LongitudinalPersonality.standard, log.LongitudinalPersonality.aggressive]


def test_human_following_closes_gap_to_faster_lead():
  t_follow, jerk_factor = LongitudinalMpc.get_human_follow_values(
    v_ego=2., lead_distance=10., v_lead=4., personality=log.LongitudinalPersonality.standard,
  )
  assert t_follow == pytest.approx(1.15 / 4)
  assert jerk_factor == pytest.approx(0.5 / 4)


def test_human_following_adjusts_for_slower_lead():
  t_follow, jerk_factor = LongitudinalMpc.get_human_follow_values(
    v_ego=20., lead_distance=50., v_lead=15., personality=log.LongitudinalPersonality.standard,
  )
  assert t_follow == pytest.approx(1.15 / 2.5)
  assert jerk_factor == pytest.approx(0.5)


@pytest.mark.parametrize('personality', PERSONALITIES)
@pytest.mark.parametrize('speed', [0.1, 0.4, 2., 4.])
def test_low_speed_jerk_response_is_continuous_when_lead_starts_closing(personality, speed):
  opening = LongitudinalMpc.get_human_follow_values(speed, 12., speed + 1e-6, personality)
  matched = LongitudinalMpc.get_human_follow_values(speed, 12., speed, personality)
  closing = LongitudinalMpc.get_human_follow_values(speed, 12., speed - 1e-6, personality)

  # Headway returns to the personality setting, without simultaneously making
  # acceleration changes more expensive just as the planner needs to brake.
  assert opening[0] < get_T_FOLLOW(personality)
  assert matched[0] == closing[0] == get_T_FOLLOW(personality)
  assert opening[1] == matched[1] == closing[1] < get_jerk_factor(personality)


@pytest.mark.parametrize('personality', PERSONALITIES)
def test_departure_and_distant_closing_offsets_remain_active(personality):
  headway, jerk = LongitudinalMpc.get_human_follow_values(0., 12., 1., personality)
  assert headway == pytest.approx(get_T_FOLLOW(personality) / 4.)
  assert jerk == pytest.approx(get_jerk_factor(personality) / 6.)

  headway, jerk = LongitudinalMpc.get_human_follow_values(20., 120., 15., personality)
  assert 0. < headway < get_T_FOLLOW(personality)
  assert jerk == get_jerk_factor(personality)


@pytest.mark.parametrize('personality', PERSONALITIES)
@pytest.mark.parametrize('speed', [5., 15., 35.])
def test_jerk_adjustment_fades_out_at_normal_driving_speeds(personality, speed):
  for lead_speed in [speed - 1., speed, speed + 1.]:
    _, jerk = LongitudinalMpc.get_human_follow_values(speed, 120., lead_speed, personality)
    assert jerk == get_jerk_factor(personality)


@pytest.mark.parametrize('personality', PERSONALITIES)
def test_closing_headway_recovers_progressively_as_lead_brakes(personality):
  headways = [LongitudinalMpc.get_human_follow_values(20., 50., 15., personality, a_lead=a)[0]
              for a in [0., -.5, -1.5, -2.5, -3.5]]
  assert all(a < b for a, b in zip(headways[:3], headways[1:4], strict=True))
  assert headways[0] < headways[-1] == headways[-2] == get_T_FOLLOW(personality)


class TestDynamicFollowingBraking(OpenpilotTestCase):
  @parameterized.expand([(personality, decel) for personality in PERSONALITIES for decel in [3., 3.5]])
  def test_hard_braking_lead_in_each_personality(self, personality, decel):
    maneuver = Maneuver(
      'dynamic following with a hard-braking lead', duration=30.,
      initial_speed=20., initial_distance_lead=35., lead_relevancy=True,
      speed_lead_values=[20., 20., 0.], breakpoints=[0., 5., 5. + 20. / decel],
      e2e=True, personality=personality,
    )
    valid, output = maneuver.evaluate()
    assert valid
    assert output[-1, 3] < .05
