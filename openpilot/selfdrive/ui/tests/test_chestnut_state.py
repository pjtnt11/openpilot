from types import SimpleNamespace

import pytest

from openpilot.selfdrive.ui.ui_state import ChestnutState, UIState


class FakeSubMaster(dict):
  alive = {"managerState": True, "modelV2": True}
  valid = {"managerState": True}
  recv_frame = {"modelV2": 2}


def make_ui_state():
  sm = FakeSubMaster(
    deviceState=SimpleNamespace(chestnutPresent=True),
    managerState=SimpleNamespace(chestnutPowerOffAcknowledged=True),
    modelV2=SimpleNamespace(big=True),
  )
  # Bypass the singleton and initialize only the inputs to this state machine.
  ui = object.__new__(UIState)
  ui.sm = sm
  ui.started = False
  ui._started_frame = 1
  ui.chestnut_present = True
  ui.chestnut_compiled = True
  ui.chestnut_alert = False
  ui.chestnut_loading = False
  ui.chestnut_active = True
  ui.chestnut_state = ChestnutState.ACTIVE
  return ui


@pytest.mark.parametrize("acknowledged,alive,valid,expected", [
  (True, True, True, ChestnutState.POWERED_OFF),
  (False, True, True, ChestnutState.READY),
  (True, False, True, ChestnutState.READY),
  (True, True, False, ChestnutState.READY),
])
def test_chestnut_offroad_power_acknowledgement(acknowledged, alive, valid, expected):
  ui = make_ui_state()
  ui.sm["managerState"].chestnutPowerOffAcknowledged = acknowledged
  ui.sm.alive = {"managerState": alive}
  ui.sm.valid = {"managerState": valid}
  ui._update_chestnut_state()
  assert ui.chestnut_state == expected


@pytest.mark.parametrize("alert,detected,compiled,expected", [
  (True, True, True, ChestnutState.FAILED),
  (False, False, True, ChestnutState.DISCONNECTED),
  (False, True, False, ChestnutState.UNCOMPILED),
])
def test_chestnut_offroad_acknowledgement_does_not_mask_other_states(alert, detected, compiled, expected):
  ui = make_ui_state()
  ui.chestnut_alert = alert
  ui.sm["deviceState"].chestnutPresent = detected
  ui.chestnut_compiled = compiled
  ui._update_chestnut_state()
  assert ui.chestnut_state == expected


def test_chestnut_onroad_ignores_offroad_acknowledgement():
  ui = make_ui_state()
  ui._update_chestnut_state()
  assert ui.chestnut_state == ChestnutState.POWERED_OFF
  ui.started = True
  ui._update_chestnut_state()
  assert ui.chestnut_state == ChestnutState.ACTIVE
