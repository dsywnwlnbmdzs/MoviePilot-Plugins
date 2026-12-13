# CloudSubscribe Emby gateway - experimental patch 0.1

Source anchors inspected at MoviePilot-Plugins b5c5e805506ff025d504cd9a2ac53edc070e2175 (CloudSubscribe 1.7.14), MoviePilot 02e987a8afd779e88e746cd8621f7c4977fb5e02. Experimental source candidate on security/hardened, not a production-ready release.

## Scope

* One optional Emby front listener inside the MoviePilot process, default port 8097. No additional container, no MediaWarp binaries, no runtime downloads, no admin Emby key.
* Proxy ordinary Emby HTTP requests and WebSocket messages. Recognize PlaybackInfo plus static video streams. Do not force direct play when Emby says incompatible. Preserve native handling for unmatched requests.
* Require an authenticated user PlaybackInfo and a matching user-scoped item, exact media source and a regular local STRM file under the shared mount. Revalidate item and playback info before fast-path requests. No arbitrary external URLs or query identifier override. Only forward range and user-agent to the existing CloudSubscribe local listener.
* Return 302 for explicitly approved HTTPS download hosts only. Requests carrying sensitive headers fall back to native Emby on a 302, because players may retain those headers on cross-origin redirects. CloudSubscribe relay responses preserve HEAD/206/Range and filter response headers. Do not assume all clients support direct play.
* No changes to existing media, STRM files, old Emby settings, cloud files, or databases. This patch does not implement multi-account routing, full/incremental enumeration, global outbound filtering, secure CloudSubscribe download redirect handling, plugin preinstallation, or upstream sync automation. Existing raw 9527 listener is still unauthenticated; never publish it externally. Existing CloudSubscribe relay code still needs its separate security patch. Do not expose this candidate to the public internet; Emby reverse-proxy and LAN trust semantics require real deployment validation.

## Apply to a clean source checkout (development only)

```
python3 patches/cloudsubscribe-emby/apply_patch.py /path/to/MoviePilot-Plugins
```

The script checks exact source anchors, compiles both modified Python files, and writes the module and lifecycle hooks. It is idempotent for an identical patch and aborts on conflicting anchors. It does not run Git commands, download anything, start a container, or modify existing STRM files. Review the resulting diff before building. The upstream full tree could not be cloned in this environment (DNS unavailable), so the hook test uses a fixture with the checked source anchors. The actual MP runtime must still be tested.

## Configuration design (not a complete install recipe)

Keep disabled by default. Candidate environment variables for a future locally built test container:

```
CS_EMBY_GATEWAY=0
CS_EMBY_GATEWAY_PORT=8097
CS_EMBY_ORIGIN=http://emby:8096
CS_EMBY_STRM_ORIGIN=http://moviepilot:9527
CS_EMBY_STRM_ROOT=/strm
CS_EMBY_DOWNLOAD_HOSTS=
```

Configure CloudSubscribe STRM generation and listener with the same origin/port and short route `d`. Use the same STRM mount at `/strm` in MP and Emby, read-only in Emby. Existing STRM from CineVault must not be blindly rewritten: file references differ. Use a separate test directory. The approved download hosts must be verified before enabling; an empty allowlist rejects 302 destinations. Do not expose 9527 to the host network. Expose 8097 only on trusted LAN after review; keep 8096 independent. To disable, set CS_EMBY_GATEWAY=0 and restart the plugin/container.

## Tests

```
pytest -q patches/cloudsubscribe-emby/tests
```

Local Python 3.13.5, httpx 0.28.1, starlette 0.50.0, uvicorn 0.48.0, websocket-client 1.9.0. 22 tests passed. Synthetic upstream tests for authenticated 302, sensitive-header fallback, Range/HEAD relay, denied/revoked access, unapproved download destination, local path/identifier checks, native progress passthrough, hook idempotence; actual loopback HTTP/WebSocket and shutdown. No real Emby/Infuse/115/Quark sessions, Docker image build, or full MP plugin suite were run. MP's dependency versions differ from the local test environment; compatibility is not yet established.
