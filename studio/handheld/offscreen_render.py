"""A bounded compositor render grant that never illuminates either panel."""

import math
import json
import os
from pathlib import Path
import re
import tempfile
import time


def process_birth(pid, procroot=Path('/proc')):
    try:
        fields = (procroot / str(pid) / 'stat').read_text().rsplit(')', 1)[1].split()
        if fields[0] == 'Z':
            return None
        return fields[19]
    except (OSError, IndexError):
        return None


class OffscreenRender:
    MAX_SECONDS = 120

    def __init__(self, hardware, *, clock=time.monotonic, birth=process_birth, state_path=None, boot_id=None):
        self.hardware, self.clock, self.birth = hardware, clock, birth
        self.lease = None
        self.last_end = None
        self.cleanup_pending = False
        self.state_path = Path(state_path) if state_path else None
        self.boot_id = boot_id or (Path('/proc/sys/kernel/random/boot_id').read_text().strip()
                                   if Path('/proc/sys/kernel/random/boot_id').exists() else 'local')
        self.consumed, self.load_error = {}, None
        if self.state_path and self.state_path.exists():
            try:
                if self.state_path.stat().st_size > 262144:
                    raise ValueError('Render owner history exceeds its bound')
                saved = json.loads(self.state_path.read_text())
                if saved['boot'] == self.boot_id:
                    for row in saved['owners']:
                        if type(row['pid']) is not int or not isinstance(row['birth'],str):
                            raise ValueError('Invalid render owner record')
                        self.consumed[(row['pid'],row['birth'])] = row['id']
            except (OSError, ValueError, KeyError, TypeError) as error:
                self.load_error = str(error)

    def consume(self, token, pid, birth):
        if self.load_error:
            raise ValueError('Render owner recovery is unavailable: ' + self.load_error)
        # One worker owns one durable project job. Only dead process identities
        # can be forgotten; a late retry from a living worker remains rejected.
        self.consumed = {owner: value for owner,value in self.consumed.items()
                         if self.birth(owner[0]) == owner[1]}
        if (pid,birth) in self.consumed or token in self.consumed.values():
            raise ValueError('This render job already ended; start a new project job')
        if len(self.consumed) >= 1024:
            raise ValueError('Too many live render job owners')
        self.consumed[(pid,birth)] = token
        if not self.state_path:
            return
        self.state_path.parent.mkdir(parents=True,exist_ok=True)
        descriptor, temporary = tempfile.mkstemp(prefix='.render-owners-',dir=self.state_path.parent)
        try:
            with os.fdopen(descriptor,'w') as stream:
                json.dump({'boot':self.boot_id,'owners':[{'pid':owner[0],'birth':owner[1],'id':value}
                          for owner,value in self.consumed.items()]},stream)
                stream.flush(); os.fsync(stream.fileno())
            os.replace(temporary,self.state_path)
        finally:
            if os.path.exists(temporary): os.unlink(temporary)

    @staticmethod
    def protected(status):
        return (status.get('blank') is True and status.get('owned') is True
                and status.get('lid_closed') is False
                and status.get('dpms') == ['Off', 'Off']
                and status.get('brightness') == ['0', '0'])

    def begin(self, token, seconds, peer_pid, activity, external_owner=False):
        if not isinstance(token, str) or not re.fullmatch(r'[a-f0-9]{32}', token):
            raise ValueError('Render testing needs a fresh job identity')
        if type(seconds) not in (int, float) or not math.isfinite(seconds) or not 0 < seconds <= self.MAX_SECONDS:
            raise ValueError('A render test must last between zero and 120 seconds')
        birth = self.birth(peer_pid)
        if birth is None:
            raise ValueError('The render job owner is unavailable')
        if self.lease:
            if self.cleanup_pending:
                raise ValueError('The previous render preparation is still being retired')
            if self.lease['id'] == token and self.lease['pid'] == peer_pid and self.lease['birth'] == birth:
                return dict(self.lease)  # A retried response never extends time.
            raise ValueError('Another render test is already running')
        if external_owner or not self.protected(self.hardware.status()):
            raise ValueError('Both displays must already be powered off under studio protection')
        now = self.clock()
        self.consume(token,peer_pid,birth)  # Durable before touching the compositor.
        self.lease = {'id': token, 'pid': peer_pid, 'birth': birth, 'started_at': now,
                      'expires_at': now + seconds, 'activity_at_start': activity}
        try:
            self.hardware.begin_offscreen()
            expired = self.clock() >= self.lease['expires_at']
            if expired or self.birth(peer_pid) != birth:
                self.cleanup_pending = True
                self.end(reason="expired" if expired else "process_identity")
                raise ValueError('The render job expired or closed during preparation')
        except OSError:
            # Retain a cleanup obligation even if both preparation and its
            # immediate protective write failed. Later guardian ticks retry.
            self.cleanup_pending = True
            raise
        return dict(self.lease)

    def end(self, token=None, peer_pid=None, *, relinquish=False, reason="owner_ended"):
        if peer_pid is not None and (not isinstance(token, str) or not re.fullmatch(r'[a-f0-9]{32}', token)):
            raise ValueError('Ending a render test requires its job identity')
        if not self.lease:
            return False
        if token is not None and (token != self.lease['id'] or peer_pid != self.lease['pid']
                                  or self.birth(peer_pid) != self.lease['birth']):
            raise ValueError('The render test belongs to another job')
        # Never replace a physical wake or take display ownership from a user.
        status = self.hardware.status()
        if not relinquish and status.get('owned'):
            self.hardware.blank()
        self.last_end = {key: self.lease[key] for key in ('id', 'pid', 'birth')}
        self.last_end['reason'] = reason
        self.lease = None
        self.cleanup_pending = False
        return True

    def tick(self, activity, external_owner=False):
        if not self.lease:
            return
        if external_owner:
            self.end(relinquish=True, reason="external_owner")
            return
        lease = self.lease
        if self.cleanup_pending:
            reason = "cleanup_pending"
        elif self.clock() >= lease['expires_at']:
            reason = "expired"
        elif self.birth(lease['pid']) != lease['birth']:
            reason = "process_identity"
        elif activity != lease['activity_at_start']:
            reason = "physical_activity"
        else:
            status = self.hardware.status()
            if self.protected(status):
                return
            if status.get('lid_closed') is not False:
                reason = "lid_closed_or_unknown"
            elif status.get('owned') is not True:
                reason = "display_ownership"
            elif status.get('dpms') != ['Off', 'Off'] or status.get('blank') is not True:
                reason = "panel_power"
            else:
                reason = "backlight_readback"
        self.end(reason=reason)

    def status(self):
        return dict(self.lease) if self.lease and not self.cleanup_pending else None
