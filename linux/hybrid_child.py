#!/usr/bin/env python3
"""Join a parent-created graphical cgroup, then exec without changing the PID.

LOCAL daemon implementation detail, never a USB command or a sudoers target.
Use /usr/bin/python3 -I <this-file> with CgroupSession.wrap_argv(). No shell,
subprocess, environment additions, PID selection, mkdir, or kill is performed.
The installed script and sibling hybrid_session.py must be administrator-owned.
"""
import importlib.util
import os
import sys


def _session_module():
    # -I intentionally excludes the script directory from sys.path. Import only
    # this fixed sibling of the administrator-installed script, not PYTHONPATH,
    # the working directory, or a location supplied in arguments/environment.
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'hybrid_session.py')
    spec = importlib.util.spec_from_file_location('_mixos_hybrid_session', path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def main(argv=None, *, enter=None):
    args = list(sys.argv[1:] if argv is None else argv)
    if (len(args) < 8 or args[0] != '--delegate' or args[2] != '--session' or
            args[4] != '--identity' or args[6] != '--'):
        print('hybrid_child: expected local delegated-session argv', file=sys.stderr)
        return 2
    try:
        if enter is None:
            enter = _session_module().enter_and_exec
        enter(args[1], args[3], args[5], args[7:])
        # A real exec never returns; injected test exec implementations may.
        return 0
    except (OSError, RuntimeError, ValueError) as exc:
        print('hybrid_child: ' + str(exc), file=sys.stderr)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
