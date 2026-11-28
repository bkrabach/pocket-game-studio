from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from handheld.panel_touch import PanelTouch, WakeTouchGate


class PanelTouchProtectionTests(unittest.TestCase):
    def test_wake_gesture_and_hold_through_idle_never_click_through(self):
        panel = Mock(contact_serial=1)
        gate = WakeTouchGate()
        self.assertEqual(gate.filter(panel, [], was_visible=False), [])
        self.assertEqual(gate.filter(panel, [(1, (50, 90))], was_visible=True), [])
        panel.contact_serial = 2
        self.assertEqual(gate.filter(panel, [(2, (20, 30))], was_visible=True), [(20, 30)])
        panel.contact_serial = 3
        self.assertEqual(gate.filter(panel, [], was_visible=True), [])
        self.assertEqual(gate.filter(panel, [(3, (40, 40))], was_visible=False), [])
        self.assertEqual(gate.filter(panel, [(3, (40, 40))], was_visible=True), [])

    def test_actual_contact_reports_original_timestamp_and_preserves_tap(self):
        with patch.object(PanelTouch, "open"):
            panel = PanelTouch()
        publisher = Mock()
        panel.activity_publisher = publisher
        panel.fd = 500
        panel.clock_configured = True
        events = [(3, 0, 321), (3, 1, 654), (1, 330, 1), (0, 0, 0),
                  (1, 330, 0), (0, 0, 0)]
        packet = b"".join(panel.event.pack(100, 0, kind, code, value) for kind, code, value in events)
        with patch("handheld.panel_touch.os.read", side_effect=[packet, BlockingIOError]), \
                patch("handheld.panel_touch.time.monotonic", return_value=123.0):
            self.assertEqual(list(panel.taps()), [(321, 654)])
        self.assertEqual(publisher.publish.call_count, 2)
        publisher.publish.assert_called_with(100.0)
        self.assertEqual(panel.physical_activity_at, 100)
        self.assertEqual(panel.contact_serial, 1)
        self.assertEqual(panel.tap_serial, 1)
        self.assertEqual(panel.last_contact_at, 100)
        with patch("handheld.panel_touch.os.close"):
            panel.close()
        publisher.close.assert_called_once()
        self.assertIsNone(panel.activity_publisher)

    def test_virtual_digitizer_name_does_not_authorize_physical_activity(self):
        with tempfile.TemporaryDirectory() as directory:
            name = Path(directory) / "devices/virtual/input/input1/name"
            name.parent.mkdir(parents=True)
            name.write_text("gt9xx-0")
            with patch("handheld.panel_touch.Path.glob", return_value=[name]), \
                    patch("handheld.panel_touch.os.open") as opened, \
                    patch("handheld.panel_touch.ScreenActivityPublisher") as publisher:
                panel = PanelTouch()
            opened.assert_not_called()
            publisher.assert_not_called()
            self.assertIsNone(panel.fd)

    def test_reopening_digitizer_creates_a_fresh_publisher(self):
        with tempfile.TemporaryDirectory() as directory:
            name = Path(directory) / "devices/platform/event1/device/name"
            name.parent.mkdir(parents=True)
            name.write_text("gt9xx-0")
            with patch("handheld.panel_touch.Path.glob", return_value=[name]), \
                    patch("handheld.panel_touch.os.open", return_value=500), \
                    patch("handheld.panel_touch.os.close"), \
                    patch("handheld.panel_touch.fcntl.ioctl", return_value=bytes(24)), \
                    patch("handheld.panel_touch.ScreenActivityPublisher") as factory:
                first, second = Mock(), Mock()
                factory.side_effect = [first, second]
                panel = PanelTouch()
                panel.close()
                panel.open()
                self.assertIs(panel.activity_publisher, second)
                first.close.assert_called_once()
                panel.close()


if __name__ == "__main__":
    unittest.main()
