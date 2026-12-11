from __future__ import annotations

import re

COURSE_URL = re.compile(r"https://edu\.hse\.ru/course/view\.php\?id=(\d+)", re.ASCII)
REPORT_PATH = "/grade/report/user/index.php"


def course_gradebook_url(course_url: str) -> str | None:
    course = COURSE_URL.fullmatch(course_url)
    if course:
        return f"https://edu.hse.ru{REPORT_PATH}?id={course[1]}"
    return None


GRADEBOOK_SNAPSHOT_SCRIPT = r"""
() => {
  const table = document.querySelector('#region-main table.user-grade');
  if (!table || !table.getClientRects().length) return null;

  const clean = (text) => text.replace(/\s+/g, ' ').trim();
  const visible = (el) => el.getClientRects().length && getComputedStyle(el).visibility === 'visible';
  const rows = [...table.rows].filter(visible);
  if (!rows.some(row => [...row.cells].some(cell => cell.tagName === 'TD' && visible(cell)))) return null;
  const title = document.title;
  const text = rows.map(row =>
    [...row.cells].filter(visible).map(cell => clean(cell.innerText)).join(' | ')
  ).join('\n');
  const links = [...table.querySelectorAll('a[href]')].filter(visible).flatMap(link => {
    const url = new URL(link.href);
    const activity = /^\/mod\/(assign|quiz)\/view\.php$/.test(url.pathname);
    const label = clean(link.innerText);
    if (!activity || !label || url.origin !== location.origin || !/^\?id=[0-9]+$/.test(url.search)) return [];
    return [{text: label, href: url.origin + url.pathname + url.search}];
  });
  return {title, heading: title.split(' | ')[0], text, links, buttons: []};
}
"""
