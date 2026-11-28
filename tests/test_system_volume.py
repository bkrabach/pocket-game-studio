import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "studio/handheld"))
from system_volume import SystemVolume
from stock_volume import StockVolumeState, PULSE_LEVELS
from controls import GameInputs, INPUT_EVENT


class Mixer:
    def __init__(self, percent=100, mute=False):
        self.sink = "speakers"
        self.outputs = {"speakers": [percent, mute], "headphones": [100, True]}
        self.calls = []
        self.on_write = None
        self.ignore_write = False

    def __call__(self, args, **kwargs):
        self.calls.append(args)
        text = ""
        if args[1] == "get-default-sink":
            text = self.sink
        elif args[1:4] == ["--format=json", "list", "sinks"]:
            text = json.dumps([{"name": name, "mute": values[1],
                                "volume": {"left": {"value": round(values[0]*65536/100)}}}
                               for name, values in self.outputs.items()])
        elif args[1] == "set-sink-volume":
            if not self.ignore_write: self.outputs[args[2]][0] = int(args[3].rstrip("%"))
            if self.on_write: self.on_write()
        elif args[1] == "set-sink-mute":
            self.outputs[args[2]][1] = bool(int(args[3]))
        return subprocess.CompletedProcess(args, 0, text, "")


class Stock:
    def __init__(self, level=1):
        self.level, self.calls, self.before_commit, self.fail_commit = level, [], None, False

    def __call__(self, action, **args):
        self.calls.append((action, args))
        if action == "volume/get": return {"level": self.level}
        if action == "volume/commit":
            if self.before_commit: self.before_commit()
            if self.fail_commit: raise OSError("Broker disconnected")
            if args["expected_level"] != self.level:
                return {"committed": False, "level": self.level}
            self.level = args["level"]
            return {"committed": True, "level": self.level}
        raise AssertionError(action)


class VolumeTests(unittest.TestCase):
    def volume(self, level=1, percent=100, mute=False, **options):
        mixer, stock = Mixer(percent, mute), Stock(level)
        volume = SystemVolume(mixer, stock, autostart=False, lock_path=options.pop("lock_path", None), **options)
        self.addCleanup(volume.close)
        return volume, mixer, stock

    def test_launch_uses_stock_level_one_not_pulse_maximum_and_preserves_mute(self):
        volume, mixer, stock = self.volume(mute=True)
        result = volume.synchronize()
        self.assertEqual((result["level"], result["percent"]), (1, 22))
        self.assertEqual(mixer.outputs["speakers"], [22, True])
        self.assertTrue(volume.ready)
        self.assertFalse(any(action == "volume/commit" for action, _ in stock.calls))
        self.assertFalse(any(command[1] == "set-sink-mute" for command in mixer.calls))
        self.assertEqual(volume.changed_at, 0)

    def test_all_stock_levels_and_physical_steps_match_vendor_mapping(self):
        self.assertEqual(PULSE_LEVELS, (0,22,36,44,50,56,62,70,80,90,100))
        volume, mixer, stock = self.volume(level=0)
        volume.synchronize()
        self.assertEqual(volume.change(-1), 0)
        for level in range(1, 11):
            self.assertEqual(volume.change(1), PULSE_LEVELS[level])
            self.assertEqual(stock.level, level)
            self.assertEqual(volume.level, level)
        self.assertEqual(volume.change(1), 100)
        self.assertEqual(stock.level, 10)

    def test_route_change_during_write_is_confirmed_before_commit(self):
        volume, mixer, stock = self.volume()
        def route():
            mixer.sink = "headphones"
            mixer.on_write = None
        mixer.on_write = route
        self.assertEqual(volume.change(1), 36)
        self.assertEqual((volume.sink, stock.level), ("headphones", 2))
        self.assertEqual(mixer.outputs["headphones"], [36, False])
        self.assertEqual(sum(action == "volume/commit" for action, _ in stock.calls), 1)

    def test_down_does_not_unmute_and_up_intentionally_does(self):
        volume, mixer, stock = self.volume(level=2, mute=True)
        volume.change(-1)
        self.assertTrue(mixer.outputs["speakers"][1])
        volume.change(1)
        self.assertFalse(mixer.outputs["speakers"][1])

    def test_invalid_shared_state_never_defaults_to_maximum_or_writes_pulse(self):
        volume, mixer, stock = self.volume()
        for value in (None, True, "1", -1, 11):
            stock.level = value
            with self.assertRaises(ValueError): volume.synchronize()
        self.assertFalse(volume.ready)
        self.assertEqual(mixer.calls, [])

    def test_failed_pulse_readback_never_commits_stock_state(self):
        volume, mixer, stock = self.volume()
        mixer.ignore_write = True
        with self.assertRaisesRegex(RuntimeError, "confirm"):
            volume.change(1)
        self.assertEqual(stock.level, 1)
        self.assertFalse(any(action == "volume/commit" for action, _ in stock.calls))

    def test_competing_owner_wins_without_replaying_key_or_restoring_stale_value(self):
        volume, mixer, stock = self.volume()
        stock.before_commit = lambda: setattr(stock, "level", 5)
        self.assertEqual(volume.change(1), 56)
        self.assertEqual((stock.level, volume.level, mixer.outputs["speakers"][0]), (5,5,56))
        self.assertFalse(volume.last_receipt["committed"])

    def test_commit_connection_failure_reconciles_only_from_fresh_owner_state(self):
        volume, mixer, stock = self.volume()
        stock.before_commit = lambda: setattr(stock, "level", 4)
        stock.fail_commit = True
        with self.assertRaises(OSError): volume.change(1)
        self.assertEqual(mixer.outputs["speakers"][0], 50)
        self.assertEqual(stock.level, 4)

    def test_slow_cold_read_shares_one_confirmation_across_wait_windows(self):
        volume, mixer, stock = self.volume()
        entered = threading.Event()
        release = threading.Event()
        original = volume.runner
        def slow(*args, **kwargs):
            if not entered.is_set():
                entered.set()
                release.wait(1)
            return original(*args, **kwargs)
        volume.runner = slow
        timer = threading.Timer(.12, release.set)
        timer.start()
        try:
            self.assertTrue(volume.wait_ready(.08))
            self.assertTrue(entered.is_set())
            self.assertEqual(stock.level, 1)
            self.assertEqual(sum(action == "volume/get" for action, _ in stock.calls), 2)
        finally:
            release.set()
            timer.join()

    def test_startup_retries_a_timed_out_read_without_replaying_button_presses(self):
        volume, mixer, stock = self.volume()
        attempts = []
        def transient(args, **kwargs):
            attempts.append(args)
            if len(attempts) == 1:
                raise subprocess.TimeoutExpired(args, 1.5)
            return mixer(args, **kwargs)
        volume.runner = transient
        self.assertTrue(volume.wait_ready(.5))
        self.assertEqual(stock.level, 1)
        self.assertFalse(any(action == "volume/commit" for action, _ in stock.calls))

    def test_missing_broker_blocks_ready_and_retry_uses_same_original_level(self):
        volume, mixer, stock = self.volume()
        def unavailable(*a, **k): raise OSError("Unavailable")
        volume.sender = unavailable
        self.assertFalse(volume.wait_ready(.5))
        self.assertEqual(mixer.calls, [])
        volume.sender = stock
        self.assertTrue(volume.wait_ready(.5))
        self.assertEqual(mixer.outputs["speakers"][0], 22)

    def test_initialization_is_async_and_close_does_not_raise_or_restore_volume(self):
        volume, mixer, stock = self.volume()
        entered, release = threading.Event(), threading.Event()
        def slow(action, **args):
            entered.set()
            release.wait(1)
            return stock(action, **args)
        volume.sender = slow
        volume.initialize()
        self.assertTrue(entered.wait(.5))
        volume.close()
        release.set()
        volume.thread.join(1)
        self.assertEqual(mixer.calls, [])
        self.assertFalse(volume.ready)
        self.assertEqual(stock.level, 1)

    def test_successor_cannot_confirm_audio_until_old_pending_write_retires(self):
        with tempfile.TemporaryDirectory() as directory:
            lock = Path(directory) / "volume.lock"
            lock.touch()
            mixer, stock = Mixer(), Stock(1)
            entered, release = threading.Event(), threading.Event()
            def delayed(args, **kwargs):
                if args[1:4] == ["set-sink-volume", "speakers", "36%"]:
                    entered.set()
                    release.wait(1.5)
                return mixer(args, **kwargs)
            old = SystemVolume(delayed, stock, autostart=False, lock_path=lock, poll_seconds=10)
            new = SystemVolume(mixer, stock, autostart=False, lock_path=lock, poll_seconds=10)
            self.addCleanup(old.close); self.addCleanup(new.close)
            old.synchronize()
            old.adjust(1)
            self.assertTrue(entered.wait(.5))
            closing = threading.Thread(target=old.close)
            closing.start()
            new.initialize()
            self.assertFalse(new.attempt_done.wait(.1))
            self.assertTrue(closing.is_alive())
            release.set()
            closing.join(1)
            self.assertFalse(closing.is_alive())
            self.assertTrue(new.attempt_done.wait(1))
            self.assertTrue(new.ready)
            self.assertEqual((stock.level, mixer.outputs["speakers"][0]), (1,22))

    def test_default_route_change_syncs_during_playback_without_another_key(self):
        volume, mixer, stock = self.volume(poll_seconds=.02)
        self.assertTrue(volume.wait_ready(.5))
        mixer.sink = "headphones"
        deadline = threading.Event()
        for _ in range(40):
            if volume.sink == "headphones": break
            deadline.wait(.01)
        self.assertEqual(volume.sink, "headphones")
        self.assertEqual(mixer.outputs["headphones"], [22,True])
        self.assertFalse(any(action == "volume/commit" for action, _ in stock.calls))

    def test_each_new_audio_launch_refreshes_even_cached_readiness(self):
        volume, mixer, stock = self.volume(poll_seconds=10)
        self.assertTrue(volume.wait_ready(.5))
        stock.level = 2
        mixer.outputs["speakers"][0] = 100
        self.assertTrue(volume.wait_ready(.5))
        self.assertEqual(mixer.outputs["speakers"][0], 36)

    def test_root_broker_only_gets_or_commits_exact_shared_node(self):
        with tempfile.TemporaryDirectory() as directory:
            node = Path(directory) / "level"
            node.write_text("1\n")
            state = StockVolumeState(node)
            self.assertEqual(state.dispatch({"action":"volume/get"})["level"], 1)
            result = state.dispatch({"action":"volume/commit", "expected_level":1, "level":2})
            self.assertTrue(result["committed"])
            self.assertEqual(node.read_text(), "2\n")
            stale = state.dispatch({"action":"volume/commit", "expected_level":1, "level":3})
            self.assertFalse(stale["committed"])
            for message in ({"action":"volume/get", "path":"/anything"},
                            {"action":"volume/commit", "expected_level":2, "level":True},
                            {"action":"volume/commit", "expected_level":2, "level":11}):
                with self.assertRaises(ValueError): state.dispatch(message)
            self.assertEqual(node.read_text(), "2\n")

    def test_exclusive_input_path_consumes_volume_and_preserves_game_key(self):
        inputs = GameInputs.__new__(GameInputs)
        inputs.devices, inputs.values, inputs.held, inputs.stick = {42: "ANBERNIC-rk3568-keys"}, {}, set(), {}
        inputs.monotonic_devices, inputs.physical_activity_at = {42}, 0
        class Volume:
            values = []
            def adjust(self, direction): self.values.append(direction)
        inputs.volume = Volume()
        packet = b"".join(INPUT_EVENT.pack(1, i, 1, code, value) for i, (code,value) in enumerate(
            [(114,1),(114,2),(114,0),(115,1),(115,0),(304,1),(304,0)]))
        with patch("controls.os.read", side_effect=[packet, BlockingIOError()]):
            events = list(inputs.read())
        self.assertGreater(inputs.physical_activity_at, 0)
        self.assertEqual(inputs.volume.values, [-1,-1,1])
        self.assertEqual(events, [("A",True),("A",False)])
        self.assertEqual(inputs.held, set())

    def test_resting_stick_noise_does_not_renew_display_lease(self):
        inputs = GameInputs.__new__(GameInputs)
        inputs.devices, inputs.values, inputs.held, inputs.stick = {42: "ANBERNIC-rk3568-keys"}, {}, set(), {}
        inputs.monotonic_devices = {42}
        inputs.physical_activity_at = 17
        packet = b"".join(INPUT_EVENT.pack(1, i, 3, 2, value) for i, value in enumerate([4, -8, 19, 1, 400, 500]))
        with patch("controls.os.read", side_effect=[packet, BlockingIOError()]):
            list(inputs.read())
        self.assertEqual(inputs.physical_activity_at, 17)
        with patch("controls.os.read", side_effect=[INPUT_EVENT.pack(18, 0, 3, 2, 3000), BlockingIOError()]):
            list(inputs.read())
        self.assertEqual(inputs.physical_activity_at, 18)


if __name__ == "__main__": unittest.main()
