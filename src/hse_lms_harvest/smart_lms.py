"""Plan bounded detail refreshes from the course index requested by Moodle itself."""

from __future__ import annotations

import asyncio
import json
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from hashlib import sha256
from urllib.parse import parse_qs, urlparse
from zoneinfo import ZoneInfo

from playwright.async_api import Error as PlaywrightError
from playwright.async_api import Page, Response

from .debug import DiagnosticRecorder
from .gradebook import COURSE_URL
from .model import PageCapture
from .privacy import strip_fragment

MAX_AGE_DAYS = 3
STATIC_MODULES = {"page", "url", "resource", "label", "subsection"}
MONTHS = [
    "января",
    "февраля",
    "марта",
    "апреля",
    "мая",
    "июня",
    "июля",
    "августа",
    "сентября",
    "октября",
    "ноября",
    "декабря",
]


def _has_near_date(page: PageCapture, now: datetime) -> bool:
    now = now.astimezone(ZoneInfo("Europe/Moscow"))
    text = "\n".join(
        [
            page.title,
            page.heading,
            *page.text_lines,
            *(link.text for link in page.links),
            *(button.text for button in page.buttons),
        ]
    ).casefold()
    if re.search(r"дедлайн|срок сдачи|deadline|due date|сдать до", text):
        return True
    # Cover the current week and the next refresh window, even across a year boundary.
    for offset in range(-7, 8):
        day = now + timedelta(days=offset)
        if re.search(
            rf"(?<!\d)(?:0?{day.day}(?:[./-]0?{day.month}|\s+{MONTHS[day.month - 1][:3]})"
            rf"|{day:%Y-%m-%d})(?!\d)",
            text,
        ):
            return True
    return False


def _due_at(url: str, checked: datetime) -> datetime:
    # Spread the full sweep across days. Reusing a detail never advances its clock.
    slot = int(sha256(url.encode()).hexdigest()[:8], 16) % MAX_AGE_DAYS
    days = (slot - checked.toordinal()) % MAX_AGE_DAYS or MAX_AGE_DAYS
    return checked.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=days)


@dataclass
class CourseIndex:
    stamp: str = ""
    eligible: set[str] = field(default_factory=set)

    def record(self, page: PageCapture, now: datetime) -> None:
        if (
            page.url in self.eligible
            and page.url == strip_fragment(page.final_url)
            and not page.errors
            and page.text_lines
        ):
            page.source_metadata.update(
                smart_lms_index=self.stamp, detail_checked_at=now.isoformat(timespec="seconds")
            )

    def can_defer(self, page: PageCapture, url: str, now: datetime) -> bool:
        if (
            not page.text_lines
            or url not in self.eligible
            or page.url != url
            or strip_fragment(page.final_url) != url
            or page.source_metadata.get("smart_lms_index") != self.stamp
            or any(item.startswith("ERROR ") for item in page.downloaded_files)
        ):
            return False
        raw = page.source_metadata.get("detail_checked_at", "")
        if not re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\+00:00", raw):
            return False
        checked = datetime.fromisoformat(raw)
        return checked <= now < _due_at(url, checked) and not _has_near_date(page, now)


def detail_due(page: PageCapture) -> datetime | None:
    if page.reused_from and "detail_checked_at" in page.source_metadata:
        return _due_at(page.url, datetime.fromisoformat(page.source_metadata["detail_checked_at"]))
    return None


class InvalidOutline(ValueError):
    """Fixed diagnostic reasons only; never expose response data."""


def parse_index(state: dict, url: str) -> CourseIndex:
    course, sections, modules = state["course"], state["section"], state["cm"]
    match = COURSE_URL.fullmatch(url)
    revision = re.fullmatch(r"([0-9]+)_[0-9]+", course["statekey"])
    if (
        not match
        or course["id"] != match[1]
        or not revision
        or course["editmode"] is not False
        or not sections
        or not isinstance(modules, list)
    ):
        raise InvalidOutline("unverified Moodle course")
    if course["sectionlist"] != [section["id"] for section in sections]:
        raise InvalidOutline("inconsistent Moodle section list")
    by_id = {cm["id"]: cm for cm in modules}
    by_section = {section["id"]: section for section in sections}
    if len(by_id) != len(modules) or len(by_section) != len(sections):
        raise InvalidOutline("duplicate Moodle id")
    listed = [key for section in sections for key in section["cmlist"]]
    listed_ids = set(listed)
    if len(listed_ids) != len(listed) or not listed_ids.issubset(by_id):
        raise InvalidOutline("missing or duplicate listed Moodle activity")
    # Moodle exports stealth activities in cm but not in section.cmlist.
    # An unavailable section also omits its activity list. Keep those modules
    # in the stamp, never use them as crawl targets or defer their sections.
    live_sections = set()
    for key in by_id.keys() - listed_ids:
        cm = by_id[key]
        owner = by_section.get(cm["sectionid"])
        if cm.get("stealth") is not True and not (
            owner and owner["hasrestrictions"] is True and not owner.get("sectionurl")
        ):
            raise InvalidOutline("unexplained unlisted Moodle activity")
        live_sections.add(cm["sectionid"])
    # The first part is Moodle's course cacherev; the second is session-specific.
    # Navigating the course itself expands entries in the sidebar. This cosmetic
    # state is not a change to the section content, access or activity list.
    outline = [{k: v for k, v in section.items() if k != "indexcollapsed"} for section in sections]
    digest = sha256(
        json.dumps([course["id"], revision[1], outline, modules], sort_keys=True).encode()
    ).hexdigest()
    eligible = set()
    for section in sections:
        if not isinstance(section["cmlist"], list):
            raise InvalidOutline("invalid Moodle section")
        items = [by_id[key] for key in section["cmlist"]]
        if any(cm["sectionid"] != section["id"] for cm in items):
            raise InvalidOutline("misplaced Moodle activity")
        parent = section
        seen = set()
        while True:
            if parent["id"] in seen:
                raise InvalidOutline("cyclic Moodle section")
            seen.add(parent["id"])
            if (
                parent["id"] in live_sections
                or parent["visible"] is not True
                or parent["current"] is not False
                or parent["hasrestrictions"] is not False
            ):
                break
            if not parent["parentsectionid"]:
                # Always open sections with assessments, discussions or unknown activity types.
                if all(
                    cm["module"] in STATIC_MODULES
                    and cm["uservisible"] is True
                    and cm["visible"] is True
                    and cm["hascmrestrictions"] is False
                    for cm in items
                ):
                    expected = f"https://edu.hse.ru/course/section.php?id={section['id']}"
                    if section["sectionurl"] == expected:
                        eligible.add(expected)
                for cm in items:
                    if (
                        cm["module"] in {"page", "url"}
                        and cm["uservisible"] is True
                        and cm["visible"] is True
                        and cm["hascmrestrictions"] is False
                    ):
                        expected = f"https://edu.hse.ru/mod/{cm['module']}/view.php?id={cm['id']}"
                        if cm.get("url") == expected:
                            eligible.add(expected)
                break
            parent = by_section[parent["parentsectionid"]]
    return CourseIndex(digest, eligible)


class IndexListener:
    """Observe the normal root navigation; never send extra Moodle service requests."""

    def __init__(self, page: Page):
        self.page = page
        self.response = asyncio.get_running_loop().create_future()
        page.on("response", self.receive)

    def receive(self, response: Response) -> None:
        parsed = urlparse(response.url)
        if (
            not self.response.done()
            and parsed.scheme == "https"
            and parsed.netloc == "edu.hse.ru"
            and parsed.path == "/lib/ajax/service.php"
            and parse_qs(parsed.query).get("info") == ["core_courseformat_get_state"]
        ):
            self.response.set_result(response)

    async def read(self, url: str, diagnostics: DiagnosticRecorder) -> CourseIndex:
        try:
            async with asyncio.timeout(4):
                response = await self.response
                batch = await response.json()
                if not response.ok or len(batch) != 1 or batch[0]["error"] is not False:
                    raise InvalidOutline("unverified Moodle response")
                index = parse_index(json.loads(batch[0]["data"]), url)
                diagnostics.event(
                    "info",
                    "smart_lms_index",
                    "Verified Moodle course outline",
                    details={"eligible": len(index.eligible)},
                )
                return index
        except (
            TimeoutError,
            PlaywrightError,
            KeyError,
            TypeError,
            ValueError,
            AttributeError,
        ) as exc:
            diagnostics.warning(
                "smart_lms_full_refresh",
                "No comparable course outline; reading all details",
                details={
                    "exception": type(exc).__name__,
                    **({"reason": str(exc)} if isinstance(exc, InvalidOutline) else {}),
                },
            )
            return CourseIndex()
        finally:
            self.page.remove_listener("response", self.receive)
