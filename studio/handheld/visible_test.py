"""Explicit, bounded visible inspection; separate from physical user activity."""
import math
import re
try:
    from offscreen_render import OffscreenRender
except ImportError:
    from .offscreen_render import OffscreenRender


class VisibleTest(OffscreenRender):
    MAX_SECONDS = 60

    def begin(self, token, seconds, peer_pid, activity, external_owner=False):
        if not isinstance(token, str) or not re.fullmatch(r'[a-f0-9]{32}', token):
            raise ValueError('Visible inspection requires a fresh job identity')
        if type(seconds) not in (int, float) or not math.isfinite(seconds) or not 0 < seconds <= self.MAX_SECONDS:
            raise ValueError('Visible inspection lasts at most 60 seconds')
        birth = self.birth(peer_pid)
        if birth is None: raise ValueError('Inspection owner is unavailable')
        if self.lease:
            if self.lease['id'] == token and self.lease['pid'] == peer_pid and self.lease['birth'] == birth:
                return dict(self.lease)
            raise ValueError('Another inspection is running')
        if external_owner or not self.protected(self.hardware.status()):
            raise ValueError('Inspection needs an open lid and both screens already protected')
        self.consume(token, peer_pid, birth)
        now = self.clock()
        self.lease = dict(id=token, pid=peer_pid, birth=birth, started_at=now,
                          expires_at=now + seconds, activity_at_start=activity)
        try:
            if self.hardware.wake_owned_blank() is not True:
                raise OSError('Display wake did not complete')
            self.tick(activity)
            if not self.lease: raise ValueError('Inspection ended during display preparation')
        except Exception:
            self.end(reason='wake_failed')
            raise
        return dict(self.lease)

    def end(self, token=None, peer_pid=None, *, relinquish=False, reason='owner_ended'):
        if not self.lease: return False
        if token is not None and (token != self.lease['id'] or peer_pid != self.lease['pid']
                                  or self.birth(peer_pid) != self.lease['birth']):
            raise ValueError('Inspection belongs to another process')
        # Waking releases the blank ownership record, so expiry must blank anew.
        if not relinquish: self.hardware.blank()
        self.last_end = {**self.lease, 'reason': reason}
        self.lease = None
        return True

    def tick(self, activity, external_owner=False):
        if not self.lease: return
        lease = self.lease
        if external_owner:
            self.end(relinquish=True, reason='external_owner')
        elif self.hardware.lid_closed():
            self.end(reason='lid_closed')
        elif activity != lease['activity_at_start']:
            self.end(relinquish=True, reason='physical_activity')
        elif self.clock() >= lease['expires_at']:
            self.end(reason='expired')
        elif self.birth(lease['pid']) != lease['birth']:
            self.end(reason='process_exit')
