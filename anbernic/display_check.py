#!/usr/bin/env python3
"""Run one local display inspection with a fixed, automatic screen-off deadline."""
import argparse
import os
from pathlib import Path
import signal
import subprocess
import sys
from uuid import uuid4
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'studio/handheld'))
from screen_guardian_client import request


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--seconds', type=int, default=30, choices=range(1, 61), metavar='1..60')
    parser.add_argument('command', nargs=argparse.REMAINDER)
    args = parser.parse_args()
    command = args.command[1:] if args.command[:1] == ['--'] else args.command
    if not command: parser.error('Provide the inspection command after --')
    token = uuid4().hex
    lease = request('inspection/begin', id=token, seconds=args.seconds)
    child = None
    try:
        child = subprocess.Popen(command, start_new_session=True)
        try:
            return child.wait(timeout=args.seconds)
        except subprocess.TimeoutExpired:
            os.killpg(child.pid, signal.SIGTERM)
            try: child.wait(timeout=2)
            except subprocess.TimeoutExpired:
                os.killpg(child.pid, signal.SIGKILL); child.wait()
            return 124
    finally:
        request('inspection/end', id=lease['id'])

if __name__ == '__main__': sys.exit(main())
