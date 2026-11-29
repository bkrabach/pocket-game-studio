"""Disposable browser profiles, separate from persistent games and saves."""
from pathlib import Path
import shutil


def browser_scratch_root():
    return '/tmp' if Path('/sys/class/anbernic_misc/tpctrl').exists() and shutil.disk_usage('/tmp').free >= 128 * 1024**2 else None
