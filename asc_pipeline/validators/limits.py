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
# `name` is Apple's heaviest ranking field, so a bare short name forfeits the most
# search surface of any field. Agent-1 (generation/content_generator.py) writes it.
# 20, not the 24 the prompt asks for: the floor is here to catch a STUB — a
# coined 9-character brand that ranks for nothing — not to police the last
# character. "GPS Run Tracker: Pace" is 21 and is a finished name; failing it
# bought a full regeneration (~35s on a search-grounded model) and a worse
# answer. The prompt still targets 24-30; this is the hard gate under it.
NAME_MIN_CHARS = 20                # of 30 — the heaviest ranking field
# The floors below sit at the BOTTOM of the target range each prompt states
# (promotionalText 130-145 in
# AGENT2_CONTENT), so the validator fails exactly the field the prompt already
# told the model to widen instead of holding it to a second, looser number. A floor still costs a full regeneration
# when it fires — this repo paid 618.9s to regenerate a 4000-char description
# because a 30-char field was six over — so the floors sit at the bottom of each
# range, never in the middle of it.
SUBTITLE_MIN_CHARS = 24            # of 30 — the second-heaviest ranking field
KEYWORDS_MIN_BYTES = 80            # of 100 — Agent-1 owns the field and is held to this
                                   #          floor, with its prompt aiming at 90-100 so ~20
                                   #          bytes of headroom absorb de-duplication.
PROMOTIONAL_TEXT_MIN_CHARS = 130   # of 170 — the slot changeable without a review cycle
DESCRIPTION_MIN_CHARS = 700        # of 4000 — a stub description converts nothing
