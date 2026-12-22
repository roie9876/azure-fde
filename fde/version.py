"""Release version, plus the commit when running from a Git checkout so unreleased code is visible."""

import subprocess

from .runtime import ROOT


VERSION = '1.2.1'


def detect(root=ROOT):
    if not (root / '.git').exists():
        return VERSION
    try:
        commit, changes = [subprocess.run(['git', *command], cwd=root, capture_output=True, text=True, timeout=5,
                                          check=True).stdout.strip()
                           for command in (('rev-parse', '--short', 'HEAD'), ('status', '--porcelain'))]
    except (OSError, subprocess.SubprocessError):
        return VERSION + '+checkout'
    return f'{VERSION}+{commit}' + ('.modified' if changes else '')


BUILD = detect()
