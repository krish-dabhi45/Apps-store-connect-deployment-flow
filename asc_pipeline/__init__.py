"""ASC submission pipeline.

Two sections:
  - manufacture: input.json -> metadata.json  (LLM agents; Agent-1 researches
    the ranked fields against live search, writes nothing to Apple)
  - deploy: 3 phases (validate -> push-API -> push-session), Postgres-durable

Ground truth for field names/enums is resources/openapi/latest.json
(App Store Connect OpenAPI 3.0.1, info.version 4.4.1). Length limits are NOT
in that spec nor in fastlane; they come from Apple docs and live in
validators/limits.py with citations.
"""

__version__ = "1.1.11"
