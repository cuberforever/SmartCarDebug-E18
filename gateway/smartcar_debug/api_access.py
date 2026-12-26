"""Request size, origin and pairing checks shared by all gateway routes."""

from hashlib import sha256
import hmac
import json

from fastapi import HTTPException


async def bounded_body(request, maximum):
    data = bytearray()
    async for chunk in request.stream():
        if len(chunk) > maximum - len(data):
            raise HTTPException(413, "上传超出限制")
        data.extend(chunk)
    return bytes(data)


async def read_command(request, maximum=32 * 1024, *, optional=False):
    raw = await bounded_body(request, maximum)
    if optional and not raw:
        return {}
    try:
        data = json.loads(raw)
        if not isinstance(data, dict):
            raise ValueError("请求不是对象")
        return data
    except (ValueError, RecursionError) as exc:
        raise HTTPException(422, "请求格式无效") from exc


def _same_origin(request):
    origin = request.headers.get("origin")
    if origin and origin != f"{request.url.scheme}://{request.headers.get('host')}":
        raise HTTPException(403, "请求来源与网关不同")


def require_direct(request, *, navigation=False):
    """Apply after the peer/Host and Origin checks for local operator routes."""
    if any(name in {"authorization", "forwarded", "x-real-ip", "via"} or name.startswith("x-forwarded-")
           for name in request.headers):
        raise HTTPException(403, "仅允许从网关本机直接访问")
    site = request.headers.get("sec-fetch-site", "same-origin")
    if site != "same-origin" and not (navigation and site == "none"):
        raise HTTPException(403, "仅允许本机同源操作")


class GatewayAccess:
    def __init__(self, settings):
        self.settings = settings

    def principal(self, request):
        settings = self.settings
        token = request.headers.get("authorization", "")
        if settings.mode != "edge" or request.url.scheme != "https" or not token.startswith("Bearer "):
            return None
        if len(token) > 263:
            return None
        fingerprint = sha256(token[7:].encode()).hexdigest()
        return next((name for name, expected in settings.pairing.items()
                     if hmac.compare_digest(fingerprint, expected)), None)

    @staticmethod
    def require_local(request):
        peer = request.client.host if request.client else ""
        host = request.url.hostname
        local_peer = peer in {"127.0.0.1", "::1", "testclient"}
        local_host = host in {"127.0.0.1", "::1", "localhost"} or (peer == "testclient" and host == "testserver")
        if not local_peer or not local_host:
            raise HTTPException(403, "当前连接只允许查看")
        _same_origin(request)

    def require_edit(self, request):
        if caller := self.principal(request):
            _same_origin(request)
            return caller
        self.require_local(request)
        return "local"
