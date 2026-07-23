from __future__ import annotations

import asyncio
import ipaddress
import socket
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlparse


@dataclass(frozen=True)
class CapturedScreenshot:
    label: str
    url: str
    final_url: str
    title: str
    width: int
    height: int
    bytes_data: bytes
    mime_type: str = "image/png"
    scroll_y: int = 0
    page_height: int = 0
    capture_mode: str = "full_page"
    warning: str = ""
    text_outline: str = ""


@dataclass(frozen=True)
class ScreenshotBytes:
    bytes_data: bytes
    capture_mode: str
    warning: str = ""


async def capture_url_screenshots(url: str, *, timeout_ms: int = 45_000) -> list[CapturedScreenshot]:
    safe_url = await validate_public_url(url)
    try:
        from playwright.async_api import async_playwright
    except ModuleNotFoundError as exc:
        raise RuntimeError(
            "Browser capture support is not installed; use the Docker browser target or install the browser extra"
        ) from exc

    screenshots: list[CapturedScreenshot] = []
    last_screenshot_error: Exception | None = None
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(
            headless=True,
            args=[
                "--no-sandbox",
                "--disable-dev-shm-usage",
                "--disable-gpu",
                "--disable-extensions",
            ],
        )
        try:
            for viewport in _viewports():
                context = await browser.new_context(
                    viewport={"width": viewport["width"], "height": viewport["height"]},
                    device_scale_factor=viewport["device_scale_factor"],
                    is_mobile=viewport["is_mobile"],
                    user_agent=viewport["user_agent"],
                    locale="en-US",
                )
                try:
                    page = await context.new_page()
                    await _install_public_request_guard(page)
                    await _goto_page(page, safe_url, timeout_ms=timeout_ms)
                    final_url = await validate_public_url(page.url)
                    await page.wait_for_timeout(500)
                    dimensions = await _page_dimensions(page)
                    title = await page.title()
                    text_outline = await _page_text_outline(page)
                    await page.evaluate("() => window.scrollTo(0, 0)")
                    await page.wait_for_timeout(350)
                    captured, capture_error = await _capture_viewport(
                        page,
                        viewport=viewport,
                        safe_url=safe_url,
                        final_url=final_url,
                        title=title,
                        dimensions=dimensions,
                        text_outline=text_outline,
                        timeout_ms=timeout_ms,
                    )
                    if capture_error is not None:
                        last_screenshot_error = capture_error
                    screenshots.extend(captured)
                finally:
                    await context.close()
        finally:
            await browser.close()
    if not screenshots and last_screenshot_error:
        raise last_screenshot_error
    return screenshots


async def _capture_screenshot_with_fallback(page: Any, *, timeout_ms: int) -> ScreenshotBytes:
    try:
        return ScreenshotBytes(bytes_data=await _screenshot_page(page, timeout_ms=timeout_ms), capture_mode="full_page")
    except Exception as full_page_exc:
        await page.evaluate("() => window.scrollTo(0, 0)")
        await page.wait_for_timeout(350)
        try:
            return ScreenshotBytes(
                bytes_data=await _screenshot_page(page, timeout_ms=timeout_ms, full_page=False),
                capture_mode="viewport_fallback",
                warning=f"Full-page screenshot failed with {type(full_page_exc).__name__}; captured top viewport instead.",
            )
        except Exception:
            raise full_page_exc


async def _screenshot_page(page: Any, *, timeout_ms: int, full_page: bool = True) -> bytes:
    screenshot_timeout_ms = min(max(timeout_ms, 5_000), 60_000)
    last_error: Exception | None = None
    for attempt in range(2):
        try:
            return await page.screenshot(
                type="png",
                full_page=full_page,
                scale="css",
                animations="disabled",
                timeout=screenshot_timeout_ms,
            )
        except Exception as exc:
            last_error = exc
            if attempt == 1:
                break
            await page.wait_for_timeout(500)
    if last_error:
        raise last_error
    raise RuntimeError("Screenshot failed without an exception")


async def _goto_page(page: Any, url: str, *, timeout_ms: int) -> None:
    await page.goto(url, wait_until="commit", timeout=timeout_ms)
    await _wait_for_load_state_best_effort(page, "domcontentloaded", timeout_ms=min(timeout_ms, 10_000))
    await _wait_for_load_state_best_effort(page, "networkidle", timeout_ms=min(max(timeout_ms // 5, 1_000), 3_000))


async def _install_public_request_guard(page: Any) -> None:
    async def guard(route: Any) -> None:
        try:
            await validate_public_url(route.request.url)
        except Exception:
            await route.abort()
            return
        await route.continue_()

    await page.route("**/*", guard)


async def _wait_for_load_state_best_effort(page: Any, state: str, *, timeout_ms: int) -> None:
    try:
        await page.wait_for_load_state(state, timeout=timeout_ms)
    except Exception:
        return


async def validate_public_url(url: str) -> str:
    parsed = urlparse(url.strip())
    if parsed.scheme not in {"http", "https"}:
        raise ValueError("Only http and https URLs can be captured")
    if not parsed.hostname:
        raise ValueError("URL is missing a hostname")
    if parsed.username or parsed.password:
        raise ValueError("URLs with embedded credentials are not allowed")
    host = parsed.hostname.lower().rstrip(".")
    if host in {"localhost", "metadata.google.internal"} or host.endswith((".localhost", ".local")):
        raise ValueError("Local or metadata hostnames are not allowed")
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    await asyncio.to_thread(_assert_public_hostname, host, port)
    return parsed.geturl()


def _assert_public_hostname(host: str, port: int) -> None:
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        addresses = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        ips = {item[4][0] for item in addresses}
    else:
        ips = {str(ip)}
    if not ips:
        raise ValueError("Hostname did not resolve")
    for raw_ip in ips:
        parsed_ip = ipaddress.ip_address(raw_ip)
        if _is_blocked_ip(parsed_ip):
            raise ValueError("Private, local or metadata IP addresses are not allowed")


def _is_blocked_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    return not ip.is_global


def _viewports() -> list[dict[str, Any]]:
    return [
        {
            "label": "desktop",
            "width": 1440,
            "height": 1000,
            "device_scale_factor": 2,
            "is_mobile": False,
            "user_agent": (
                "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
            ),
        },
        {
            "label": "mobile",
            "width": 390,
            "height": 844,
            "device_scale_factor": 2,
            "is_mobile": True,
            "user_agent": (
                "Mozilla/5.0 (iPhone; CPU iPhone OS 17_5 like Mac OS X) "
                "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.5 Mobile/15E148 Safari/604.1"
            ),
        },
    ]


async def _page_dimensions(page: Any) -> dict[str, int]:
    dimensions = await page.evaluate(
        """
        () => {
            const body = document.body || {};
            const doc = document.documentElement || {};
            const pageHeight = Math.max(
                body.scrollHeight || 0,
                body.offsetHeight || 0,
                doc.clientHeight || 0,
                doc.scrollHeight || 0,
                doc.offsetHeight || 0,
                window.innerHeight || 0
            );
            return {
                pageHeight: Math.ceil(pageHeight),
                viewportHeight: Math.ceil(window.innerHeight || doc.clientHeight || 0)
            };
        }
        """
    )
    page_height = max(1, int(dimensions.get("pageHeight") or 1))
    viewport_height = max(1, int(dimensions.get("viewportHeight") or 1))
    return {"page_height": page_height, "viewport_height": viewport_height}


def _scroll_sections(page_height: int, viewport_height: int) -> list[dict[str, int | str]]:
    max_scroll = max(0, page_height - viewport_height)
    if max_scroll <= 120:
        return [{"label": "top", "scroll_y": 0}]

    sections: list[tuple[str, int]] = [("top", 0)]
    if max_scroll > int(viewport_height * 0.7):
        sections.append(("middle", max_scroll // 2))
    sections.append(("bottom", max_scroll))

    deduped: list[dict[str, int | str]] = []
    seen: set[int] = set()
    for label, scroll_y in sections:
        if any(abs(scroll_y - existing) < 120 for existing in seen):
            continue
        seen.add(scroll_y)
        deduped.append({"label": label, "scroll_y": scroll_y})
    return deduped


async def _capture_viewport(
    page: Any,
    *,
    viewport: dict[str, Any],
    safe_url: str,
    final_url: str,
    title: str,
    dimensions: dict[str, int],
    text_outline: str,
    timeout_ms: int,
) -> tuple[list[CapturedScreenshot], Exception | None]:
    """Capture a viewport as legible viewport-height tiles for long pages.

    A long page captured as one full-page PNG is downscaled by every vision
    provider until small text is unreadable. Splitting it into top/middle/bottom
    sections keeps each image at viewport resolution, so the model can actually
    read the UI. Short pages keep the single full-page capture.
    """
    viewport_label = str(viewport["label"])
    width = int(viewport["width"])
    page_height = dimensions["page_height"]
    viewport_height = dimensions["viewport_height"]
    sections = _scroll_sections(page_height, viewport_height)

    if len(sections) <= 1:
        return await _capture_full_page(
            page,
            viewport_label=viewport_label,
            safe_url=safe_url,
            final_url=final_url,
            title=title,
            width=width,
            page_height=page_height,
            viewport_height=viewport_height,
            text_outline=text_outline,
            timeout_ms=timeout_ms,
        )

    captured: list[CapturedScreenshot] = []
    last_error: Exception | None = None
    for section in sections:
        await page.evaluate("(y) => window.scrollTo(0, y)", int(section["scroll_y"]))
        await page.wait_for_timeout(350)
        try:
            section_bytes = await _screenshot_page(page, timeout_ms=timeout_ms, full_page=False)
        except Exception as exc:
            last_error = exc
            continue
        captured.append(
            CapturedScreenshot(
                label=f"{viewport_label}-{section['label']}",
                url=safe_url,
                final_url=final_url,
                title=title,
                width=width,
                height=viewport_height,
                bytes_data=section_bytes,
                scroll_y=int(section["scroll_y"]),
                page_height=page_height,
                capture_mode="section",
                text_outline=text_outline,
            )
        )

    if captured:
        return captured, last_error

    # Sectioned capture produced nothing usable; fall back to one full-page shot.
    return await _capture_full_page(
        page,
        viewport_label=viewport_label,
        safe_url=safe_url,
        final_url=final_url,
        title=title,
        width=width,
        page_height=page_height,
        viewport_height=viewport_height,
        text_outline=text_outline,
        timeout_ms=timeout_ms,
    )


async def _capture_full_page(
    page: Any,
    *,
    viewport_label: str,
    safe_url: str,
    final_url: str,
    title: str,
    width: int,
    page_height: int,
    viewport_height: int,
    text_outline: str,
    timeout_ms: int,
) -> tuple[list[CapturedScreenshot], Exception | None]:
    try:
        result = await _capture_screenshot_with_fallback(page, timeout_ms=timeout_ms)
    except Exception as exc:
        return [], exc
    image_height = page_height if result.capture_mode == "full_page" else viewport_height
    return (
        [
            CapturedScreenshot(
                label=viewport_label,
                url=safe_url,
                final_url=final_url,
                title=title,
                width=width,
                height=image_height,
                bytes_data=result.bytes_data,
                scroll_y=0,
                page_height=page_height,
                capture_mode=result.capture_mode,
                warning=result.warning,
                text_outline=text_outline,
            )
        ],
        None,
    )


async def _page_text_outline(page: Any, *, max_chars: int = 1500) -> str:
    """Extract ground-truth DOM text so the vision model reads real copy.

    Pairing the screenshot with the page's actual headings, navigation, calls to
    action and body text stops the model from guessing wording it cannot resolve
    from a downscaled image.
    """
    try:
        data = await page.evaluate(
            """
            (maxChars) => {
                const clean = (s) => (s || "").replace(/\\s+/g, " ").trim();
                const take = (sel, limit) => Array.from(document.querySelectorAll(sel))
                    .map((el) => clean(el.innerText || el.textContent || el.getAttribute("aria-label")))
                    .filter((t) => t.length > 0)
                    .slice(0, limit);
                return {
                    headings: take("h1, h2, h3", 40),
                    nav: Array.from(new Set(take("nav a, header a", 30))),
                    actions: Array.from(new Set(take("button, a[role=button], [type=submit]", 40))),
                    bodyText: clean(document.body ? document.body.innerText : "").slice(0, maxChars),
                };
            }
            """,
            max_chars,
        )
    except Exception:
        return ""
    if not isinstance(data, dict):
        return ""
    headings = [str(item) for item in (data.get("headings") or []) if str(item).strip()]
    nav = [str(item) for item in (data.get("nav") or []) if str(item).strip()]
    actions = [str(item) for item in (data.get("actions") or []) if str(item).strip()]
    body_text = str(data.get("bodyText") or "").strip()

    lines: list[str] = []
    if headings:
        lines.append("Headings: " + " | ".join(headings))
    if nav:
        lines.append("Nav: " + " | ".join(nav))
    if actions:
        lines.append("Buttons/CTAs: " + " | ".join(actions))
    if body_text:
        lines.append("Body text (truncated): " + body_text)
    return "\n".join(lines).strip()
