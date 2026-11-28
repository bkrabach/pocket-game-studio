"""Supplementary groups on firmware whose BusyBox lacks adduser-to-group."""
import fcntl
import os
from pathlib import Path
import tempfile


def ensure_group_member(user, group, group_file=Path('/etc/group')):
    if any(c in user + group for c in ':,\n\r'):
        raise ValueError('Invalid local account name.')
    target = group_file.resolve()
    with target.with_name(target.name + '.pgs.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        lines = target.read_text().splitlines()
        for index, line in enumerate(lines):
            fields = line.split(':')
            if len(fields) == 4 and fields[0] == group:
                members = fields[3].split(',') if fields[3] else []
                if user in members: return
                fields[3] = ','.join(members + [user])
                lines[index] = ':'.join(fields)
                stat = target.stat()
                with tempfile.NamedTemporaryFile(mode='w', dir=target.parent, delete=False) as out:
                    path = Path(out.name)
                    out.write('\n'.join(lines) + '\n')
                    out.flush()
                    os.fsync(out.fileno())
                try:
                    path.chmod(stat.st_mode & 0o777)
                    os.chown(path, stat.st_uid, stat.st_gid)
                    path.replace(target)
                finally:
                    path.unlink(missing_ok=True)
                return
        raise RuntimeError('Required group does not exist: ' + group)
