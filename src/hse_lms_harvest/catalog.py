from __future__ import annotations

import re
from datetime import date
from urllib.parse import parse_qs, urlparse

from .manifest import page_content_fingerprint
from .model import PageCapture

_YEAR = re.compile(r"\((20\d{2})/(20\d{2})(?:\s+модули:[^)]*)?\)(?:\s*\([^)]*\))?$")
_ALL_YEAR = re.compile(r"(?<!\d)(20\d{2})/(20\d{2})(?!\d)")
_EXAM = re.compile(
    r"(?:^|\s)(20\d{2})\.(\d{2})\.(\d{2})\. Внутренний экзамен по английскому языку$"
)
_LINK = re.compile(r"^\[(.*)\]\((https?://[^\s)]+)\)$")


def catalog_year(value: str) -> str:
    if not re.fullmatch(r"20\d{2}/20\d{2}", value) or int(value[5:]) != int(value[:4]) + 1:
        raise ValueError("catalog year must be consecutive years in YYYY/YYYY format")
    return value


def course_id(url: str) -> str | None:
    parsed = urlparse(url)
    ids = parse_qs(parsed.query).get("id", [])
    return (
        ids[0]
        if parsed.hostname == "edu.hse.ru"
        and parsed.path == "/course/view.php"
        and len(ids) == 1
        and ids[0].isdigit()
        else None
    )


def dated_exam(text: str) -> date | None:
    match = _EXAM.search(text)
    if not match:
        return None
    try:
        return date(*map(int, match.groups()))
    except ValueError:
        return None


def filter_catalog(page: PageCapture, year: str) -> int:
    """Remove explicitly older course cards; preserve courses of unknown year."""
    if (
        urlparse(page.url).path != "/my/courses.php"
        or urlparse(page.final_url).path != "/my/courses.php"
    ):
        return 0
    start = int(catalog_year(year)[:4])
    old_ids = set()
    labels = [(link.url, link.text) for link in page.links]
    labels += [
        (match.group(2), match.group(1))
        for line in page.text_lines
        if (match := _LINK.fullmatch(line))
    ]
    for url, text in labels:
        years = _YEAR.findall(text)
        cid = course_id(url)
        if (
            cid
            and (exam := dated_exam(text))
            and exam < date(start, 9, 1)
            and not _ALL_YEAR.search(text)
        ):
            old_ids.add(cid)
        if cid and len(years) == 1 and len(_ALL_YEAR.findall(text)) == 1:
            first, last = map(int, years[0])
            if last == first + 1 and first < start:
                old_ids.add(cid)
    if not old_ids:
        return 0
    # A conflicting label for the same card makes its year uncertain.
    for url, text in labels:
        cid = course_id(url)
        years = _ALL_YEAR.findall(text)
        exam = dated_exam(text)
        if cid in old_ids and (
            (exam and exam >= date(start, 9, 1))
            or (years and (len(years) != 1 or int(years[0][0]) >= start))
        ):
            old_ids.discard(cid)
    titles = set()
    for line in page.text_lines:
        match = _LINK.fullmatch(line)
        if (
            match
            and course_id(match.group(2)) in old_ids
            and (_YEAR.search(match.group(1)) or dated_exam(match.group(1)))
        ):
            titles.add(match.group(1))
    actions = {"Действия для текущего курса " + title for title in titles}
    page.links = [link for link in page.links if course_id(link.url) not in old_ids]

    def lines_filtered(lines: list[str]) -> list[str]:
        result = []
        for line in lines:
            match = _LINK.fullmatch(line)
            cid = course_id(match.group(2)) if match else None
            if cid in old_ids or line in actions:
                continue
            result.append(line)
        return result

    page.text_lines = lines_filtered(page.text_lines)
    page.unique_text_lines = lines_filtered(page.unique_text_lines)
    page.buttons = [button for button in page.buttons if button.text not in actions]
    page.content_fingerprint = page_content_fingerprint(page)
    return len(old_ids)
