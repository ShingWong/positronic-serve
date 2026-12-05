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

# positronic_serve/server.py
import json
import re
from urllib.parse import urlsplit, urlunsplit

from starlette.applications import Starlette
from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from positronic_serve.audit import deny_bound_mismatch
from positronic_serve.auth import (
    BoundKeyManager,
    build_key_manager,
    host_matches_domain,
    ip_in_subnet,
)

MAX_BODY_BYTES = 1024 * 1024
_BRAIN_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")


class _BadBody(Exception):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.message = message


def _validate_brain(name) -> str:
    if not isinstance(name, str) or ".." in name or not _BRAIN_RE.fullmatch(name):
        raise _BadBody(400, "invalid brain name")
    return name


def _strip_userinfo(url: str) -> str:
    try:
        parts = urlsplit(str(url))
        if "@" in parts.netloc:
            netloc = parts.netloc.rsplit("@", 1)[1]
            return urlunsplit((parts.scheme, netloc, parts.path, parts.query, parts.fragment))
    except ValueError:
        pass
    return str(url)


async def _body(request: Request) -> dict:
    raw = await request.body()
    if len(raw) > MAX_BODY_BYTES:
        raise _BadBody(413, "request body too large")
    if not raw:
        return {}
    try:
        parsed = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError, RecursionError):
        raise _BadBody(400, "invalid JSON body")
    if not isinstance(parsed, dict):
        raise _BadBody(400, "JSON body must be an object")
    return parsed


def _all_xff(request: Request) -> str:
    """Combine every X-Forwarded-For header line in order (RFC 9110 §5.3)."""
    vals = request.headers.getlist("x-forwarded-for")
    return ", ".join(v for v in vals if v)


def _bearer_token(request: Request) -> str | None:
    header = request.headers.get("authorization", "")
    if len(header) >= 7 and header[:7].lower() == "bearer ":
        return header[7:]
    return None


def _auth_ok(request: Request, cfg: dict, mgr=None) -> bool:
    if mgr is None:
        mgr = build_key_manager(cfg.get("auth", {}))
    token = _bearer_token(request)
    if isinstance(mgr, BoundKeyManager):
        claims = mgr.inspect(token)
        if claims is None:
            return False
    else:
        if not mgr.validate(token):
            return False
        claims = mgr.inspect(token)
        if claims is None:                # local/single carry no claims
            return True
    origin = _origin(request, cfg)
    if not ip_in_subnet(origin, claims.get("allowed_subnet", "")):
        _deny_bound_mismatch(cfg, mgr, claims, origin, request,
                             reason="subnet_mismatch")
        return False
    if not host_matches_domain(request.headers.get("host", ""),
                                claims.get("allowed_domain", "")):
        _deny_bound_mismatch(cfg, mgr, claims, origin, request,
                             reason="domain_mismatch")
        return False
    return True


def _origin(request: Request, cfg: dict) -> str:
    """Direct peer address, unless a trusted proxy forwarded the request."""
    peer = (request.client.host if request.client else "") or ""
    xff = _all_xff(request)
    trusted = cfg.get("trusted_proxies") or []
    if not xff or not _trusted(peer, trusted):
        return peer
    hops = [hop.strip() for hop in xff.split(",") if hop.strip()]
    for hop in reversed(hops):
        if not _trusted(hop, trusted):
            return hop
    return hops[0] if hops else peer


def _trusted(ip: str, cidrs: list) -> bool:
    return any(ip_in_subnet(ip, cidr) for cidr in cidrs)


def _deny_bound_mismatch(cfg: dict, mgr, claims: dict, origin: str,
                         request: Request, *, reason: str = "bound_mismatch") -> None:
    deny_bound_mismatch(
        cfg,
        origin=origin,
        claims=claims,
        path=request.url.path,
        key_id=(mgr.describe() or {}).get("key_id"),
        forwarded_for=_all_xff(request) or None,
        host=request.headers.get("host") or None,
        reason=reason,
    )


def create_app(cfg: dict):
    from positronic_ai.ops import ask as _ask
    from positronic_ai.ops import consolidate as _cons
    from positronic_ai.ops import ingest as _ing
    from positronic_ai.ops import prune as _pr
    from positronic_ai.ops import recall as _rc

    pdir = cfg.get("dir")
    brain = cfg.get("brain", "kairos")
    mgr = build_key_manager(cfg.get("auth", {}))

    async def healthz(request: Request):
        return JSONResponse({"ok": True, "brain": brain,
                             "peers": len(cfg.get("peers", []))})

    async def recall(request: Request):
        if not _auth_ok(request, cfg, mgr):
            return JSONResponse({"error": "unauthorized"}, status_code=401)
        try:
            b = await _body(request)
            k = max(1, int(b.get("k", 8)))
            cw = max(0, int(b.get("context_window", 0)))
        except _BadBody as e:
            return JSONResponse({"error": e.message}, status_code=e.status)
        except (TypeError, ValueError):
            return JSONResponse({"error": "invalid parameter"}, status_code=400)
        out = await run_in_threadpool(
            _rc.run, pdir, str(b.get("text", "")), k=k,
            consolidation=b.get("consolidation"), context_window=cw)
        return JSONResponse(out)

    async def ask(request: Request):
        if not _auth_ok(request, cfg, mgr):
            return JSONResponse({"error": "unauthorized"}, status_code=401)
        try:
            b = await _body(request)
        except _BadBody as e:
            return JSONResponse({"error": e.message}, status_code=e.status)
        out = await run_in_threadpool(_ask.run, pdir, str(b.get("object", "")))
        return JSONResponse(out)

    async def consolidate(request: Request):
        if not _auth_ok(request, cfg, mgr):
            return JSONResponse({"error": "unauthorized"}, status_code=401)
        try:
            b = await _body(request)
            target_brain = _validate_brain(
                brain if b.get("brain") is None else b.get("brain"))
            arousal = float(b.get("arousal", 0.4))
        except _BadBody as e:
            return JSONResponse({"error": e.message}, status_code=e.status)
        except (TypeError, ValueError):
            return JSONResponse({"error": "invalid parameter"}, status_code=400)
        out = await run_in_threadpool(
            _cons.run, pdir, str(b.get("text", "")),
            brain=target_brain, arousal=arousal)
        return JSONResponse(out)

    async def prune(request: Request):
        if not _auth_ok(request, cfg, mgr):
            return JSONResponse({"error": "unauthorized"}, status_code=401)
        out = await run_in_threadpool(_pr.run, pdir, brain=brain)
        return JSONResponse(out)

    async def ingest(request: Request):
        if not _auth_ok(request, cfg, mgr):
            return JSONResponse({"error": "unauthorized"}, status_code=401)
        try:
            b = await _body(request)
            target_brain = _validate_brain(
                brain if b.get("brain") is None else b.get("brain"))
            arousal = float(b.get("arousal", 0.5))
        except _BadBody as e:
            return JSONResponse({"error": e.message}, status_code=e.status)
        except (TypeError, ValueError):
            return JSONResponse({"error": "invalid parameter"}, status_code=400)
        out = await run_in_threadpool(
            _ing.run, pdir, str(b.get("text", "")),
            brain=target_brain, arousal=arousal)
        return JSONResponse(out)

    async def peers(request: Request):
        if not _auth_ok(request, cfg, mgr):
            return JSONResponse({"error": "unauthorized"}, status_code=401)
        safe_peers = [_strip_userinfo(p) for p in cfg.get("peers", [])]
        return JSONResponse({"peers": safe_peers})

    async def federated_recall(request: Request):
        if not _auth_ok(request, cfg, mgr):
            return JSONResponse({"error": "unauthorized"}, status_code=401)
        try:
            b = await _body(request)
            k = max(1, int(b.get("k", 8)))
        except _BadBody as e:
            return JSONResponse({"error": e.message}, status_code=e.status)
        except (TypeError, ValueError):
            return JSONResponse({"error": "invalid parameter"}, status_code=400)
        from positronic_serve.federation import federated_recall as _fed
        out = await run_in_threadpool(_fed, cfg, str(b.get("text", "")), k=k)
        return JSONResponse(out)

    return Starlette(routes=[
        Route("/healthz", healthz, methods=["GET"]),
        Route("/v1/memory/recall", recall, methods=["POST"]),
        Route("/v1/memory/ask", ask, methods=["POST"]),
        Route("/v1/memory/consolidate", consolidate, methods=["POST"]),
        Route("/v1/memory/prune", prune, methods=["POST"]),
        Route("/v1/memory/ingest", ingest, methods=["POST"]),
        Route("/v1/federation/peers", peers, methods=["GET"]),
        Route("/v1/memory/federated_recall", federated_recall, methods=["POST"]),
    ])