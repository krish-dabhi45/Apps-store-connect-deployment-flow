"""Guard the two bugs that shipped for full-mode deploy:

  1. the dashboard passed a flag the CLI never defined (--full), and
  2. after that was fixed to --submit, the child `python -m asc_pipeline` was
     spawned from the config-home cwd and resolved to a STALE site-packages copy
     that still lacked --submit ("unrecognized arguments: --submit").

Both surface identically to the operator, so this reproduces the real launch:
each mode's flags, spawned from a foreign cwd with the server's PYTHONPATH pin,
must be accepted by the run parser."""

import os
import subprocess
import sys
import tempfile

from asc_pipeline.dashboard.server import MODE_FLAGS, PKG_ROOT


def test_every_mode_launches_the_servers_own_code():
    env = os.environ.copy()
    env["PYTHONPATH"] = PKG_ROOT + (os.pathsep + env["PYTHONPATH"]
                                    if env.get("PYTHONPATH") else "")
    with tempfile.TemporaryDirectory() as foreign_cwd:  # no asc_pipeline/ on it
        for mode, flags in MODE_FLAGS.items():
            out = subprocess.run(
                [sys.executable, "-m", "asc_pipeline", "run", "--input", "x.json", *flags],
                cwd=foreign_cwd, env=env, capture_output=True, text=True,
            )
            assert "unrecognized arguments" not in out.stderr, \
                f"mode {mode!r} flags {flags} rejected: {out.stderr.strip()}"


if __name__ == "__main__":
    test_every_mode_launches_the_servers_own_code()
    print("OK: every dashboard mode launches the server's own code with accepted flags")
