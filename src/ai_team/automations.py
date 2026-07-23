from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from datetime import UTC, datetime, time, timedelta
from urllib.parse import urljoin
from zoneinfo import ZoneInfo

import httpx

from .browser_capture import validate_public_url
from .bounded_http import bounded_public_get


URL_RE = re.compile(r"https?://[^\s<>)\]}\"']+", re.I)
ACTIVATE_RE = re.compile(
    r"^\s*(?:ja[, ]*)?(?:aktiver|start|enable|activate)\s*(?:automasjon|automation|watcher|job)?\s*([a-f0-9-]{6,36})?\s*[!.]?\s*$",
    re.I,
)
CANCEL_RE = re.compile(
    r"^\s*(?:avbryt|stopp|stop|cancel|disable|deaktiver)\s*(?:automasjon|automation|watcher|job)?\s*([a-f0-9-]{6,36})?\s*[!.]?\s*$",
    re.I,
)


@dataclass(frozen=True)
class AutomationDraft:
    title: str
    description: str
    task_prompt: str
    kind: str
    schedule_kind: str
    interval_minutes: int | None
    time_of_day: str | None
    timezone: str
    action_policy: str
    post_policy: str
    channel_id: str
    thread_ts: str | None
    created_by: str | None
    source_message_ts: str
    next_run_at: datetime
    metadata: dict[str, object]


@dataclass(frozen=True)
class AutomationControl:
    action: str
    automation_id: str | None = None


@dataclass(frozen=True)
class UrlObservation:
    urls: list[str]
    digest: str
    summary: str
    errors: list[str]


def parse_automation_control(text: str) -> AutomationControl | None:
    clean = _strip_slack_mentions(text)
    activate = ACTIVATE_RE.match(clean)
    if activate:
        return AutomationControl(action="activate", automation_id=_clean_id(activate.group(1)))
    cancel = CANCEL_RE.match(clean)
    if cancel:
        return AutomationControl(action="cancel", automation_id=_clean_id(cancel.group(1)))
    return None


def next_run_after(
    *,
    schedule_kind: str,
    interval_minutes: int | None,
    time_of_day: str | None,
    timezone: str,
    after: datetime | None = None,
) -> datetime:
    after_utc = _as_utc(after or datetime.now(UTC))
    if schedule_kind == "interval":
        minutes = max(1, int(interval_minutes or 60))
        return after_utc + timedelta(minutes=minutes)
    if schedule_kind == "daily":
        local_zone = ZoneInfo(timezone)
        hour, minute = _parse_time_of_day(time_of_day or "09:00")
        local_after = after_utc.astimezone(local_zone)
        candidate = datetime.combine(local_after.date(), time(hour=hour, minute=minute), tzinfo=local_zone)
        if candidate <= local_after:
            candidate += timedelta(days=1)
        return candidate.astimezone(UTC)
    raise ValueError(f"Unsupported automation schedule_kind: {schedule_kind}")


async def observe_urls(urls: list[str], *, timeout_seconds: float = 20.0) -> UrlObservation:
    safe_urls = []
    for url in urls:
        safe_urls.append(await validate_public_url(url))
    parts: list[str] = []
    errors: list[str] = []
    async with httpx.AsyncClient(timeout=timeout_seconds) as client:
        for url in safe_urls:
            try:
                response = await _get_observed_public_url(
                    client,
                    url,
                    headers={
                        "User-Agent": "AI-Team-Automation/1.0 (+https://github.com/Borge-Labs/ai-team)",
                        "Accept": "text/html,application/xhtml+xml,application/json,text/plain;q=0.9,*/*;q=0.1",
                    },
                )
                content_type = response.headers.get("content-type", "")
                body = ""
                if _looks_textual(content_type):
                    body = _normalize_observed_text(response.text)
                parts.append(
                    "\n".join(
                        [
                            f"URL: {url}",
                            f"Final URL: {response.url}",
                            f"Status: {response.status_code}",
                            f"Content-Type: {content_type}",
                            f"Body: {body[:80_000]}",
                        ]
                    )
                )
            except Exception as exc:
                errors.append(f"{url}: {type(exc).__name__}: {exc}")
                parts.append(f"URL: {url}\nError: {type(exc).__name__}: {exc}")
    observed = "\n\n---\n\n".join(parts)
    digest = hashlib.sha256(observed.encode("utf-8", errors="ignore")).hexdigest()
    summary_lines = [part[:900] for part in parts]
    summary = "\n\n".join(summary_lines)
    return UrlObservation(urls=safe_urls, digest=digest, summary=summary, errors=errors)


async def _get_observed_public_url(
    client: httpx.AsyncClient,
    url: str,
    *,
    headers: dict[str, str],
    max_redirects: int = 3,
) -> httpx.Response:
    current = await validate_public_url(url)
    for _ in range(max_redirects + 1):
        response = await bounded_public_get(client, current, headers=headers)
        if response.is_redirect and response.headers.get("location"):
            current = await validate_public_url(urljoin(current, response.headers["location"]))
            continue
        return response
    raise httpx.TooManyRedirects("Too many redirects while observing public URL")


def automation_created_text(automation_id: str, draft: AutomationDraft, *, language: str) -> str:
    short_id = automation_id[:8]
    cadence = _cadence_text(draft)
    if language.lower().startswith(("nb", "no", "nn")):
        return (
            f"Jeg har laget en foreslått automasjon `{short_id}`: *{draft.title}*\n"
            f"• Frekvens: {cadence}\n"
            f"• Policy: varsling/vurdering i Slack, ingen irreversible handlinger\n"
            f"Svar `aktiver {short_id}` i denne tråden for å starte den, eller `avbryt {short_id}` for å droppe den."
        )
    return (
        f"I created proposed automation `{short_id}`: *{draft.title}*\n"
        f"• Cadence: {cadence}\n"
        "• Policy: Slack notification/review only; no irreversible actions\n"
        f"Reply `activate {short_id}` in this thread to start it, or `cancel {short_id}` to drop it."
    )


def automation_control_text(action: str, automation: dict[str, object] | None, *, language: str) -> str:
    if language.lower().startswith(("nb", "no", "nn")):
        if not automation:
            return "Jeg fant ingen ventende automasjon i denne tråden."
        title = str(automation.get("title") or "automasjon")
        if action == "activate":
            return f"Automasjonen *{title}* er aktivert."
        return f"Automasjonen *{title}* er stoppet."
    if not automation:
        return "I could not find a pending automation in this thread."
    title = str(automation.get("title") or "automation")
    if action == "activate":
        return f"Automation *{title}* is now active."
    return f"Automation *{title}* has been stopped."


def automation_due_prompt(automation: object, observation: UrlObservation | None = None) -> str:
    metadata = getattr(automation, "metadata", {}) or {}
    urls = metadata.get("urls") if isinstance(metadata, dict) else []
    url_text = "\n".join(f"- {url}" for url in urls if isinstance(url, str))
    watched_urls_text = f"Watched URLs:\n{url_text}" if url_text else ""
    observation_text = (
        f"\n\nFresh URL observation:\n{observation.summary}\n"
        if observation and observation.summary
        else ""
    )
    return (
        f"Scheduled automation is due: {getattr(automation, 'title', '')}\n\n"
        f"Original task:\n{getattr(automation, 'task_prompt', '')}\n\n"
        f"Automation type: {getattr(automation, 'kind', 'scheduled_task')}\n"
        f"Action policy: {getattr(automation, 'action_policy', 'notify_only')}.\n"
        "Important: report in Slack only. Do not claim that you changed external systems or performed irreversible "
        "actions. If something should be done by a human/Codex/tool outside this Slack service, write the concrete "
        "recommendation or prompt.\n"
        f"{watched_urls_text}"
        f"{observation_text}"
    ).strip()


def _cadence_text(draft: AutomationDraft) -> str:
    if draft.schedule_kind == "interval":
        minutes = draft.interval_minutes or 60
        if minutes % 60 == 0:
            hours = minutes // 60
            return f"hver {hours}. time" if hours > 1 else "hver time"
        return f"hvert {minutes}. minutt"
    if draft.schedule_kind == "daily":
        return f"hver dag kl. {draft.time_of_day or '09:00'} ({draft.timezone})"
    return draft.schedule_kind


def _urls_in_text(text: str) -> list[str]:
    urls: list[str] = []
    for raw_url in URL_RE.findall(text):
        url = raw_url.rstrip(".,;:!?")
        if url not in urls:
            urls.append(url)
    return urls[:10]


def _strip_slack_mentions(text: str) -> str:
    return re.sub(r"<@[A-Z0-9]+>", "", text).strip()


def _clean_id(value: str | None) -> str | None:
    if not value:
        return None
    clean = value.strip().lower()
    return clean or None


def _parse_time_of_day(value: str) -> tuple[int, int]:
    hour_text, _, minute_text = value.partition(":")
    return min(23, max(0, int(hour_text or "9"))), min(59, max(0, int(minute_text or "0")))


def _as_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _looks_textual(content_type: str) -> bool:
    lower = content_type.lower()
    return any(marker in lower for marker in ["text/", "html", "json", "xml", "javascript"])


def _normalize_observed_text(text: str) -> str:
    without_script = re.sub(r"(?is)<(?:script|style)[^>]*>.*?</(?:script|style)>", " ", text)
    without_tags = re.sub(r"(?s)<[^>]+>", " ", without_script)
    return re.sub(r"\s+", " ", without_tags).strip()
