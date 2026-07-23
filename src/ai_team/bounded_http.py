from __future__ import annotations

from collections.abc import Mapping

import httpx


MAX_PUBLIC_RESPONSE_BYTES = 1024 * 1024


class PublicResponseTooLarge(ValueError):
    pass


async def bounded_public_get(
    client: httpx.AsyncClient,
    url: str,
    *,
    headers: Mapping[str, str],
    max_bytes: int = MAX_PUBLIC_RESPONSE_BYTES,
) -> httpx.Response:
    """Stream one public HTTP hop and retain at most ``max_bytes``.

    Redirect bodies are intentionally discarded. The caller remains responsible
    for validating each redirect target before requesting the next hop.
    """
    async with client.stream("GET", url, headers=dict(headers), follow_redirects=False) as response:
        if response.is_redirect:
            content = b""
        else:
            raw_length = response.headers.get("content-length", "").strip()
            if raw_length:
                try:
                    declared_length = int(raw_length)
                except ValueError:
                    declared_length = -1
                if declared_length > max_bytes:
                    raise PublicResponseTooLarge(
                        f"Public response exceeds the {max_bytes}-byte limit"
                    )
            chunks: list[bytes] = []
            total = 0
            async for chunk in response.aiter_bytes():
                total += len(chunk)
                if total > max_bytes:
                    raise PublicResponseTooLarge(
                        f"Public response exceeds the {max_bytes}-byte limit"
                    )
                chunks.append(chunk)
            content = b"".join(chunks)
        return httpx.Response(
            status_code=response.status_code,
            headers=response.headers,
            content=content,
            request=response.request,
            extensions=response.extensions,
        )
