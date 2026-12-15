# Subscription inventory reconciliation (1.7.20)

Scoped STRM subscriptions use an account/root/route-specific episodic snapshot
inside the existing private strm-media-names.sqlite3 database. Normal scans
and applied naming scans publish a new snapshot only after the full account
scan succeeds; preview never publishes a snapshot. Managed transfers and inbox
writes update individual rows without extending the full-scan timestamp. The
snapshot scope includes the configured video extensions. A complete scan
retains newer incremental observations and previous confirmed TMDB identity
for unchanged files, without recognizing the same media on every scan.

Queries use exact media aliases or TMDB identity, season/episode metadata and
the signed local STRM. Historical category names are not part of media identity.
The regular search, share transfer and offline submission checks use this same
local index: no repeated cloud directory reads in scoped mode. A missing,
failed, expired (48 hours), or ambiguous snapshot defers ordinary TV searches.
Run one complete STRM scan on upgrade, and after external cloud changes; keep
the existing scheduled scanner enabled to reconcile later edits/deletions.
There is no per-subscription fallback cloud scan. Non-scoped deployments retain
the previous cloud checks. Upgrade handling is unchanged.

The filename/size/path display table remains intact. The inventory stores only
a hash of the verified drive/account/file reference, not the signed URL. Scan
snapshots are atomically replaced; failed scans cannot confirm missing episodes.
Queries read only matching STRMs, not the entire local directory tree.

Run python tests/test_unified_cloudsubscribe.py and the runtime/container
regression. Real cloud/Emby integration remains required before release.

Local naming/write conflicts are reported separately from the verified episodic
inventory. A duplicate signed reference or blocked local rename can still
contribute a verified observation; every distinct cloud identity must have a
verified local STRM before a complete subscription snapshot is published.
Unverified collisions, incomplete cloud reads, cancellation and previews do
not establish missing episodes. Cleanup still requires the stricter original
conflict-free scan result. The administrator scan summary displays bounded
relative conflict paths and reasons, plus whether each conflict was indexed;
routine logs do not emit those paths or playback URLs.
