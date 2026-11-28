from pathlib import Path
from contextlib import nullcontext
import tempfile
import sys
import unittest
from unittest.mock import Mock, patch

from handheld.screen_guardian_service import Supervisor, alive, identity, stop_process
from handheld import screen_guardian_service as service
from handheld import screen_guardian_client as client


class GuardianServiceTests(unittest.TestCase):
    def process(self, root, pid, script, start="100"):
        process = root / "proc" / str(pid)
        process.mkdir(parents=True, exist_ok=True)
        (process / "cmdline").write_bytes(b"python3\0" + str(script).encode() + b"\0")
        (process / "status").write_text("Uid:\t0\t0\t0\t0\n")
        fields = ["S"] + ["0"] * 18 + [start]
        (process / "stat").write_text(str(pid) + " (python3) " + " ".join(fields))

    def test_orphan_guardian_is_adopted_without_spawning_contenders(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            state = root / "state"
            state.mkdir()
            script = root / "app/screen_guardian.py"
            self.process(root, 42, script)
            (state / "guardian.pid").write_text("42")
            spawn = Mock(side_effect=AssertionError("Must adopt the existing guardian"))
            supervisor = Supervisor(state, root / "app", procroot=root / "proc", spawn=spawn)
            self.assertEqual(supervisor.step(), "adopted")
            for _ in range(10): self.assertEqual(supervisor.step(), "monitoring")
            spawn.assert_not_called()
            self.assertTrue((state / "guardian.identity.json").exists())

    def test_reused_pid_is_never_signalled(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            script = root / "app/screen_guardian.py"
            self.process(root, 42, script)
            saved = identity(42, script, root / "proc")
            self.process(root, 42, script, start="200")
            self.assertFalse(alive(saved, root / "proc"))
            kill = Mock()
            self.assertTrue(stop_process(saved, procroot=root / "proc", kill=kill))
            kill.assert_not_called()

    def wait_for_service(self, ready_at):
        clock = [0.0]
        requests = []
        def request(action, **kwargs):
            self.assertEqual(action, 'status')
            self.assertGreater(kwargs['timeout'], 0)
            self.assertLessEqual(kwargs['timeout'], 12-clock[0]+.001)
            requests.append(clock[0])
            if clock[0] < ready_at: raise OSError('Startup protection is not ready')
            return {'blank': True, 'protection_error': None}
        with patch.object(service, 'service_lock', return_value=nullcontext()), \
             patch.object(service, 'supervisor_record', return_value={'pid':42}), \
             patch.object(service.time, 'monotonic', side_effect=lambda: clock[0]), \
             patch.object(service.time, 'sleep', side_effect=lambda dt: clock.__setitem__(0,clock[0]+dt)), \
             patch.object(client, 'request', side_effect=request), \
             patch.dict(sys.modules, {'screen_guardian_client': client}):
            service.start()
        return clock[0], requests

    def test_start_waits_for_bounded_boot_recovery_not_only_process_presence(self):
        elapsed, requests = self.wait_for_service(9)
        self.assertGreaterEqual(elapsed,9)
        self.assertLess(elapsed,12)
        self.assertGreater(len(requests),1)

    def test_start_times_out_without_any_power_or_activity_request(self):
        with self.assertRaisesRegex(RuntimeError,'did not become ready'):
            self.wait_for_service(float('inf'))


if __name__ == "__main__": unittest.main()
