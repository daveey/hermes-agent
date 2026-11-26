"""Linux probe subprocess custody, including detached successor owners."""
import subprocess

import psutil
from tests.e2e.core.dashboard import _reaper


def run_owned_probe(command, *, cwd, env, timeout, ready=None):
    _reaper.adopt_orphans()
    parent = psutil.Process()
    prior = {(p.pid, p.create_time()) for p in parent.children(recursive=True)}
    proc = None

    def find():
        found = {}
        for child in parent.children(recursive=True):
            try:
                if (child.pid, child.create_time()) in prior:
                    continue
                started = _reaper.start_time(child.pid)
                if started is not None:
                    found[(child.pid, started)] = _reaper.cmdline(child.pid)
                elif child.ppid() == parent.pid:
                    child.wait(timeout=0)  # collect an already adopted zombie
            except psutil.NoSuchProcess:
                pass
        return found

    try:
        proc = subprocess.Popen(command, cwd=cwd, env=env, stdin=subprocess.DEVNULL,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, start_new_session=True)
        if ready is not None:
            ready(proc)
        out, err = proc.communicate(timeout=timeout)
        return subprocess.CompletedProcess(command, proc.returncode, out, err)
    finally:
        try:
            if proc is not None:
                if proc.poll() is None:
                    proc.kill()
                proc.wait(timeout=10)
            # Reap before draining pipes: a detached child may inherit stdout.
            _reaper.reap(find, timeout=2)
            assert not find(), 'probe descendants survived cleanup'
            if proc is not None:
                proc.communicate(timeout=10)
        finally:
            _reaper.release_orphans()
