"""App Store Connect JWT provider (ES256).

Direct port of fastlane spaceship/connect_api/token.rb, verified line-by-line:
  - alg ES256, header {kid: key_id, typ: JWT}
  - payload iat = now - 60  (clock-skew guard; Apple rejects tokens issued
    slightly in the future — see token.rb:102-103)
  - exp = now + duration; DEFAULT_TOKEN_DURATION=500, MAX_TOKEN_DURATION=1200 (20 min)
  - aud = 'appstoreconnect-v1' (or 'apple-developer-enterprise-v1' in-house)
  - iss = issuer_id for a team key; if absent, individual key -> sub='user'

The token is cached and refreshed proactively at exp - REFRESH_SKEW, not
reactively on 401, so an in-flight request never carries an expired token.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from pathlib import Path

import jwt  # PyJWT; ES256 needs `cryptography` installed

MAX_TOKEN_DURATION = 1200
DEFAULT_TOKEN_DURATION = 500
REFRESH_SKEW = 60  # refresh this many seconds before exp
_ISS_SKEW = 60     # iat backdate, matches token.rb


@dataclass
class JWTConfig:
    key_id: str
    issuer_id: str | None
    private_key_pem: str  # contents of the .p8 (PEM PKCS#8)
    in_house: bool = False
    duration: int = DEFAULT_TOKEN_DURATION

    @classmethod
    def from_p8_file(cls, key_id: str, issuer_id: str | None, p8_path: str | Path, **kw) -> "JWTConfig":
        return cls(key_id=key_id, issuer_id=issuer_id,
                   private_key_pem=Path(p8_path).read_text(), **kw)


class TokenProvider:
    def __init__(self, cfg: JWTConfig):
        if cfg.duration > MAX_TOKEN_DURATION:
            raise ValueError(f"duration {cfg.duration} exceeds Apple max {MAX_TOKEN_DURATION}")
        self._cfg = cfg
        self._text: str | None = None
        self._exp: int = 0

    def token(self) -> str:
        now = int(time.time())
        if self._text is None or now >= self._exp - REFRESH_SKEW:
            self._refresh(now)
        return self._text  # type: ignore[return-value]

    def _refresh(self, now: int) -> None:
        cfg = self._cfg
        self._exp = now + cfg.duration
        payload = {
            "iat": now - _ISS_SKEW,
            "exp": self._exp,
            "aud": "apple-developer-enterprise-v1" if cfg.in_house else "appstoreconnect-v1",
        }
        if cfg.issuer_id:
            payload["iss"] = cfg.issuer_id
        else:
            payload["sub"] = "user"
        self._text = jwt.encode(
            payload, cfg.private_key_pem, algorithm="ES256",
            headers={"kid": cfg.key_id, "typ": "JWT"},
        )
