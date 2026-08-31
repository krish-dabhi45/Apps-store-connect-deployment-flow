"""Apple metadata length limits.

VERIFIED PROVENANCE: these numbers are NOT present in Apple's OpenAPI spec
(resources/openapi/latest.json — every metadata string has maxLength=None) and
NOT hardcoded in fastlane deliver (upload_metadata.rb only checks length > 0).
They come only from Apple's App Store Connect Help and are enforced
server-side. Source: https://developer.apple.com/help/app-store-connect/reference/app-information
and .../manage-your-apps-availability . Treat as documented constants, refresh
if Apple changes them.

Units matter: `keywords` is limited by UTF-8 BYTES, not characters (per the
project's locked learned principle). Everything else is character count.
"""

from __future__ import annotations

# (field name as it appears in the ASC API, limit, unit)
NAME_MAX_CHARS = 30            # AppInfoLocalization.name
SUBTITLE_MAX_CHARS = 30       # AppInfoLocalization.subtitle
KEYWORDS_MAX_BYTES = 100      # AppStoreVersionLocalization.keywords (comma-separated, UTF-8 bytes)
PROMOTIONAL_TEXT_MAX_CHARS = 170   # AppStoreVersionLocalization.promotionalText
DESCRIPTION_MAX_CHARS = 4000       # AppStoreVersionLocalization.whatsNew and .description
WHATS_NEW_MAX_CHARS = 4000

# --- Minimum useful spend -------------------------------------------------
# Apple's caps are the ceiling; these are the floor. An unspent character in an
# indexed field is a query the app cannot rank for, and ranking at the top of a
# search is the whole point of the listing — a 12-byte keyword field forfeits 88
# bytes of search surface. Set well under each cap so a good-but-terse field
# passes and only a genuinely wasted budget fails.
# `name` has no floor: it is the registered brand, not the model's to pad.
# Set near HALF the cap, not near it. A floor that fights good copy is the same
# mistake as a cap the model cannot count to: this repo already paid 618.9s to
# regenerate a 4000-char description because a 30-char field was six over, and a
# tight floor buys the identical bill in reverse. "Ad blocker and VPN" is 18 good
# characters; "Fast web" is 8 wasted ones. These numbers separate those two.
SUBTITLE_MIN_CHARS = 16            # of 30 — the second-heaviest ranking field
KEYWORDS_MIN_BYTES = 80            # of 100 — filled by machine (ASO top-up), never by the model,
                                   #          so this one can sit high without costing a retry
PROMOTIONAL_TEXT_MIN_CHARS = 100   # of 170 — the slot changeable without a review cycle
DESCRIPTION_MIN_CHARS = 700        # of 4000 — a stub description converts nothing
