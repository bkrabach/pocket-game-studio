import tempfile
import unittest
from pathlib import Path
from handheld.visible_test import VisibleTest

class Hardware:
    def __init__(self): self.dark=True; self.closed=False; self.wakes=0
    def status(self): return dict(blank=self.dark,owned=self.dark,lid_closed=self.closed,dpms=['Off','Off'] if self.dark else ['On','On'],brightness=['0','0'] if self.dark else ['100','100'])
    def lid_closed(self): return self.closed
    def wake_owned_blank(self): self.dark=False; self.wakes+=1; return True
    def blank(self): self.dark=True

class VisibleTests(unittest.TestCase):
    def setUp(self):
        self.hw=Hardware(); self.now=0; self.birth='one'
        self.lease=VisibleTest(self.hw,clock=lambda:self.now,birth=lambda pid:self.birth)
    def begin(self): return self.lease.begin('a'*32,20,42,None)
    def test_fixed_deadline_and_retry(self):
        first=self.begin(); self.now=10
        self.assertEqual(self.begin(),first); self.assertEqual(self.hw.wakes,1)
        self.now=20; self.lease.tick(None)
        self.assertTrue(self.hw.dark); self.assertIsNone(self.lease.status())
        with self.assertRaises(ValueError): self.begin()
    def test_crash_and_lid_fail_dark(self):
        self.begin(); self.birth=None; self.lease.tick(None); self.assertTrue(self.hw.dark)
        self.setUp(); self.begin(); self.hw.closed=True; self.lease.tick(None); self.assertTrue(self.hw.dark)
    def test_physical_user_keeps_control(self):
        self.begin(); self.lease.tick(1); self.assertFalse(self.hw.dark); self.assertIsNone(self.lease.status())
    def test_refuses_unbounded_and_closed_lid(self):
        for seconds in (0,61,float('inf'),float('nan')):
            with self.assertRaises(ValueError): self.lease.begin('a'*32,seconds,42,None)
        self.hw.closed=True
        with self.assertRaises(ValueError): self.begin()
        self.assertEqual(self.hw.wakes,0)
    def test_other_process_cannot_end(self):
        self.begin()
        with self.assertRaises(ValueError): self.lease.end('a'*32,43)
        self.assertIsNotNone(self.lease.status())
    def test_restart_does_not_replay_consumed_owner(self):
        with tempfile.TemporaryDirectory() as d:
            path=Path(d)/'owners.json'
            first=VisibleTest(self.hw,clock=lambda:0,birth=lambda pid:'one',state_path=path,boot_id='boot')
            first.begin('a'*32,20,42,None); first.end()
            second=VisibleTest(self.hw,clock=lambda:1,birth=lambda pid:'one',state_path=path,boot_id='boot')
            with self.assertRaises(ValueError): second.begin('a'*32,20,42,None)
