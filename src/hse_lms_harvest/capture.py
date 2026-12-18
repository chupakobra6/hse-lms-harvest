from __future__ import annotations

import argparse
import asyncio
import re
import time
from contextlib import suppress
from pathlib import Path
from typing import NotRequired, TypedDict
from urllib.parse import parse_qs, urljoin, urlparse

from playwright.async_api import BrowserContext, Page
from playwright.async_api import Error as PlaywrightError

from .classify import classify_link, is_ignored_capture_url, looks_like_course_link
from .coverage import capture_contract
from .debug import DiagnosticRecorder, RunLogger, ScreenshotPolicy, safe_error, save_screenshot
from .downloads import assessment_download_label, download_files, page_download_links
from .file_cache import FileCache
from .gradebook import GRADEBOOK_SNAPSHOT_SCRIPT, course_gradebook_url
from .manifest import page_content_fingerprint, response_metadata
from .model import Button, Link, PageCapture
from .netology import (
    is_expected_final_page,
    is_netology_url,
    open_assignment_for_reading,
    prepare_page,
)
from .privacy import has_sensitive_query, redact_url, strip_fragment
from .text import normalize_line, split_visible_text

EXPAND_TEXTS = (
    "Показать ещё",
    "Показать еще",
    "Развернуть",
    "Раскрыть",
    "Expand all",
    "Show more",
)
COMPLETION_TOGGLE_TEXTS = (
    "Отметить как выполненное",
    "Отметить как выполнено",
    "Mark as done",
)
SUBMISSION_FORM_TEXTS = (
    "Добавить ответ на задание",
    "Добавить ответ",
    "Add submission",
)
STATE_CHANGING_PATHS = {
    "/login/logout.php",
    "/mod/forum/subscribe.php",
    "/mod/forum/unsubscribe.php",
}
GLOSSARY_FILTER_QUERY_KEYS = {"hook", "mode", "sortkey", "sortorder"}
NETWORK_DISCONNECT_MARKERS = (
    "net::ERR_INTERNET_DISCONNECTED",
    "net::ERR_NETWORK_IO_SUSPENDED",
    "net::ERR_NETWORK_CHANGED",
    "net::ERR_CONNECTION_CLOSED",
    "net::ERR_CONNECTION_RESET",
)

PAGE_SNAPSHOT_SCRIPT = """
([forumIndex, startYear]) => {
  const isVisible = (element) => {
    const style = window.getComputedStyle(element);
    if (style.visibility === 'hidden' || style.display === 'none') return false;
    const rect = element.getBoundingClientRect();
    return rect.width > 0 && rect.height > 0;
  };
  const clean = (value) => (value || '').replace(/\\s+/g, ' ').trim();
  const heading =
    clean(document.querySelector('h1')?.innerText) ||
    clean(document.querySelector('[role="heading"]')?.innerText) ||
    clean(document.title);
  const root = document.body || document.documentElement;
  const forumRowSelector = '#region-main [data-region="discussion-list-item"]';

  const rows = forumIndex ? [...document.querySelectorAll(forumRowSelector)].filter(isVisible) : [];
  const archived = new Set();
  if (forumIndex && startYear) {
    const cutoff = Date.parse(startYear + '-09-01T00:00:00+03:00') / 1000;
    for (const row of rows) {
      const topics = [...row.querySelectorAll('a[href]')]
        .filter(a => a.pathname === '/mod/forum/discuss.php' && isVisible(a));
      const ids = new Set(topics.map(a => new URL(a.href).searchParams.get('d')));
      const [id] = ids;
      if (ids.size !== 1 || !/^[0-9]+$/.test(id)) continue;
      if (!topics.some(a => a.origin === location.origin && a.search === '?d=' + id)) continue;
      const timestamp = kind => {
        const times = row.querySelectorAll('time#time-' + kind + '-' + id);
        const value = times.length === 1 && times[0].dataset.timestamp;
        return /^[1-9][0-9]{9}$/.test(value) ? Number(value) : NaN;
      };
      const created = timestamp('created');
      const modified = timestamp('modified');
      if (created <= modified && modified < cutoff) archived.add(row);
    }
  }
  const inScope = element => !archived.size || !archived.has(element.closest(forumRowSelector));
  const linkElements = Array.from(document.querySelectorAll('a[href]')).filter((link) =>
    isVisible(link) && inScope(link) && (!forumIndex || link.pathname !== '/mod/forum/discuss.php'
      || link.closest(forumRowSelector)));
  const links = linkElements.map((element) => ({
    text: clean(element.innerText || element.textContent || element.getAttribute('aria-label')),
    href: element.href,
    courseIndex: !!element.closest('#course-index, #theme_boost-drawers-courseindex, .courseindex')
      && !element.closest('#region-main'),
    title: clean(element.getAttribute('title')),
    role: clean(element.getAttribute('role')),
  }));

  const textWalker = root
    ? document.createTreeWalker(root, NodeFilter.SHOW_TEXT, {
    acceptNode: (node) => {
      const parent = node.parentElement;
      if (!parent || !isVisible(parent) || !inScope(parent)) return NodeFilter.FILTER_REJECT;
      if (!node.nodeValue || !node.nodeValue.trim()) return NodeFilter.FILTER_REJECT;
      return NodeFilter.FILTER_ACCEPT;
    },
      })
    : null;
  const chunks = [];
  let current;
  while (textWalker && (current = textWalker.nextNode())) {
    const parentLink = current.parentElement?.closest('a[href]');
    const linkIndex = parentLink ? linkElements.indexOf(parentLink) : -1;
    if (linkIndex >= 0) {
      chunks.push(`⟦HSE_LMS_LINK_${linkIndex}_START⟧${current.nodeValue}⟦HSE_LMS_LINK_${linkIndex}_END⟧`);
    } else {
      chunks.push(current.nodeValue);
    }
  }

  const iconLinks = links
    .map((link, index) => ({...link, index}))
    .filter((link) => !link.text && link.title)
    .map((link) => `⟦HSE_LMS_LINK_${link.index}⟧`);

  const buttons = Array.from(document.querySelectorAll('button, input[type="button"], input[type="submit"], a[role="button"]'))
    .filter(element => isVisible(element) && inScope(element))
    .map((element) => ({
      text: clean(element.innerText || element.value || element.getAttribute('aria-label') || element.getAttribute('title')),
      type: clean(element.getAttribute('type')),
      disabled: Boolean(element.disabled || element.getAttribute('aria-disabled') === 'true'),
      action: element.href || element.formAction || '',
    }));

  const forumRows = rows.length - archived.size;
  return {title: document.title, heading, text: chunks.concat(iconLinks).join('\\n'), links, buttons, forumRows, archivedRows: archived.size};
}
"""

INLINE_LINK_RANGE_RE = re.compile(
    r"⟦HSE_LMS_LINK_(?P<index>\d+)_START⟧(?P<label>.*?)⟦HSE_LMS_LINK_(?P=index)_END⟧",
    flags=re.DOTALL,
)
INLINE_LINK_TOKEN_RE = re.compile(r"⟦HSE_LMS_LINK_(?P<index>\d+)⟧")
SECTION_LINK_LINE_RE = re.compile(r"^\[.*\]\((https?://[^\s)]+/course/section\.php\?id=[0-9]+)\)$")
SECTION_RESTRICTION_LABELS = {
    "Не доступен",
    "Недоступен",
    "Not available",
    "Доступно с",
    "Available from",
}
EMPTY_FORUM_LABELS = {
    "There are no discussion topics yet in this forum.",
    "В этом форуме пока нет тем для обсуждения.",
    "На этом форуме пока нет тем для обсуждения.",
}

EXPAND_SCRIPT = """
(texts) => {
  const wanted = texts.map((value) => value.toLowerCase());
  const clean = (value) => (value || '').replace(/\\s+/g, ' ').trim();
  const candidates = Array.from(document.querySelectorAll('button, a, [role="button"]'));
  let clicked = 0;
  for (const element of candidates) {
    const text = clean(element.innerText || element.textContent || element.getAttribute('aria-label') || element.getAttribute('title'));
    const lowerText = text.toLowerCase();
    if (!text || !wanted.some((needle) => lowerText.includes(needle))) continue;
    if (element.disabled || element.getAttribute('aria-disabled') === 'true') continue;
    element.click();
    clicked += 1;
  }
  return clicked;
}
"""

CLICK_COMPLETION_SCRIPT = """
(texts) => {
  const wanted = texts.map((value) => value.toLowerCase());
  const clean = (value) => (value || '').replace(/\\s+/g, ' ').trim();
  const candidates = Array.from(document.querySelectorAll('button, a, input[type="button"], input[type="submit"]'));
  let clicked = 0;
  for (const element of candidates) {
    const text = clean(element.innerText || element.value || element.getAttribute('aria-label') || element.getAttribute('title'));
    const lowerText = text.toLowerCase();
    if (!text || !wanted.some((needle) => lowerText.includes(needle))) continue;
    if (element.disabled || element.getAttribute('aria-disabled') === 'true') continue;
    element.click();
    clicked += 1;
  }
  return clicked;
}
"""

OPEN_SUBMISSION_FORM_SCRIPT = """
(texts) => {
  const wanted = texts.map((value) => value.toLowerCase());
  const clean = (value) => (value || '').replace(/\\s+/g, ' ').trim();
  const blocked = ['edit submission', 'редактировать ответ'];
  const candidates = Array.from(document.querySelectorAll('a[href], button, input[type="button"], input[type="submit"]'));
  for (const element of candidates) {
    const text = clean(element.innerText || element.value || element.getAttribute('aria-label') || element.getAttribute('title'));
    const lowerText = text.toLowerCase();
    if (!text || !wanted.some((needle) => lowerText.includes(needle))) continue;
    if (blocked.some((needle) => lowerText.includes(needle))) continue;
    if (element.disabled || element.getAttribute('aria-disabled') === 'true') continue;
    element.click();
    return {clicked: true, text, href: element.href || element.formAction || ''};
  }
  return {clicked: false};
}
"""


class SnapshotLink(TypedDict):
    href: str
    text: str
    title: NotRequired[str]
    role: NotRequired[str]
    courseIndex: NotRequired[bool]


class SnapshotButton(TypedDict):
    text: str
    type: str
    disabled: bool
    action: str


class PageSnapshot(TypedDict):
    title: str
    heading: str
    text: str
    links: list[SnapshotLink]
    buttons: list[SnapshotButton]
    forumRows: NotRequired[int]
    archivedRows: NotRequired[int]


async def capture_page(
    context: BrowserContext,
    page: Page,
    url: str,
    index: int,
    args: argparse.Namespace,
    files_dir: Path,
    debug_dir: Path,
    logger: RunLogger,
    downloaded_urls: set[str],
    screenshots: ScreenshotPolicy,
    file_cache: FileCache | None,
    diagnostics: DiagnosticRecorder,
    download_lock: asyncio.Lock | None = None,
) -> PageCapture:
    started = time.monotonic()
    phases: dict[str, float] = {}
    capture = PageCapture(
        index=index,
        url=url,
        final_url=url,
        title="",
        heading="",
        text_lines=[],
    )

    diagnostic_start = len(diagnostics.errors)
    capture.capture_contract = capture_contract(args)
    try:
        response = await page.goto(url, wait_until="domcontentloaded", timeout=30_000)
        if response is not None:
            capture.source_metadata = response_metadata(response.headers)
            if not response.ok:
                capture.errors.append(f"navigation: HTTP {response.status}")
                await diagnostics.error(
                    "page_http_error",
                    "Page returned an unsuccessful HTTP status",
                    page_index=index,
                    url=url,
                    details={"status": response.status},
                )
    except PlaywrightError as exc:
        capture.errors.append(f"navigation: {safe_error(exc)}")
        logger.log(f"navigation warning for {redact_url(url)}: {safe_error(exc)}")
        await diagnostics.error(
            "page_navigation_failed",
            "Page navigation failed",
            page=page,
            page_index=index,
            url=url,
            exc=exc,
        )
    # A failed navigation can leave the preceding worker document in the tab.
    # Never extract it, click its controls or schedule its links for this URL.
    if capture.errors:
        return capture
    phases["navigation_ms"] = round((time.monotonic() - started) * 1000)
    if urlparse(url).path == "/course/section.php" and strip_fragment(page.url) != strip_fragment(
        url
    ):
        capture.errors.append("navigation: requested Moodle section did not open")
        await diagnostics.error(
            "moodle_section_redirect",
            "Requested Moodle section did not open",
            page_index=index,
            url=url,
        )
        return capture

    is_gradebook = getattr(args, "course_gradebook", False) and url == course_gradebook_url(
        args.url
    )
    is_forum_index = url == args.url and urlparse(url).path == "/mod/forum/view.php"
    network_idle_timeout_ms = network_idle_timeout_for_url(url, args)
    if network_idle_timeout_ms > 0:
        try:
            await page.wait_for_load_state("networkidle", timeout=network_idle_timeout_ms)
        except PlaywrightError as exc:
            logger.log(f"network idle wait skipped for {redact_url(url)}")
            diagnostics.warning(
                "network_idle_timeout",
                "Network idle wait timed out and was skipped",
                page_index=index,
                url=url,
                details={
                    "timeout_ms": network_idle_timeout_ms,
                    "exception": safe_error(exc),
                },
            )

    try:
        await prepare_page(page, url)
    except PlaywrightError as exc:
        capture.errors.append(f"netology readiness: {safe_error(exc)}")
        await diagnostics.error(
            "netology_page_not_ready",
            "Netology course view did not finish loading",
            page=page,
            page_index=index,
            url=url,
            exc=exc,
        )
    if (
        getattr(args, "open_netology_assignments", False)
        and is_netology_url(url)
        and is_expected_final_page(url, page.url)
    ):
        try:
            if await open_assignment_for_reading(page, url):
                logger.log(f"Netology assignment opened for reading: {redact_url(url)}")
        except PlaywrightError as exc:
            capture.errors.append(f"netology assignment opening: {safe_error(exc)}")
            await diagnostics.error(
                "netology_assignment_open_failed",
                "Netology assignment could not be opened for reading",
                page=page,
                page_index=index,
                url=url,
                exc=exc,
            )
    if not is_gradebook:
        await expand_read_only_controls(page, network_idle_timeout_ms, logger, diagnostics, index)
        if args.visit_action_pages:
            await open_submission_form_for_reading(
                page, logger, network_idle_timeout_ms, diagnostics, index
            )
            await expand_read_only_controls(
                page, network_idle_timeout_ms, logger, diagnostics, index
            )
        if args.allow_state_changes:
            await click_completion_toggles(page, logger, diagnostics, index)
    await wait_for_body(page)
    await save_screenshot(page, debug_dir, f"page-{index:04d}", logger, screenshots, kind="page")
    phases["readiness_ms"] = round((time.monotonic() - started) * 1000) - phases["navigation_ms"]

    data: PageSnapshot | None
    try:
        if is_gradebook:
            data = await page.evaluate(GRADEBOOK_SNAPSHOT_SCRIPT)
        else:
            year = getattr(args, "forum_year", None)
            data = await page.evaluate(PAGE_SNAPSHOT_SCRIPT, [is_forum_index, year and year[:4]])
            if data is None:
                raise PlaywrightError("Page snapshot returned no data")
    except PlaywrightError as exc:
        capture.errors.append(f"snapshot: {safe_error(exc)}")
        logger.log(f"snapshot warning for {redact_url(url)}: {safe_error(exc)}")
        await diagnostics.error(
            "page_snapshot_failed",
            "Page snapshot extraction failed",
            page=page,
            page_index=index,
            url=url,
            exc=exc,
        )
        data = {"title": await page.title(), "heading": "", "text": "", "links": [], "buttons": []}

    if data is None or (
        is_gradebook and (strip_fragment(page.url) != url or not data["text"].strip())
    ):
        capture.errors.append("snapshot: personal Moodle grade table did not open")
        await diagnostics.error(
            "moodle_gradebook_unverified",
            "The exact course's personal grade table did not open",
            page=page,
            page_index=index,
            url=url,
        )
        data = {"title": await page.title(), "heading": "", "text": "", "links": [], "buttons": []}

    if is_netology_url(url) and data.get("title") == "Нетология — образовательная платформа":
        capture.errors.append("snapshot: Netology view remained an unloaded shell")
        await diagnostics.error(
            "netology_empty_shell",
            "Netology view remained an unloaded shell",
            page=page,
            page_index=index,
            url=url,
        )

    final_url = page.url
    capture.final_url = redact_url(final_url) if has_sensitive_query(final_url) else final_url
    if strip_fragment(final_url) != strip_fragment(url):
        # Initial HTML validators cannot validate a different page opened by a control.
        capture.source_metadata = {}
    if any(part in urlparse(final_url).path.lower() for part in ("/login", "/auth/", "/sso")):
        capture.errors.append("navigation: login page instead of requested content")
        await diagnostics.error(
            "page_requires_login", "Capture reached a login page", page_index=index, url=url
        )
    capture.title = data.get("title") or await page.title()
    capture.heading = data.get("heading") or capture.title
    raw_links = data.get("links") or []
    linked_text = restore_inline_link_markdown(data.get("text") or "", raw_links, final_url)
    capture.text_lines = split_visible_text(linked_text)
    capture.links = build_links(raw_links, final_url, assignments_only=args.assignments_only)
    capture.buttons = build_buttons(data.get("buttons") or [])
    if is_forum_index:
        discussion_count = sum(should_queue_link(link, url, args) for link in capture.links)
        rows = data.get("forumRows", 0)
        forum_ready = discussion_count == rows and (
            rows > 0
            or data.get("archivedRows", 0) > 0
            or bool(EMPTY_FORUM_LABELS.intersection(capture.text_lines))
        )
        if strip_fragment(final_url) != url or not forum_ready:
            capture.errors.append("snapshot: Moodle forum list did not finish loading")
            await diagnostics.error(
                "moodle_forum_unverified",
                "The exact forum did not show all visible discussion rows or an explicit empty state",
                page=page,
                page_index=index,
                url=url,
                details={"visible_rows": rows, "discussion_links": discussion_count},
            )
    capture.content_fingerprint = page_content_fingerprint(capture)
    phases["snapshot_ms"] = round((time.monotonic() - started) * 1000) - sum(phases.values())

    if args.download_files and not is_gradebook:

        async def save_files() -> list[str]:
            return await download_files(
                context,
                files_dir,
                page_download_links(capture, assignments_only=args.assignments_only),
                args.url,
                logger,
                downloaded_urls,
                args.download_media,
                args.skip_lms_file_server,
                args.max_file_mb,
                args.download_concurrency,
                args.file_head_timeout_ms,
                args.file_download_timeout_ms,
                args.trust_file_cache,
                file_cache,
                diagnostics,
                validation_page=page if getattr(args, "smart_lms_incremental", False) else None,
            )

        if download_lock is None:
            capture.downloaded_files = await save_files()
        else:
            async with download_lock:
                capture.downloaded_files = await save_files()

    for error in diagnostics.errors[diagnostic_start:]:
        if error.get("page_index") != index:
            continue
        if error.get("code") not in {
            "file_download_failed",
            "file_download_http_error",
            "file_download_html",
        }:
            capture.errors.append(f"capture: {error['code']}")
    phases["files_ms"] = round((time.monotonic() - started) * 1000) - sum(phases.values())
    diagnostics.event(
        "info",
        "page_timing",
        "Page capture stage timings",
        page_index=index,
        url=url,
        details=phases,
    )
    return capture


def restore_inline_link_markdown(text: str, raw_links: list[SnapshotLink], base_url: str) -> str:
    def markdown_link(index: int, label: str = "") -> str:
        if index >= len(raw_links):
            return label

        raw = raw_links[index]
        href = strip_fragment(urljoin(base_url, raw.get("href") or ""))
        if not href:
            return label
        if is_ignored_capture_url(href):
            return ""

        label = label or normalize_line(raw.get("text") or raw.get("title") or href)
        kind = classify_link(label, href)
        stored_href = redact_url(href) if kind == "unsafe" or has_sensitive_query(href) else href
        return f"[{escape_markdown_link_label(label)}]({stored_href})"

    def replace_range(match: re.Match[str]) -> str:
        label = normalize_line(match.group("label").replace("\n", " "))
        return markdown_link(int(match.group("index")), label)

    def replace_token(match: re.Match[str]) -> str:
        return markdown_link(int(match.group("index")))

    return INLINE_LINK_TOKEN_RE.sub(replace_token, INLINE_LINK_RANGE_RE.sub(replace_range, text))


def network_idle_timeout_for_url(url: str, args: argparse.Namespace) -> int:
    if args.network_idle_timeout_ms > 0:
        return args.network_idle_timeout_ms
    if urlparse(url).path == "/course/view.php":
        return max(0, args.course_network_idle_timeout_ms)
    return 0


def escape_markdown_link_label(value: str) -> str:
    return value.replace("\\", "\\\\").replace("[", "\\[").replace("]", "\\]")


async def expand_read_only_controls(
    page: Page,
    network_idle_timeout_ms: int,
    logger: RunLogger,
    diagnostics: DiagnosticRecorder,
    page_index: int,
) -> None:
    for _ in range(3):
        try:
            clicked = await page.evaluate(EXPAND_SCRIPT, list(EXPAND_TEXTS))
        except PlaywrightError as exc:
            message = safe_error(exc)
            if is_navigation_churn(message):
                logger.log("read-only expand retried after page navigation")
                await wait_for_optional_page_settle(page, network_idle_timeout_ms)
                continue
            logger.log(f"read-only expand attempt failed: {safe_error(exc)}")
            await diagnostics.error(
                "expand_read_only_failed",
                "Read-only control expansion failed",
                page=page,
                page_index=page_index,
                exc=exc,
            )
            return
        if not clicked:
            return
        await wait_for_optional_network_idle(page, network_idle_timeout_ms)


async def click_completion_toggles(
    page: Page, logger: RunLogger, diagnostics: DiagnosticRecorder, page_index: int
) -> None:
    try:
        clicked = await page.evaluate(CLICK_COMPLETION_SCRIPT, list(COMPLETION_TOGGLE_TEXTS))
    except PlaywrightError as exc:
        logger.log(f"completion toggle attempt failed: {safe_error(exc)}")
        await diagnostics.error(
            "completion_toggle_failed",
            "Completion toggle click attempt failed",
            page=page,
            page_index=page_index,
            exc=exc,
        )
        return
    if clicked:
        logger.log(f"clicked completion toggles: {clicked}")
        diagnostics.event(
            "info",
            "completion_toggle_clicked",
            "Clicked completion toggles",
            page_index=page_index,
            url=page.url,
            details={"clicked": clicked},
        )
        with suppress(PlaywrightError):
            await page.wait_for_load_state("networkidle", timeout=2_000)


async def open_submission_form_for_reading(
    page: Page,
    logger: RunLogger,
    network_idle_timeout_ms: int,
    diagnostics: DiagnosticRecorder,
    page_index: int,
) -> None:
    try:
        result = await page.evaluate(OPEN_SUBMISSION_FORM_SCRIPT, list(SUBMISSION_FORM_TEXTS))
    except PlaywrightError as exc:
        logger.log(f"submission form open attempt failed: {safe_error(exc)}")
        await diagnostics.error(
            "submission_form_open_failed",
            "Submission form open attempt failed",
            page=page,
            page_index=page_index,
            exc=exc,
        )
        return

    if not result or not result.get("clicked"):
        return

    target = result.get("href") or page.url
    logger.log(f"opened submission form for reading: {result.get('text')} -> {redact_url(target)}")
    diagnostics.event(
        "info",
        "submission_form_opened",
        "Opened submission form for read-only capture",
        page_index=page_index,
        url=target,
        details={"text": result.get("text")},
    )
    await wait_for_optional_page_settle(page, network_idle_timeout_ms)


async def wait_for_optional_network_idle(page: Page, timeout_ms: int) -> None:
    if timeout_ms <= 0:
        return
    with suppress(PlaywrightError):
        await page.wait_for_load_state("networkidle", timeout=timeout_ms)


async def wait_for_body(page: Page) -> None:
    with suppress(PlaywrightError):
        await page.wait_for_selector("body", state="attached", timeout=1_000)


async def wait_for_optional_page_settle(page: Page, timeout_ms: int) -> None:
    timeout = max(timeout_ms, 1_000)
    with suppress(PlaywrightError):
        await page.wait_for_load_state("domcontentloaded", timeout=timeout)
    await wait_for_optional_network_idle(page, timeout_ms)


def is_navigation_churn(message: str) -> bool:
    lower = message.lower()
    return (
        "execution context was destroyed" in lower or "most likely because of a navigation" in lower
    )


def is_network_disconnect_error(message: str) -> bool:
    lower = message.lower()
    return any(marker.lower() in lower for marker in NETWORK_DISCONNECT_MARKERS)


def capture_has_network_disconnect(capture: PageCapture) -> bool:
    return any(is_network_disconnect_error(error) for error in capture.errors)


def build_links(
    raw_links: list[SnapshotLink], base_url: str, *, assignments_only: bool = False
) -> list[Link]:
    result: list[Link] = []
    detail = assignments_only and urlparse(base_url).path.startswith("/mod/")
    seen: dict[str, int] = {}
    for raw in raw_links:
        href = strip_fragment(urljoin(base_url, raw.get("href") or ""))
        text = normalize_line(raw.get("text") or raw.get("title") or href)
        if not href:
            continue
        if is_ignored_capture_url(href):
            continue
        if href in seen:
            index = seen[href]
            # A real attachment in the body takes precedence over a sidebar
            # copy even when the sidebar was first in document order.
            if result[index].kind == "course-index-file" and not raw.get("courseIndex"):
                result[index] = Link(
                    text=text, url=result[index].url, kind=classify_link(text, href)
                )
            if is_netology_url(href) and result[index].text in {"Доступа пока нет", "Доступ с"}:
                result[index] = Link(
                    text=text, url=result[index].url, kind=classify_link(text, href)
                )
            continue
        seen[href] = len(result)
        kind = classify_link(text, href)
        stored_href = redact_url(href) if kind == "unsafe" or has_sensitive_query(href) else href
        if (
            detail
            and raw.get("courseIndex")
            and kind in {"file", "maybe-file"}
            and not assessment_download_label(text)
        ):
            kind = "course-index-file"
        result.append(Link(text=text, url=stored_href, kind=kind))
    return result


def build_buttons(raw_buttons: list[SnapshotButton]) -> list[Button]:
    result: list[Button] = []
    seen: set[tuple[str, str]] = set()
    for raw in raw_buttons:
        text = normalize_line(raw.get("text") or "")
        if not text:
            continue
        action = raw.get("action") or ""
        stored_action = redact_url(action) if action and has_sensitive_query(action) else action
        key = (text, stored_action)
        if key in seen:
            continue
        seen.add(key)
        result.append(
            Button(
                text=text,
                kind=raw.get("type") or "",
                disabled=bool(raw.get("disabled")),
                action_url=stored_action,
            )
        )
    return result


def unavailable_moodle_sections(page: PageCapture) -> set[str]:
    unavailable = set()
    for index, line in enumerate(page.text_lines):
        link = SECTION_LINK_LINE_RE.fullmatch(line)
        if not link:
            continue
        nearby = page.text_lines[index + 1 : index + 3]
        # A visible restriction plus the navigation button pointing away from
        # the section identifies Moodle's disabled outline entry, not a failed GET.
        if any(line in SECTION_RESTRICTION_LABELS for line in nearby) and any(
            line.startswith(("[Перейти в секцию ", "[Go to section "))
            and not line.endswith(f"({link[1]})")
            for line in nearby
        ):
            unavailable.add(link[1])
    return unavailable


def should_queue_link(link: Link, start_url: str, args: argparse.Namespace) -> bool:
    if "[REDACTED]" in link.url:
        return False
    if has_sensitive_query(link.url):
        return False

    parsed = urlparse(link.url)
    query = parse_qs(parsed.query)
    if parsed.path in STATE_CHANGING_PATHS:
        return False
    if is_ignored_capture_url(link.url):
        return False
    if parsed.path == "/mod/glossary/view.php" and GLOSSARY_FILTER_QUERY_KEYS.intersection(query):
        return False

    start = urlparse(start_url)
    if start.path == "/mod/forum/view.php":
        return (
            parsed.netloc == start.netloc
            and parsed.path == "/mod/forum/discuss.php"
            and re.fullmatch(r"d=[0-9]+", parsed.query) is not None
        )
    if args.course_title and urlparse(link.url).path == "/my/courses.php":
        return False
    if link.kind == "unsafe":
        return False
    if link.kind in {"file", "course-index-file"}:
        return False
    if link.kind == "action" and not args.visit_action_pages:
        return False

    if start.path == "/course/view.php":
        if parsed.path == "/my/courses.php":
            return False
        if parsed.path == "/course/view.php":
            start_id = parse_qs(start.query).get("id")
            link_id = parse_qs(parsed.query).get("id")
            if start_id != link_id:
                return False

    if parsed.netloc != start.netloc:
        return args.include_external and link.kind == "page"
    if is_netology_url(start_url):
        if getattr(args, "assignments_only", False):
            if link.text.startswith(("Доступа пока нет", "Доступ с")):
                return False
            if parsed.path.endswith(("/execution", "/execution/tasks")):
                return looks_like_course_link(link.url, start_url)
            if "/lesson_items/" not in parsed.path or not any(
                marker in link.text.casefold()
                for marker in ("задание", "практическая работа", "лабораторная работа")
            ):
                return False
        return link.kind == "page" and looks_like_course_link(link.url, start_url)
    if parsed.path == "/course/section.php":
        return link.kind == "page" and re.fullmatch(r"id=[0-9]+", parsed.query) is not None
    if getattr(args, "assignments_only", False):
        if parsed.path == "/mod/assign/view.php" and any(
            action != "view" for action in query.get("action", [])
        ):
            return False
        if parsed.path not in {
            "/mod/assign/view.php",
            "/mod/quiz/view.php",
            "/mod/forum/view.php",
            "/mod/forum/discuss.php",
        }:
            return False
    return looks_like_course_link(link.url, start_url)
