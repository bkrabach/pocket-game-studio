import unittest
from unittest.mock import patch

from handheld.screen_protection import DisplayProtection


class Hardware:
    def __init__(self):
        self.lid = self.dark = False
        self.calls = []

    def lid_closed(self):
        return self.lid

    def is_blank(self):
        return self.dark

    def blank(self):
        self.calls.append("blank")
        self.dark = True

    def wake_owned_blank(self):
        self.calls.append("wake")
        self.dark = False


class ScreenProtectionTests(unittest.TestCase):
    def test_offscreen_rendering_never_grants_visibility_or_a_wake(self):
        hardware = Hardware()
        hardware.dark = True
        lease = {"id":"a"*32,"pid":123,"birth":"456","expires_at":120.0}
        state = {"blank": True,"owned":True, "dpms": ["Off", "Off"], "brightness": ["0", "0"], "lid_closed": False,"render_lease":lease}
        hardware.status = lambda: dict(state)
        env = dict(POCKET_RENDER_LEASE_ID=lease["id"],POCKET_RENDER_LEASE_PID="123",
                   POCKET_RENDER_LEASE_BIRTH="456",POCKET_RENDER_LEASE_EXPIRES="120.0")
        with patch.dict("os.environ",env):
            guard = DisplayProtection(hardware, offscreen_seconds=999, clock=lambda: 0)
        self.assertFalse(guard.tick(1))
        self.assertTrue(guard.render_allowed(1))
        self.assertFalse(guard.visible)
        self.assertEqual(hardware.calls, [])
        for key, value in [("dpms", ["Off", "On"]), ("brightness", ["0", "1"]),
                           ("lid_closed", True), ("unavailable", True), ("protection_error", "failed")]:
            previous = state.get(key)
            state[key] = value
            self.assertFalse(guard.render_allowed(2), key)
            state[key] = previous
        for key,value in (("id","b"*32),("pid",124),("birth","reused"),("expires_at",121)):
            state["render_lease"] = {**lease,key:value}
            self.assertFalse(guard.render_allowed(2),key)
        state["render_lease"] = lease
        self.assertFalse(guard.render_allowed(120))
        guard.close()
        self.assertFalse(guard.render_allowed(1))

    def test_offscreen_duration_or_environment_without_current_grant_never_authorizes_draw(self):
        hardware = Hardware()
        hardware.dark = True
        state = {"blank":True,"owned":True,"dpms":["Off","Off"],"brightness":["0","0"],"lid_closed":False}
        hardware.status = lambda:dict(state)
        with patch.dict("os.environ",{},clear=True):
            guard = DisplayProtection(hardware,offscreen_seconds=180,clock=lambda:0)
        self.assertFalse(guard.render_allowed(1))
        with patch.dict("os.environ",dict(POCKET_RENDER_LEASE_ID="a"*32,POCKET_RENDER_LEASE_PID="123",
                                        POCKET_RENDER_LEASE_BIRTH="456",POCKET_RENDER_LEASE_EXPIRES="120")):
            guard = DisplayProtection(hardware,clock=lambda:0)
        self.assertFalse(guard.render_allowed(1))
        self.assertEqual(hardware.calls,[])

    def test_nonfinite_qa_deadlines_cannot_disable_the_lease(self):
        for value in (float("nan"), float("inf")):
            with self.assertRaises(ValueError): DisplayProtection(Hardware(), qa_seconds=value)

    def test_idle_blanks_both_panels_automation_never_renews_and_user_wakes(self):
        hardware = Hardware()
        guard = DisplayProtection(hardware, idle_seconds=60, user_launch=True, clock=lambda: 0)
        self.assertTrue(guard.tick(1))
        self.assertFalse(guard.tick(61, automated_activity=True))
        self.assertFalse(guard.tick(3600, automated_activity=True))
        self.assertNotIn("wake", hardware.calls)
        self.assertTrue(guard.tick(3601, user_activity=True))
        self.assertEqual(hardware.calls[-1], "wake")

    def test_closed_lid_never_wakes_even_with_input_and_qa_lease(self):
        hardware = Hardware()
        guard = DisplayProtection(hardware, user_launch=True, qa_seconds=99999, clock=lambda: 0)
        hardware.lid = True
        self.assertFalse(guard.tick(1, user_activity=True, automated_activity=True))
        self.assertFalse(guard.tick(2, user_activity=True))
        hardware.lid = False
        self.assertFalse(guard.tick(3, automated_activity=True))
        self.assertNotIn("wake", hardware.calls)
        self.assertTrue(guard.tick(4, user_activity=True))

    def test_qa_deadline_cannot_be_extended_by_synthetic_input(self):
        hardware = Hardware()
        guard = DisplayProtection(hardware, qa_seconds=9999, clock=lambda: 0)
        self.assertTrue(guard.tick(179, automated_activity=True))
        self.assertFalse(guard.tick(181, automated_activity=True))
        self.assertFalse(guard.tick(86400, automated_activity=True))
        self.assertLessEqual(guard.qa_deadline, 180)

    def test_editor_handoff_does_not_blank_active_editor_or_force_restore(self):
        hardware = Hardware()
        guard = DisplayProtection(hardware, user_launch=True, idle_seconds=60, clock=lambda: 0)
        guard.suspend()
        self.assertTrue(guard.tick(400))
        self.assertTrue(guard.resume(401, activity_at=400))
        self.assertFalse(guard.tick(461))
        guard.close()
        self.assertNotIn("wake", hardware.calls)

    def test_successor_editor_can_wake_without_wrapper_reblanking_or_double_wake(self):
        hardware = Hardware()
        guard = DisplayProtection(hardware, user_launch=True, idle_seconds=60, clock=lambda: 0)
        self.assertFalse(guard.tick(61))
        guard.suspend()
        hardware.dark = False  # The editor restored the shared owned blank.
        self.assertTrue(guard.resume(100, activity_at=99))
        self.assertNotIn("wake", hardware.calls)

    def test_external_blank_is_never_mistaken_for_owned_blank(self):
        hardware = Hardware()
        hardware.dark = True
        guard = DisplayProtection(hardware, clock=lambda: 0)
        self.assertFalse(guard.tick(50))
        self.assertFalse(guard.tick(51, user_activity=True))
        self.assertNotIn("wake", hardware.calls)

    def test_handoffs_preserve_exact_event_and_cannot_extend_screen_lease(self):
        hardware = Hardware()
        guard = DisplayProtection(hardware, idle_seconds=60, clock=lambda: 0)
        self.assertTrue(guard.resume(40, activity_at=10))
        self.assertTrue(guard.resume(69, activity_at=10))
        self.assertEqual(guard.last_user_activity, 10)
        self.assertFalse(guard.resume(71, activity_at=10))
        self.assertFalse(guard.resume(72, activity_at=float("nan")))
        self.assertFalse(guard.resume(73, activity_at=999999))

    def test_successor_can_restore_shared_owned_blank_on_real_input(self):
        hardware = Hardware()
        hardware.dark = True
        hardware.owns_blank = lambda: True
        guard = DisplayProtection(hardware, clock=lambda: 0)
        self.assertTrue(guard.tick(1, user_activity=True))
        self.assertEqual(hardware.calls, ["wake"])


if __name__ == "__main__":
    unittest.main()
