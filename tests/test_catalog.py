import pytest

from hse_lms_harvest.catalog import catalog_year, filter_catalog
from hse_lms_harvest.manifest import page_content_fingerprint
from hse_lms_harvest.model import Button, Link, PageCapture


def test_catalog_removes_old_cards_without_losing_current_or_unknown():
    old = "https://edu.hse.ru/course/view.php?id=1"
    current = "https://edu.hse.ru/course/view.php?id=2"
    unknown = "https://edu.hse.ru/course/view.php?id=3"
    page = PageCapture(
        index=1,
        url="https://edu.hse.ru/my/courses.php",
        final_url="https://edu.hse.ru/my/courses.php",
        title="",
        heading="",
        text_lines=[
            "Все (кроме скрытых из вида)",
            f"[Факультет]({old})",
            f"[Алгебра (2025/2026)]({old})",
            "100% выполнено",
            "Действия для текущего курса Алгебра (2025/2026)",
            f"[Алгоритмы (2026/2027)]({current})",
            "100% выполнено",
            f"[Нетология 2025]({unknown})",
        ],
        links=[
            Link("Алгебра (2025/2026)", old),
            Link("Алгоритмы (2026/2027)", current),
            Link("Нетология 2025", unknown),
        ],
        buttons=[
            Button("Действия для текущего курса Алгебра (2025/2026)"),
            Button("Действия для текущего курса Алгоритмы (2026/2027)"),
        ],
    )
    assert filter_catalog(page, "2026/2027") == 1
    assert [link.url for link in page.links] == [current, unknown]
    assert page.text_lines == [
        "Все (кроме скрытых из вида)",
        "100% выполнено",
        f"[Алгоритмы (2026/2027)]({current})",
        "100% выполнено",
        f"[Нетология 2025]({unknown})",
    ]
    assert len(page.buttons) == 1
    assert page.content_fingerprint == page_content_fingerprint(page)


@pytest.mark.parametrize("bad", ["2026", "2026/27", "2026/2028"])
def test_bad_year_rejected(bad):
    with pytest.raises(ValueError):
        catalog_year(bad)


def test_ambiguous_year_does_not_remove_course():
    url = "https://edu.hse.ru/course/view.php?id=17"
    title = "Программа (2025/2026) (2026/2027)"
    page = PageCapture(
        index=1,
        url="https://edu.hse.ru/my/courses.php",
        final_url="https://edu.hse.ru/my/courses.php",
        title="",
        heading="",
        text_lines=[f"[{title}]({url})"],
        links=[Link(title, url)],
    )
    assert filter_catalog(page, "2026/2027") == 0
    assert page.links[0].url == url


def test_catalog_filter_rewrites_and_preserves_manifest_mtime(tmp_path):
    import json
    import os
    from argparse import Namespace
    from dataclasses import asdict

    from hse_lms_harvest.cli import run_catalog_filter

    old = "https://edu.hse.ru/course/view.php?id=1"
    current = "https://edu.hse.ru/course/view.php?id=2"
    page = PageCapture(
        index=1,
        url="https://edu.hse.ru/my/courses.php",
        final_url="https://edu.hse.ru/my/courses.php",
        title="Каталог",
        heading="Каталог",
        text_lines=[f"[Алгебра (2025/2026)]({old})", f"[Алгоритмы (2026/2027)]({current})"],
        links=[Link("Алгебра (2025/2026)", old), Link("Алгоритмы (2026/2027)", current)],
    )
    path = tmp_path / "manifest.json"
    path.write_text(json.dumps({"pages": [asdict(page)]}), encoding="utf8")
    os.utime(path, ns=(1234567890000000000, 1234567890000000000))
    run_catalog_filter(Namespace(out=str(tmp_path), catalog_year="2026/2027", apply=True))
    data = json.loads(path.read_text())
    assert path.stat().st_mtime_ns == 1234567890000000000
    assert [link["url"] for link in data["pages"][0]["links"]] == [current]
    assert data["pages"][0]["content_fingerprint"] == page_content_fingerprint(
        page_from_saved(data["pages"][0])
    )
    assert (tmp_path / "navigation.md").exists()


def page_from_saved(data):
    from hse_lms_harvest.manifest import page_from_data

    return page_from_data(data, filter_legacy=False)


def test_empty_button_kind_survives_manifest_roundtrip():
    from dataclasses import asdict

    from hse_lms_harvest.manifest import page_from_data

    page = PageCapture(
        index=1,
        url="https://edu.hse.ru/my/courses.php",
        final_url="https://edu.hse.ru/my/courses.php",
        title="",
        heading="",
        text_lines=[],
        buttons=[Button("Профиль", kind="")],
    )
    assert page_content_fingerprint(
        page_from_data(asdict(page), filter_legacy=False)
    ) == page_content_fingerprint(page)
