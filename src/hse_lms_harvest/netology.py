"""Course traversal within selected Netology modules; tasks may open for reading."""

from __future__ import annotations

import re
from urllib.parse import urlparse

from playwright.async_api import Error as PlaywrightError
from playwright.async_api import Page

MODULE_PATH = re.compile(r"^/profile/program/([^/]+)(?:/(.*))?$")
LESSON_ITEM_PATH = re.compile(r"^lessons/\d+/lesson_items/\d+$")
CATALOG_LOADED = r"""
() => {
  const expected = document.body?.innerText.match(/Модули курса\s*\((\d+)\)/u);
  if (!document.title.startsWith('Профессия ') || !expected || Number(expected[1]) < 1) return false;
  const programPath = location.pathname.replace(/\/schedule\/all$/, '');
  const cards = Array.from(document.querySelectorAll('a[href]')).filter(link => {
    const url = new URL(link.href);
    const suffix = url.pathname.slice(programPath.length);
    return url.origin === location.origin && url.pathname.startsWith(programPath)
      && /^-[a-z0-9-]+$/.test(suffix) && link.getClientRects().length > 0;
  });
  return new Set(cards.map(link => new URL(link.href).pathname)).size === Number(expected[1]);
}
"""

EXPAND_SCHEDULE_SCRIPT = """
() => {
  let clicked = 0;
  for (const title of document.querySelectorAll('[data-testid="program-lesson-title"]')) {
    const header = title.parentElement?.parentElement;
    if (!header || !String(header.className).includes('Lesson--header')) continue;
    if (String(header.className).includes('Lesson--expanded')) continue;
    if (header.parentElement?.innerText?.includes('Откроется') &&
        !header.parentElement?.querySelector('a[href*="/lesson_items/"]')) continue;
    header.click();
    clicked += 1;
  }
  return clicked;
}
"""


def is_netology_url(url: str) -> bool:
    parsed = urlparse(url)
    return parsed.scheme == "https" and parsed.hostname == "netology.ru"


def is_program_catalog(url: str) -> bool:
    parsed = urlparse(url)
    return (
        is_netology_url(url)
        and not parsed.query
        and re.fullmatch(r"/profile/program/[a-z0-9-]+/schedule/all", parsed.path) is not None
    )


def practice_tests_url(schedule_url: str) -> str | None:
    parsed = urlparse(schedule_url)
    if not is_netology_url(schedule_url) or parsed.query:
        return None
    match = MODULE_PATH.fullmatch(parsed.path)
    if match and match.group(2) == "schedule":
        return schedule_url.removesuffix("/schedule") + "/execution/tests"
    return None


def is_course_page(url: str, start_url: str) -> bool:
    """Never leave the explicitly selected program module."""
    if is_program_catalog(start_url):
        return False
    parsed, start = urlparse(url), urlparse(start_url)
    if parsed.scheme != "https" or parsed.netloc != start.netloc or parsed.query:
        return False
    target_match, start_match = (
        MODULE_PATH.fullmatch(parsed.path),
        MODULE_PATH.fullmatch(start.path),
    )
    if not target_match or not start_match or target_match.group(1) != start_match.group(1):
        return False
    suffix = target_match.group(2) or ""
    return suffix in {"schedule", "execution", "execution/tasks", "execution/tests"} or bool(
        LESSON_ITEM_PATH.fullmatch(suffix)
    )


def is_expected_final_page(requested: str, final: str) -> bool:
    """Accept only the requested module page and its known practice redirect."""
    source, target = urlparse(requested), urlparse(final)
    if target.scheme != source.scheme or target.netloc != source.netloc or target.query:
        return False
    if target.path == source.path:
        return True
    return source.path.endswith("/execution") and target.path == source.path + "/tasks"


async def prepare_page(page: Page, url: str) -> None:
    """Wait for the client-rendered view; expand schedule accordions only."""
    if not is_netology_url(url):
        return
    if not is_expected_final_page(url, page.url):
        raise PlaywrightError("Netology navigation reached an unexpected page")
    path = urlparse(url).path
    if is_program_catalog(url):
        await page.wait_for_function(CATALOG_LOADED, timeout=15_000)
    elif path.endswith("/schedule"):
        await page.locator('[data-testid="program-lesson-title"]').first.wait_for(timeout=15_000)
        await page.wait_for_function("document.title.startsWith('Расписание ')", timeout=15_000)
        await page.evaluate(EXPAND_SCHEDULE_SCRIPT)
    elif path.endswith("/execution") or path.endswith("/execution/tasks"):
        await page.wait_for_function(
            "document.title.startsWith('Практика ') && "
            "(document.body.innerText.includes('На проверке') || "
            "document.body.innerText.includes('На данном курсе нет практических заданий'))",
            timeout=15_000,
        )
    elif path.endswith("/execution/tests"):
        await page.wait_for_function(
            "document.title.startsWith('Практика ') && "
            "(document.body.innerText.includes('На данном курсе нет тестов') || "
            "Array.from(document.querySelectorAll('a[href*=\"/lesson_items/\"]')).some(link => "
            "link.origin === location.origin && link.pathname.startsWith("
            "location.pathname.replace(/execution\\/tests$/, 'lessons/')) "
            "&& link.getClientRects().length > 0))",
            timeout=15_000,
        )
    elif (match := MODULE_PATH.fullmatch(path)) and LESSON_ITEM_PATH.fullmatch(
        match.group(2) or ""
    ):
        await page.wait_for_function(
            "document.title !== 'Нетология — образовательная платформа' && "
            "document.querySelector('[id^=\"lesson-item-id-\"]') !== null",
            timeout=15_000,
        )
        if (await page.title()).startswith("Задание:"):
            await page.wait_for_function(
                "document.querySelector('[id^=\"markdown-\"]') !== null || "
                "Array.from(document.querySelectorAll('button')).some(button => "
                "button.textContent?.trim() === 'Приступить к заданию')",
                timeout=15_000,
            )
    if not is_expected_final_page(url, page.url):
        raise PlaywrightError("Netology navigation reached an unexpected page")


async def course_page_visible(page: Page) -> bool:
    if not is_netology_url(page.url) or not MODULE_PATH.fullmatch(urlparse(page.url).path):
        return False
    try:
        if is_program_catalog(page.url):
            await page.wait_for_function(CATALOG_LOADED, timeout=5_000)
            return True
        return await page.get_by_role("link", name="Основной курс").count() > 0
    except PlaywrightError:
        return False


async def open_assignment_for_reading(page: Page, url: str) -> bool:
    """Only start an explicitly selected Netology task; never touch its answer form."""
    match = MODULE_PATH.fullmatch(urlparse(url).path)
    if not match or not LESSON_ITEM_PATH.fullmatch(match.group(2) or ""):
        return False
    if not (await page.title()).startswith("Задание:"):
        return False
    button = page.get_by_role("button", name="Приступить к заданию", exact=True)
    if not await button.count():
        return False
    await button.click()
    await page.locator('[id^="markdown-"]').first.wait_for(state="visible", timeout=15_000)
    return True
