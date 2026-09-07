"""Guard the two bugs that shipped for full-mode deploy:

  1. the dashboard passed a flag the CLI never defined (--full), and
  2. after that was fixed to --submit, the child `python -m asc_pipeline` was
     spawned from the config-home cwd and resolved to a STALE site-packages copy
     that still lacked --submit ("unrecognized arguments: --submit").

Both surface identically to the operator, so this reproduces the real launch:
each mode's flags, spawned from a foreign cwd with the server's PYTHONPATH pin,
must be accepted by the run parser."""

import os
import re
import sys
from pathlib import Path

# Ahead of site-packages: an older installed copy of asc_pipeline is exactly the
# staleness this file's second bug was about, and it would silently answer these
# imports when the file is run directly (sys.path[0] is tests/, not the repo).
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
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


def test_every_settings_box_is_a_key_the_server_writes():
    """A data-cfg box the server does not allow is silently dropped on save
    (api_config filters on `allowed`), so the operator edits a value that never
    reaches .env. Caught here rather than by noticing a knob stopped working."""
    import re
    from pathlib import Path
    from asc_pipeline.dashboard.server import CONFIG_FIELDS, TUNING_FIELDS
    html = (Path(__file__).resolve().parents[1]
            / "asc_pipeline/dashboard/templates/index.html").read_text()
    boxes = set(re.findall(r'data-cfg="([A-Z_0-9]+)"', html))
    allowed = {f[0] for f in CONFIG_FIELDS} | set(TUNING_FIELDS)
    assert boxes - allowed == set(), f"form boxes the server drops: {boxes - allowed}"
    assert allowed - boxes == set(), f"server keys with no form box: {allowed - boxes}"


if __name__ == "__main__":
    test_every_mode_launches_the_servers_own_code()
    test_every_settings_box_is_a_key_the_server_writes()
    print("OK: every dashboard mode launches the server's own code with accepted flags")


def test_every_required_env_key_is_settable_from_the_dashboard():
    """A key the pipeline REQUIRES but the UI cannot write is a dead end: the
    dashboard is the only control surface, so the operator's next move would be
    hand-editing a file — and the natural file to edit (the repo's) is not the
    one the pipeline reads. This is exactly how the second provider's key
    shipped unreachable.
    """
    from asc_pipeline.config import _REQUIRED_KEYS
    from asc_pipeline.dashboard.server import CONFIG_FIELDS, TUNING_FIELDS

    settable = {f[0] for f in CONFIG_FIELDS} | set(TUNING_FIELDS)
    assert set(_REQUIRED_KEYS) <= settable, \
        f"required but unsettable: {sorted(set(_REQUIRED_KEYS) - settable)}"
    # The key, the endpoint and the model, specifically. The key is not in
    # _REQUIRED_KEYS (an input-only command loads a Config without it) but a run
    # cannot start without it, so the UI must carry it.
    for key in ("NVIDIA_API_KEY", "NVIDIA_BASE_URL", "NVIDIA_MODEL"):
        assert key in settable, f"{key} cannot be set from the dashboard"


def test_every_dashboard_field_has_an_input_in_the_template():
    """The server-side allowlist and the hand-written form are two lists that
    have to agree: an allowlisted key with no input is unreachable, an input
    with no allowlist entry is silently dropped on save."""
    from asc_pipeline.dashboard.server import CONFIG_FIELDS, PKG_DIR, TUNING_FIELDS

    html = (PKG_DIR / "templates" / "index.html").read_text()
    rendered = set(re.findall(r'data-cfg="([A-Z0-9_]+)"', html))
    allowed = {f[0] for f in CONFIG_FIELDS} | set(TUNING_FIELDS)
    assert not allowed - rendered, f"allowlisted but no input: {sorted(allowed - rendered)}"
    assert not rendered - allowed, f"input but not allowlisted: {sorted(rendered - allowed)}"


def test_the_packaged_env_example_matches_the_repo_one_and_covers_every_key():
    """`asc-pipeline setup` and the dashboard both write from the PACKAGED
    template (asc_pipeline/.env.example, the only one in package-data), so a
    repo-root copy that has drifted from it configures a different pipeline than
    the one that ships."""
    from asc_pipeline.config import _REQUIRED_KEYS
    from asc_pipeline.dashboard.server import PKG_DIR

    packaged = (PKG_DIR.parent / ".env.example").read_text()
    assert packaged == (Path(__file__).resolve().parents[1] / ".env.example").read_text(), \
        "asc_pipeline/.env.example and the repo-root .env.example have drifted"
    defined = set(re.findall(r"^([A-Z0-9_]+)=", packaged, re.M))
    assert set(_REQUIRED_KEYS) <= defined, \
        f"template is missing required keys: {sorted(set(_REQUIRED_KEYS) - defined)}"
    for key in ("NVIDIA_API_KEY", "NVIDIA_MODEL",
                "LLM_TEMPERATURE_CONTENT", "LLM_TEMPERATURE_PRIVACY"):
        assert key in defined, f"{key} missing from the packaged .env.example"
    assert "ASO_" not in packaged, "a deleted subsystem's keys are still in the template"
