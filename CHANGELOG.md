# Changelog

All notable changes to Farcaster Ark will be documented here.

## 0.1.0 - 2026-07-14

- Create immutable Farcaster account-state snapshots from Neynar APIs.
- Preserve authored casts and replies, reactions, relationships, profile and
  account records, enriched cast views, and current followers.
- Mirror referenced media into a SHA-256-addressed deduplicated store.
- Verify snapshot and media checksums.
- Resume completed API staging without repeating Neynar requests.
- Estimate known-minimum credit usage from a previous snapshot and enforce an
  optional budget.
- Support lower-cost protocol-only backups.
- Generate per-account monthly macOS launchd jobs.
- Block private-network media URLs and redirects by default.
