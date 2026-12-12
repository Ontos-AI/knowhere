"""HTTP transport for caller-configured model endpoints."""

import httpx

from shared.services.ai.byok_validation import validate_byok_url


class ByokTransport(httpx.HTTPTransport):
    """Pin each request to the validated address and preserve its TLS hostname."""

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        validated_address: str = validate_byok_url(str(request.url))
        pinned_request: httpx.Request = httpx.Request(
            method=request.method,
            url=request.url.copy_with(host=validated_address),
            headers=request.headers,
            stream=request.stream,
            extensions={**request.extensions, "sni_hostname": request.url.raw_host.decode("ascii")},
        )
        return super().handle_request(pinned_request)
