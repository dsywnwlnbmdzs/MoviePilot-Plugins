# Subscription inventory reconciliation (1.7.20)

Ordinary episodic subscriptions now refresh the selected drive's directory reader
before calculating missing episodes. The read-only check includes the current
season, the old platform season and exact identity/season aliases in known anime
category roots. A read failure, an ambiguous show or an unparseable video defers
the subscription instead of treating it as missing. The old category is not a
write destination. Independent routing is still opt-in.

The share-transfer and offline queue paths recheck before preparing writes.
An ordinary queued offline package is also checked at submission; an unverified
or partly present package is deferred without blacklisting its source. Normal
complete STRM scans reconcile positive episode observations for active
subscriptions on the selected drive without searching. Upgrade policies,
other-drive ownership, arbitrary custom directory layouts and existing media
migration are not changed.

Run python -m unittest discover -s tests -p test_cloud_routing.py and
python tests/test_unified_cloudsubscribe.py. Real cloud/Emby and full container
regression remain necessary; the checks do not modify cloud media.
