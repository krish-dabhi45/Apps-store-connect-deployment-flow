# Example `input.json` files

Seven inputs covering the combinations that actually change pipeline behaviour.
Every file here validates — `python -m asc_pipeline validate-input --input <file>`
passes on all seven, and each was run through `to_concept` → `normalize_fields`
→ `normalize_rules` to confirm it produces the release / territory / price values
it claims.

The apps and companies are fictional. The **field values are real**: category IDs
come from Apple's `appCategories` catalog, territory codes are Apple territory IDs
(ISO 3166-1 alpha-3), and price amounts are genuine App Store tier amounts.

## What each one demonstrates

| File | Platform | Price | Release | Territories | Privacy | Why it exists |
|---|---|---|---|---|---|---|
| [01-free-utility-ios.json](01-free-utility-ios.json) | iOS | free | MANUAL | all | none | The simplest valid input. No data collection at all, so Agent-2 skips the model entirely. |
| [02-paid-macos-scheduled.json](02-paid-macos-scheduled.json) | macOS | $19.99 | **SCHEDULED** | 8 listed | crash only | The only file with a scheduled date, an explicit territory list, and a non-iOS platform. |
| [03-freemium-ads-and-tracking-ios.json](03-freemium-ads-and-tracking-ios.json) | iOS | free | AFTER_APPROVAL | all | 6 types, **2 tracking** | The hardest privacy case: an ad SDK that shares data with a third party, so `used_for_tracking` is true. Also the only demo account on a free app. |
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
neither Apple nor your job database. A full run additionally needs an app that
already exists in App Store Connect with that exact `bundle_id`.

## Things that will bite you

- **`bundle_id` must already exist in App Store Connect.** The pipeline pushes
  metadata to an existing app; it does not create the app record. `push_api`
  halts with "no app found for bundleId" otherwise.
- **`primary_category` is not validated offline.** `appCategories` is a live
  Apple resource, not an enum in the vendored spec, so a typo here surfaces only
  when the deploy phase talks to Apple.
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
