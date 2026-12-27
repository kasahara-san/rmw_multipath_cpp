#!/usr/bin/env python3
"""sudo ./multipath down: stop rmw_multipath on this PC, also at login and boot.

Stops the user's Router, removes the ~/.bashrc block and stops the root
services.  node.json5, certificates, profiles and images are kept."""
from pathlib import Path
import shlex
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'control'))
from multipath import provision as p  # noqa: E402
from multipath.config import ConfigError, find_config, load  # noqa: E402

BEGIN = '# >>> rmw_multipath_cpp (managed by ./multipath setup) >>>'
END = '# <<< rmw_multipath_cpp <<<'


def setup_command(bashrc):
    """The `setup` that restores the block, with the overlays it had."""
    lines, inside, overlays = bashrc.splitlines(), False, []
    for line in lines:
        if line == BEGIN:
            inside = True
        elif line == END:
            inside = False
        elif inside and line.startswith('source ') and line.endswith('/install/local_setup.bash'):
            overlays.append(shlex.split(line)[1].removesuffix('/install/local_setup.bash'))
    return ' '.join(['./multipath setup', *(f'--overlay {shlex.quote(path)}' for path in overlays)])


def written_role():
    path = find_config(None)
    try:
        return load(path)['node']['role'] if path else None
    except ConfigError:
        return None   # a broken file must not keep the PC from stopping


def main():
    bashrc = Path(p.invoking_user().pw_dir) / '.bashrc'
    text = bashrc.read_text() if bashrc.exists() else ''
    restore = setup_command(text)
    role = written_role()
    p.as_user(['systemctl', '--user', 'disable', '--now', 'rmw-multipath-router.service'], capture_output=True)
    if BEGIN in text:
        p.as_user(['bash', ROOT / 'bringup/install-shell-env.sh', '--remove'])
    p.stop_everything()
    print(f"""
Stopped on this PC; it stays off after a reboot. Terminals already open keep
this RMW until you close them. node.json5 and the certificates are kept.
To use it again, follow "Get started" in the README from the start:
  1. each robot PC that was shut down:  ./multipath setup
  2. control PC, also if only a robot was shut down:  ./multipath setup
     (registered robots need no new line: press Enter, then answer Y)
On this PC, step {'2' if role == 'server' else '1'} is:  {restore}""")


if __name__ == '__main__':
    main()
