"""Offline tests for config loading, secret redaction, and validation."""

import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from asc_pipeline.config import Config, load_config

BASE_ENV = {
    "ASC_KEY_ID": "9S4458AWD8",
    "ASC_ISSUER_ID": "issuer-uuid-secret",
    "ASC_P8_PATH": "/nonexistent/AuthKey.p8",        # note the quotes — must be stripped
    # Required, never defaulted: NVIDIA_MODEL is the whole model decision and has
    # to be stated, not guessed. A silent default is how runs kept going to one
    # model while .env named another.
    "NVIDIA_API_KEY": " nv_a ",            # note the spaces — must be trimmed
    "NVIDIA_BASE_URL": "https://integrate.api.nvidia.com/v1",
    "NVIDIA_MODEL": "meta/llama-3.1-70b-instruct",
}


def _clear():
    for k in list(os.environ):
        if k.startswith(("ASC_", "PERPLEXITY_", "NVIDIA_", "LLM_", "JOB_", "DEPLOY_",
                         "POLL_", "APPLE_")):      # PERPLEXITY_ only to clear a stale one
            del os.environ[k]


def test_loads_the_one_api_key():
    _clear()
    os.environ.update(BASE_ENV)
    cfg = load_config(env_path="/dev/null")
    assert cfg.asc_key_id == "9S4458AWD8"
    assert cfg.nvidia_key_plain() == "nv_a"        # whitespace trimmed, quotes stripped
    assert cfg.nvidia_model == "meta/llama-3.1-70b-instruct"
    assert cfg.asc_token_duration == 500  # default


def test_secrets_are_redacted():
    _clear()
    os.environ.update(BASE_ENV)
    cfg = load_config(env_path="/dev/null")
    r = cfg.redacted()
    assert r["asc_issuer_id"] == "***"
    assert "issuer-uuid-secret" not in str(r)
    assert "nv_a" not in str(r)
    assert cfg.asc_issuer_id.get_secret_value() == "issuer-uuid-secret"  # still usable


def test_token_duration_bounds():
    _clear()
    os.environ.update(BASE_ENV | {"ASC_TOKEN_DURATION": "5000"})
    try:
        load_config(env_path="/dev/null")
        assert False, "expected duration validation error"
    except Exception as e:
        assert "1200" in str(e)


def test_validate_runtime_missing_p8():
    _clear()
    os.environ.update(BASE_ENV)
    cfg = load_config(env_path="/dev/null")
    try:
        cfg.validate_runtime()
        assert False, "expected FileNotFoundError"
    except FileNotFoundError:
        pass


def test_validate_runtime_ok_with_real_file():
    _clear()
    with tempfile.NamedTemporaryFile(suffix=".p8", delete=False) as f:
        f.write(b"dummy")
        p8 = f.name
    os.environ.update(BASE_ENV | {"ASC_P8_PATH": p8})
    cfg = load_config(env_path="/dev/null")
    cfg.validate_runtime()  # should not raise
    os.unlink(p8)


def test_missing_required_key_errors():
    _clear()
    os.environ.update({k: v for k, v in BASE_ENV.items() if k != "ASC_ISSUER_ID"})
    try:
        load_config(env_path="/dev/null")
        assert False, "expected RuntimeError for missing ASC_ISSUER_ID"
    except RuntimeError as e:
        assert "ASC_ISSUER_ID" in str(e)


if __name__ == "__main__":
    fns = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for fn in fns:
        fn()
        print("PASS", fn.__name__)
    print(f"\n{len(fns)} passed")


def test_the_endpoint_defaults_and_only_the_model_choice_is_required():
    """There is one URL that accepts this request shape, so it defaults in code —
    a .env only needs a line to point somewhere else. The model has no default."""
    _clear()
    os.environ.update({k: v for k, v in BASE_ENV.items() if k != "NVIDIA_BASE_URL"})
    cfg = load_config(env_path="/dev/null")
    assert cfg.nvidia_base_url == "https://integrate.api.nvidia.com/v1"

    for required in ("NVIDIA_MODEL",):
        _clear()
        os.environ.update({k: v for k, v in BASE_ENV.items() if k != required})
        try:
            load_config(env_path="/dev/null")
            assert False, f"{required} must be required"
        except RuntimeError as e:
            assert required in str(e)


def test_a_leftover_perplexity_env_is_named_in_the_error():
    """A .env from before the single-provider move still carries PERPLEXITY_*
    keys, which are read by nothing now. The failure has to say so rather than
    leave the operator staring at a file that looks configured."""
    _clear()
    os.environ.update({k: v for k, v in BASE_ENV.items() if k != "NVIDIA_MODEL"})
    os.environ["PERPLEXITY_API_KEY"] = "pplx-old"
    try:
        load_config(env_path="/dev/null")
        assert False, "expected the missing-key error"
    except RuntimeError as e:
        assert "PERPLEXITY_* keys are no longer read" in str(e)
