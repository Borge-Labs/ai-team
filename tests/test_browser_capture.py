from __future__ import annotations

from ai_team.browser_capture import (
    _capture_screenshot_with_fallback,
    _goto_page,
    _install_public_request_guard,
    _page_text_outline,
    _scroll_sections,
    _screenshot_page,
    _viewports,
)


class FakePage:
    def __init__(self, *, fail_states: set[str] | None = None):
        self.fail_states = fail_states or set()
        self.goto_calls = []
        self.load_state_calls = []

    async def goto(self, url, *, wait_until, timeout):
        self.goto_calls.append({"url": url, "wait_until": wait_until, "timeout": timeout})

    async def wait_for_load_state(self, state, *, timeout):
        self.load_state_calls.append({"state": state, "timeout": timeout})
        if state in self.fail_states:
            raise TimeoutError(state)


class FakeScreenshotPage:
    def __init__(self, *, failures: int):
        self.failures = failures
        self.screenshot_calls = []
        self.wait_calls = []

    async def screenshot(self, **kwargs):
        self.screenshot_calls.append(kwargs)
        if len(self.screenshot_calls) <= self.failures:
            raise TimeoutError("screenshot")
        return b"png"

    async def wait_for_timeout(self, timeout_ms):
        self.wait_calls.append(timeout_ms)

    async def evaluate(self, script):
        return None


class FakeRoutePage:
    def __init__(self):
        self.pattern = None
        self.handler = None

    async def route(self, pattern, handler):
        self.pattern = pattern
        self.handler = handler


class FakeRouteRequest:
    def __init__(self, url: str):
        self.url = url


class FakeRoute:
    def __init__(self, url: str):
        self.request = FakeRouteRequest(url)
        self.actions = []

    async def abort(self):
        self.actions.append("abort")

    async def continue_(self):
        self.actions.append("continue")


def test_scroll_sections_capture_top_middle_and_bottom_for_long_pages():
    assert _scroll_sections(page_height=3600, viewport_height=900) == [
        {"label": "top", "scroll_y": 0},
        {"label": "middle", "scroll_y": 1350},
        {"label": "bottom", "scroll_y": 2700},
    ]


def test_scroll_sections_capture_only_top_for_short_pages():
    assert _scroll_sections(page_height=950, viewport_height=900) == [{"label": "top", "scroll_y": 0}]


async def test_goto_page_uses_commit_and_treats_lifecycle_waits_as_best_effort():
    page = FakePage(fail_states={"domcontentloaded", "networkidle"})

    await _goto_page(page, "https://example.com/", timeout_ms=20_000)

    assert page.goto_calls == [{"url": "https://example.com/", "wait_until": "commit", "timeout": 20_000}]
    assert page.load_state_calls == [
        {"state": "domcontentloaded", "timeout": 10_000},
        {"state": "networkidle", "timeout": 3_000},
    ]


async def test_public_request_guard_aborts_blocked_browser_requests(monkeypatch):
    async def fake_validate_public_url(url):
        if "blocked.example" in url:
            raise ValueError("blocked")
        return url

    monkeypatch.setattr("ai_team.browser_capture.validate_public_url", fake_validate_public_url)
    page = FakeRoutePage()

    await _install_public_request_guard(page)
    allowed = FakeRoute("https://allowed.example/")
    blocked = FakeRoute("http://blocked.example/")

    await page.handler(allowed)
    await page.handler(blocked)

    assert page.pattern == "**/*"
    assert allowed.actions == ["continue"]
    assert blocked.actions == ["abort"]


async def test_screenshot_page_retries_timeout_once_with_full_page_capture():
    page = FakeScreenshotPage(failures=1)

    png = await _screenshot_page(page, timeout_ms=45_000)

    assert png == b"png"
    assert len(page.screenshot_calls) == 2
    assert all(call["timeout"] == 45_000 for call in page.screenshot_calls)
    assert all(call["full_page"] is True for call in page.screenshot_calls)
    assert all(call["scale"] == "css" for call in page.screenshot_calls)
    assert page.wait_calls == [500]


async def test_capture_screenshot_falls_back_to_top_viewport_when_full_page_times_out():
    page = FakeScreenshotPage(failures=2)

    result = await _capture_screenshot_with_fallback(page, timeout_ms=45_000)

    assert result.bytes_data == b"png"
    assert result.capture_mode == "viewport_fallback"
    assert "Full-page screenshot failed" in result.warning
    assert [call["full_page"] for call in page.screenshot_calls] == [True, True, False]
    assert page.wait_calls == [500, 350]


class FakeOutlinePage:
    def __init__(self, data):
        self._data = data
        self.evaluate_calls = []

    async def evaluate(self, script, *args):
        self.evaluate_calls.append({"script": script, "args": args})
        if isinstance(self._data, Exception):
            raise self._data
        return self._data


async def test_page_text_outline_formats_dom_text_for_grounding():
    page = FakeOutlinePage(
        {
            "headings": ["Welcome", "Pricing"],
            "nav": ["Home", "Docs"],
            "actions": ["Sign up", "Contact"],
            "bodyText": "Build faster with our platform.",
        }
    )

    outline = await _page_text_outline(page)

    assert "Headings: Welcome | Pricing" in outline
    assert "Nav: Home | Docs" in outline
    assert "Buttons/CTAs: Sign up | Contact" in outline
    assert "Body text (truncated): Build faster with our platform." in outline


async def test_page_text_outline_is_empty_when_extraction_fails():
    assert await _page_text_outline(FakeOutlinePage(RuntimeError("no dom"))) == ""
    assert await _page_text_outline(FakeOutlinePage(None)) == ""


def test_desktop_viewport_uses_retina_scale_for_legible_text():
    desktop = _viewports()[0]

    assert desktop["label"] == "desktop"
    assert desktop["device_scale_factor"] == 2
