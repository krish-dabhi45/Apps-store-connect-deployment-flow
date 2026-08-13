# Example `input.json` files

Seven inputs covering the combinations that actually change pipeline behaviour.
Every file here validates — `python -m asc_pipeline validate-input --input <file>`
passes on all seven, and each was run through `to_concept` → `normalize_fields`
→ `normalize_rules` to confirm it produces the release / territory / price values
it claims.

The apps and companies are fictional. The **field values are real**: category IDs
come from Apple's `appCategories` catalog, territory codes are Apple territory IDs
(ISO 3166-1 alpha-3), and price amounts are genuine App Store tier amounts.

Only [01-free-utility-ios.json](01-free-utility-ios.json) carries the optional
**"App Name"** and **"User Access"** app-level fields — they are consulted only
when the app record has to be created (App Name becomes `app.name`; User Access is
recorded but not sent at creation). The other six omit them and target apps that
already exist, so they default harmlessly.

## What each one demonstrates

| File | Platform | Price | Release | Territories | Privacy | Why it exists |
|---|---|---|---|---|---|---|
| [01-free-utility-ios.json](01-free-utility-ios.json) | iOS | free | MANUAL | all | none | The simplest valid input. No data collection at all, so Agent-2 skips the model entirely. |
| [02-paid-macos-scheduled.json](02-paid-macos-scheduled.json) | macOS | $19.99 | **SCHEDULED** | 8 listed | crash only | The only file with a scheduled date, an explicit territory list, and a non-iOS platform. |
| [03-freemium-ads-and-tracking-ios.json](03-freemium-ads-and-tracking-ios.json) | iOS | free | AFTER_APPROVAL | all | 6 types, **2 tracking** | The hardest privacy case: an ad SDK that shares data with a third party, so `used_for_tracking` is true. Also the only file with **in-app purchases** (weekly/yearly subs + credit packs → the subscription disclosure block) and a **What's New** changelog. |
| [04-health-sensitive-data-ios.json](04-health-sensitive-data-ios.json) | iOS | free | MANUAL | 6 listed | 5 types, health + precise location | Sensitive categories linked to identity, plus a review demo account. Limited launch territories. |
| [05-encrypted-notes-export-compliance.json](05-encrypted-notes-export-compliance.json) | iOS | $4.99 | MANUAL | all | crash only | The only file with `uses_non_exempt_encryption: true` — the app ships its own crypto, so it is not export-exempt. |
| [06-kids-education-licensed-content.json](06-kids-education-licensed-content.json) | iOS | $2.99 | AFTER_APPROVAL | all | none | `USES_THIRD_PARTY_CONTENT` (licensed art and narration) and a `en-GB` primary locale. |
| [07-tvos-ambient-video.json](07-tvos-ambient-video.json) | tvOS | $9.99 | MANUAL | all | 2 types | tvOS platform and licensed footage. |

Coverage across the set: platforms `IOS` / `MAC_OS` / `TV_OS`; all three
`release_type` values; `all_territories` and explicit lists; free and paid tiers;
no-collection, minimal, sensitive, and tracking privacy shapes; both
`content_rights_declaration` values; encryption exempt and non-exempt.

## Running one

```bash
python -m asc_pipeline validate-input --input examples/01-free-utility-ios.json
python run_pipeline.py --input examples/01-free-utility-ios.json --dry-run
```

`--dry-run` needs `NVIDIA_API_KEYS` in `.env` (it calls the model) but touches
neither Apple nor your job database. A full run additionally needs ASC
credentials; if no app exists for that `bundle_id` it is created (which needs a
persisted Iris session and an `app.name`), otherwise the existing app is reused.

## Things that will bite you

- **App creation is automatic when the app is missing.** The pipeline finds the
  app by `bundle_id`; if it does not exist it registers the bundle ID (public
  REST) and creates the app on the Iris backend, then reuses it — all idempotent.
  Creating a new app needs a persisted Iris session (`APPLE_SESSION_STATE_PATH`)
  and a non-empty `app.name` (console field **"App Name"**); without a session it
  halts for a human rather than creating. An existing app is reused with no
  session needed. `bundle_id` is immutable once the app exists.
- **`primary_category` is not validated offline.** `appCategories` is a live
  Apple resource, not an enum in the vendored spec, so a typo here surfaces only
  when the deploy phase talks to Apple.
- **Subscriptions require real Terms and Privacy URLs.** If `In-App Purchases`
  lists `subscriptions`, the import hard-blocks unless `terms_url` and
  `privacy_url` are real `http(s)` URLs — a `[placeholder]` is rejected on review
  (Apple Guideline 3.1.2). One-time purchases with no subscriptions need neither.
- **`What's New` must describe real changes.** Whatever you list becomes the
  version's release notes verbatim (one bullet each); leave it out for a first
  release. `SKU` is optional and defaults to the `Bundle ID`.
- **The scheduled date in `02` is `2027-01-15`.** `normalize_rules` rejects a date
  in the past, so once that date passes the file stops validating — move it
  forward.
- **`skip_session: true` in every file.** Phase 3 pushes App Privacy Data Types
  through Iris, which needs an interactive 2FA login that is not implemented.
  With `true` the phase is skipped, so for files `03`, `04` and `07` the declared
  privacy data is carried through manufacture but **not pushed to Apple**.
- **`dsa_trader_status_confirmed` must be `true`.** It is a hard block, not a
  warning — set it only when the trader status really is confirmed at account
  level in App Store Connect.
- **Demo credentials are placeholders.** Replace them in `03` and `04` before any
  real submission; App Review will try to sign in with exactly what you send.
