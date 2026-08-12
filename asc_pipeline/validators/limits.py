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
