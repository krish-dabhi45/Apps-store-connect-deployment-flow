"""Offline smoke tests for the foundation layer. No network, no secrets."""

import time


import jwt
from asc_pipeline.execution.auth.jwt_token import JWTConfig, TokenProvider
from asc_pipeline.validators import semantic, spec

from tests.throwaway_key import throwaway_p256_path

THROWAWAY = throwaway_p256_path()


def test_spec_enums():
    assert spec.spec_version() == "4.4.1"
    assert spec.SUCCESS_APP_VERSION_STATE in spec.enum("AppVersionState")
    assert spec.SUCCESS_APP_VERSION_STATE not in spec.enum("AppStoreVersionState")


def test_curse_and_copyright():
    assert semantic.check_curse_words("description", "tacos are delicious") == []
    assert semantic.check_curse_words("description", "please excuse the 'shit'")  # known hashed term
    assert semantic.check_copyright_date("copyright", "no year here")
    assert semantic.check_copyright_date("copyright", "2099 Acme")  # future
    assert semantic.check_copyright_date("copyright", "2026 Acme") == []


def test_keyword_bytes():
    ok = "photo,editor,filter"
    assert semantic.check_keywords_bytes("keywords", ok) == []
    too_long = "x" * 101
    assert semantic.check_keywords_bytes("keywords", too_long)


def test_jwt_es256_port():
    cfg = JWTConfig.from_p8_file("9S4458AWD8", "iss-uuid", THROWAWAY, duration=500)
    tp = TokenProvider(cfg)
    tok = tp.token()
    hdr = jwt.get_unverified_header(tok)
    assert hdr == {"kid": "9S4458AWD8", "typ": "JWT", "alg": "ES256"}
    claims = jwt.decode(tok, options={"verify_signature": False})
    assert claims["aud"] == "appstoreconnect-v1"
    assert claims["iss"] == "iss-uuid"
    now = int(time.time())
    assert claims["iat"] <= now - 60 + 2  # backdated ~60s
    assert claims["exp"] - claims["iat"] == 500 + 60
