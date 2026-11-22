"""Trust forwarded identity only from explicitly configured immediate peers."""

from ipaddress import ip_address

from starlette.responses import JSONResponse


def address(value):
    parsed = ip_address(value)
    return getattr(parsed, "ipv4_mapped", None) or parsed


class TrustedProxyMiddleware:
    def __init__(self, app, trusted_networks=()):
        self.app = app
        self.networks = trusted_networks

    def trusted(self, ip):
        return any(ip in network for network in self.networks)

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        scope = dict(scope)
        headers = scope.get("headers", [])
        try:
            peer = address(scope["client"][0])
            if self.trusted(peer):
                forwarded = [value for name, value in headers if name.lower() == b"x-forwarded-for"]
                proto = [value for name, value in headers if name.lower() == b"x-forwarded-proto"]
                if (
                    len(forwarded) == len(proto) == 1
                    and len(forwarded[0]) <= 2048
                    and proto[0] in (b"http", b"https")
                ):
                    hops = forwarded[0].decode("ascii").split(",")
                    if not 1 <= len(hops) <= 16:
                        raise ValueError()
                    ips = [address(hop.strip()) for hop in hops]
                    candidate = peer
                    for ip in reversed(ips):
                        if not self.trusted(candidate):
                            break
                        candidate = ip
                    scope["client"] = (str(candidate), 0)
                    scope["scheme"] = proto[0].decode("ascii")
        except (ValueError, UnicodeError, TypeError, KeyError):
            pass
        # Downstream code uses the validated scope, not independently trusted headers.
        scope["headers"] = [
            (name, value)
            for name, value in headers
            if name.lower()
            not in (
                b"forwarded",
                b"x-forwarded-for",
                b"x-forwarded-proto",
                b"x-forwarded-host",
                b"x-real-ip",
            )
        ]
        await self.app(scope, receive, send)


class HTTPSRequiredMiddleware:
    def __init__(self, app, production=False):
        self.app = app
        self.production = production

    async def __call__(self, scope, receive, send):
        if self.production and scope["type"] == "http" and scope["scheme"] != "https":
            local_health = False
            try:
                local_health = address(scope["client"][0]).is_loopback and scope["path"] in (
                    "/api/v1/health/live",
                    "/api/v1/health/ready",
                )
            except (ValueError, TypeError, KeyError):
                pass
            if not local_health:
                response = JSONResponse(
                    status_code=400,
                    content={
                        "error": {
                            "code": "HTTPS_REQUIRED",
                            "message": "HTTPS is required",
                            "request_id": scope.get("state", {}).get("request_id", ""),
                        }
                    },
                )
                return await response(scope, receive, send)
        await self.app(scope, receive, send)
