"""Same-origin bridge from the browser to the MediaMTX sidecar.

The hub does not carry video. Frames go camera → companion → MediaMTX →
browser, and MediaMTX is a Go process built for exactly that; pushing a few
megabits per camera through this asyncio process would add latency to the
MAVLink relay the hub exists to protect.

What the hub *does* carry is the WebRTC handshake — a couple of KB of SDP per
viewer, once. It has to, for three reasons that all point the same way:

  * The page is served over HTTPS through the reverse proxy. A `fetch` to a plain-HTTP
    MediaMTX on the LAN is mixed content and the browser refuses it.
  * Cross-origin means CORS preflight and a second thing to misconfigure.
  * MediaMTX has no notion of the identity provider. Proxying through the hub puts video
    behind the same gate as everything else instead of inventing a second one.

So: signalling through here, media peer-to-peer straight from MediaMTX. That
is the normal WebRTC shape and it is why this file is small.
"""

from __future__ import annotations

import logging

from aiohttp import ClientTimeout, web

log = logging.getLogger(__name__)

# Generous: an SDP exchange is small but MediaMTX may be waiting on a
# publisher to appear. Still bounded — a hung upstream must not pin a worker.
WHEP_TIMEOUT = ClientTimeout(total=15)

# Headers we refuse to forward. Hop-by-hop headers are meaningless to the
# upstream, and Host would make MediaMTX route on the public name.
_SKIP_REQUEST_HEADERS = {
    "host", "connection", "keep-alive", "transfer-encoding", "upgrade",
    "proxy-authorization", "proxy-authenticate", "te", "trailer",
    "content-length", "cookie", "authorization",
}
_SKIP_RESPONSE_HEADERS = {
    "connection", "keep-alive", "transfer-encoding", "upgrade",
    "content-length", "content-encoding",
}


class VideoProxy:
    """Reverse-proxies the WHEP endpoints of one MediaMTX instance."""

    def __init__(self, base_url: str, session_factory):
        # session_factory is a callable returning an aiohttp.ClientSession, so
        # the hub owns the session lifetime and this stays testable.
        self._base = base_url.rstrip("/")
        self._session_factory = session_factory

    @property
    def base_url(self) -> str:
        return self._base

    def whep_url(self, path: str) -> str:
        return f"{self._base}/{path.strip('/')}/whep"

    async def handle(self, request: web.Request, path: str) -> web.StreamResponse:
        """Forward one WHEP request (SDP offer in, SDP answer out)."""
        url = self.whep_url(path)
        headers = {k: v for k, v in request.headers.items()
                   if k.lower() not in _SKIP_REQUEST_HEADERS}
        body = await request.read()

        try:
            session = self._session_factory()
            async with session.request(
                request.method, url, data=body, headers=headers,
                timeout=WHEP_TIMEOUT, allow_redirects=False,
            ) as upstream:
                payload = await upstream.read()
                out = {k: v for k, v in upstream.headers.items()
                       if k.lower() not in _SKIP_RESPONSE_HEADERS}
                # WHEP replies 201 with a Location for the session resource.
                # It is an upstream-absolute path; rewrite it so the browser's
                # follow-up DELETE comes back through the hub rather than
                # straight at a MediaMTX it cannot reach.
                loc = out.get("Location")
                if loc:
                    out["Location"] = _rewrite_location(loc, path)
                return web.Response(status=upstream.status, body=payload,
                                    headers=out)
        except Exception as exc:
            # A camera that is not publishing is the common case here, not an
            # error worth a stack trace — the UI renders it as "no signal".
            log.info("WHEP proxy to %s failed: %s", url, exc)
            return web.json_response(
                {"error": "video upstream unavailable", "detail": str(exc)},
                status=502)


def _rewrite_location(location: str, path: str) -> str:
    tail = location.rsplit("/whep", 1)[-1] if "/whep" in location else ""
    return f"/video/{path.strip('/')}/whep{tail}"
