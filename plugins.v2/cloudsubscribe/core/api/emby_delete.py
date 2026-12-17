"""Emby gateway deletion: explicit administrator action, not scan webhooks."""
from __future__ import annotations

import asyncio
import logging
import re
from pathlib import Path

import httpx
from starlette.responses import Response

from ...utils.scoped_delete import allowed, recycle_one, DeleteRejected, DeleteIncomplete

_ITEM = re.compile(r"/(?:emby/)?Items/([A-Za-z0-9_-]{1,128})(/Delete)?/?$", re.I)
_BATCH = re.compile(r"/(?:emby/)?Items(/Delete)?/?$", re.I)
_ID = re.compile(r"[A-Za-z0-9_-]{1,128}\Z")
logger = logging.getLogger(__name__)


def delete_route(method, path, ids=()):
    batch = _BATCH.fullmatch(path)
    if batch and ((method == "DELETE" and not batch.group(1)) or (method == "POST" and batch.group(1))):
        return ids[0] if len(ids) == 1 and _ID.fullmatch(ids[0]) else ""
    match = _ITEM.fullmatch(path)
    if match and ((method == "DELETE" and not match.group(2)) or (method == "POST" and match.group(2))):
        return match.group(1) if not ids else ""
    return None


def admin_id(response):
    # Emby /Users/Query requires administrator authentication. Fail closed on
    # multiple enabled administrators: never guess the caller's deletion policy.
    if not isinstance(response, dict) or not isinstance(response.get("Items"), list):
        return None
    users = response["Items"]
    if response.get("TotalRecordCount") != len(users) or len(users) > 100:
        return None
    if any(not isinstance(u, dict) or not isinstance(u.get("Policy"), dict) for u in users):
        return None
    if any(u["Policy"].get("IsAdministrator") is True
           and type(u["Policy"].get("IsDisabled")) is not bool for u in users):
        return None
    admins = [u for u in users if u["Policy"].get("IsAdministrator") is True
              and u["Policy"].get("IsDisabled") is False]
    if len(admins) != 1:
        return None
    policy = admins[0]["Policy"]
    user = str(admins[0].get("Id") or "")
    if (policy.get("EnableContentDeletion") is not True
            or policy.get("EnableAllFolders") is not True
            or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", user)):
        return None
    return user


async def handle_delete(gateway, client, req, item, token_and_query, read_strm):
    if not item:
        return Response("Batch and folder deletion are not supported in scoped mode", status_code=409)
    owner = gateway.delete_owner
    if not allowed(owner):
        return Response("Scoped deletion is disabled", status_code=403)
    token, auth = token_and_query(req)
    if token is None:
        return Response(status_code=401)
    # No supplied UserId, item path, cloud ID or request body is trusted.
    user = admin_id(await gateway.get_json(client, "/Users/Query", req, auth, (("Limit", "100"),)))
    if user is None:
        return Response("Administrator deletion permission could not be verified", status_code=403)
    info = await gateway.get_json(client, f"/Users/{user}/Items/{item}", req, auth,
                                  (("Fields", "Path,MediaSources"),))
    if (not isinstance(info, dict) or str(info.get("Id")) != item
            or info.get("CanDelete") is not True
            or info.get("MediaType") != "Video" or info.get("IsFolder") is True
            or info.get("Type") not in {"Movie", "Episode", "Video"}
            or not isinstance(info.get("Path"), str)):
        return Response("Only a single video item can be deleted", status_code=409)
    path = info["Path"]
    content = read_strm(gateway.root, path)
    sources = info.get("MediaSources")
    if (not content or not gateway.local_url(content) or not isinstance(sources, list)
            or len(sources) != 1 or not isinstance(sources[0], dict)
            or sources[0].get("Path") not in {path, content}):
        return Response("Single signed STRM source could not be verified", status_code=409)
    # Check Emby's own deletion scope as well as the authenticated user's policy.
    delete_info = await gateway.get_json(client, f"/Items/{item}/DeleteInfo", req, auth, ())
    paths = delete_info.get("Paths") if isinstance(delete_info, dict) else None
    if not isinstance(paths, list) or not any(isinstance(p, str) and (
            p == path or p.rstrip("/") == str(Path(path).parent)
    ) for p in paths):
        return Response("Emby deletion scope could not be verified", status_code=403)
    try:
        result = await asyncio.to_thread(recycle_one, owner, gateway.root,
                                         gateway.strm_origin, gateway.route, path, content)
    except DeleteRejected:
        logger.warning("Scoped Emby deletion stopped before confirmed recycle")
        return Response("Cloud deletion not confirmed; inspect cloud and STRM before retrying", status_code=409)
    except DeleteIncomplete:
        logger.warning("Scoped Emby deletion: cloud recycled, local cleanup incomplete")
        return Response("Cloud file recycled; local cleanup requires review", status_code=502)
    # Report changed files via the same authenticated Emby connection. Do not
    # call native DELETE on a read-only library, or pretend cloud recycle failed
    # when a subsequent metadata refresh is unavailable.
    try:
        response = await client.post(gateway.emby + "/Library/Refresh", params=auth,
                                     headers=gateway.auth_headers(req))
        refreshed = 200 <= response.status_code < 300
    except httpx.HTTPError:
        refreshed = False
    logger.info("Scoped Emby deletion: cloud=1 strm=1 history=%s refresh=%s",
                result["history_deleted"], "requested" if refreshed else "failed")
    return Response(status_code=204, headers={"Cache-Control": "no-store",
                    "X-CloudSubscribe-Refresh": "requested" if refreshed else "failed",
                    "X-CloudSubscribe-History": "review" if result["history_deleted"] is None else str(result["history_deleted"])})
