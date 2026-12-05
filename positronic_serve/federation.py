# =====================================================================
# Project Positronic — Polytemporal Cognitive Engram Memory Substrate
# Copyright (C) 2026 Shing Wong. All Rights Reserved.
# =====================================================================
# This program is DUAL-LICENSED. You may redistribute and/or modify it 
# under the terms of the GNU Affero General Public License as published by the 
# Free Software Foundation, either version 3 of the License, or (at your 
# option) any later version.
#
# Alternatively, commercial entities, multi-tenant instances, and Managed 
# Service Providers (MSPs) may utilize this program under a separate, 
# proprietary Commercial License Waiver issued directly by the copyright 
# holder, completely exempt from the network-use copyleft restrictions of 
# the AGPLv3 Section 13.
#
# This program is distributed in the hope that it will be useful, but 
# WITHOUT ANY WARRANTY; without even the implied warranty of 
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE. See the GNU 
# Affero General Public License for more details.
#
# You should have received a copy of the GNU Affero General Public License 
# along with this program. If not, see <https://gnu.org>.
# =====================================================================

# positronic_serve/federation.py
import collections
import json
import logging
import urllib.error
import urllib.parse
import urllib.request

log = logging.getLogger(__name__)

_MAX_PEER_BYTES = 4 * 1024 * 1024


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise urllib.error.HTTPError(
            req.full_url, code, f"redirect blocked ({code})", headers, fp)


_OPENER = urllib.request.build_opener(_NoRedirect())


def rrf_fuse(lists, *, k=8) -> list:
    """Reciprocal-rank fusion across per-source hit lists. Dedup by
    episode_id (once per source so a peer cannot boost by repeating an ID);
    each hit tagged with its source_host."""
    scores = collections.defaultdict(float)
    source_of = {}
    seen_global: set = set()
    order = []
    for src in lists:
        seen_in_src: set = set()
        for rank, hit in enumerate(src):
            eid = hit.get("episode_id")
            if not eid or eid in seen_in_src:
                continue
            seen_in_src.add(eid)
            scores[eid] += 1.0 / (rank + 60)
            if eid not in seen_global:
                seen_global.add(eid)
                source_of[eid] = dict(hit)
                order.append(hit)
    ranked = sorted(order, key=lambda h: -scores[h.get("episode_id")])
    out = []
    for h in ranked:
        merged = dict(h)
        merged["source_host"] = source_of.get(h.get("episode_id"), {}).get(
            "source_host", "local")
        out.append(merged)
        if len(out) >= k:
            break
    return out


def _call_peer(peer: str, text: str, *, timeout: float, key: str | None,
               k: int = 8) -> list:
    parsed = urllib.parse.urlparse(peer)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError(f"invalid peer URL scheme: {peer!r}")
    url = peer.rstrip("/") + "/v1/memory/recall"
    headers = {"Content-Type": "application/json"}
    if key:
        headers["Authorization"] = f"Bearer {key}"
    payload = json.dumps({"text": text, "k": max(1, int(k))}).encode()
    req = urllib.request.Request(url, data=payload, headers=headers, method="POST")
    with _OPENER.open(req, timeout=timeout) as resp:
        raw = resp.read(_MAX_PEER_BYTES + 1)
    if len(raw) > _MAX_PEER_BYTES:
        raise ValueError(f"peer {peer} response exceeded {_MAX_PEER_BYTES} bytes")
    j = json.loads(raw.decode("utf-8"))
    hits = j.get("results", [])
    for h in hits:
        h["source_host"] = peer
    return hits


def federated_recall(cfg: dict, text: str, k: int = 8, *,
                     timeout: float = 3.0) -> dict:
    """Local recall + one-hop peer fan-out. A bad peer is skipped, never fatal."""
    from positronic_ai.ops.recall import run as local_recall

    lists = []
    sources = []
    try:
        local = local_recall(cfg.get("dir"), text, k=k).get("results", [])
        for h in local:
            h["source_host"] = "local"
        lists.append(local)
        sources.append("local")
    except Exception as e:  # noqa: BLE001
        log.warning("local recall failed: %s", e)

    auth = cfg.get("auth") or {}
    default_key = auth.get("peer_key") or (
        auth.get("key") if auth.get("manager") == "single" else None)
    peer_keys = cfg.get("peer_keys") or {}
    for peer in cfg.get("peers", []):
        try:
            key = peer_keys.get(peer, default_key)
            hits = _call_peer(peer, text, timeout=timeout, key=key, k=k)
            if hits:
                lists.append(hits)
                sources.append(peer)
        except Exception as e:  # noqa: BLE001  (peer skip — never fail recall)
            log.warning("peer %s skipped: %s", peer, e)

    return {"results": rrf_fuse(lists, k=k), "sources": sources}