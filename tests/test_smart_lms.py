import asyncio
import json
from collections import Counter
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from urllib.parse import urlparse

import pytest

from hse_lms_harvest import cli
from hse_lms_harvest.manifest import latest_manifest_path
from hse_lms_harvest.model import Button, Link, PageCapture
from hse_lms_harvest.smart_lms import CourseIndex, _due_at, parse_index

SITE = "https://edu.hse.ru"
ROOT = SITE + "/course/view.php?id=1"
SECTION = SITE + "/course/section.php?id=2"
PAGE = SITE + "/mod/page/view.php?id=3"
TASK = SITE + "/mod/assign/view.php?id=4"
GRADE = SITE + "/grade/report/user/index.php?id=1"


def outline():
    return {
        "course": {"id": "1", "statekey": "123_456", "sectionlist": ["2"], "editmode": False},
        "section": [
            {
                "id": "2",
                "sectionurl": SECTION,
                "cmlist": ["3"],
                "parentsectionid": None,
                "current": False,
                "visible": True,
                "hasrestrictions": False,
            }
        ],
        "cm": [
            {
                "id": "3",
                "url": PAGE,
                "module": "page",
                "name": "Lecture",
                "sectionid": "2",
                "visible": True,
                "uservisible": True,
                "hascmrestrictions": False,
            }
        ],
    }


def test_revision_activity_or_visibility_changes_invalidate_index():
    data = outline()
    initial = parse_index(data, ROOT)
    assert initial.eligible == {SECTION, PAGE}
    data["section"][0]["indexcollapsed"] = True
    data["course"]["statekey"] = "123_999"
    assert parse_index(data, ROOT) == initial
    data["course"]["statekey"] = "124_999"
    assert parse_index(data, ROOT).stamp != initial.stamp
    data["course"]["statekey"] = "123_999"
    data["cm"][0]["name"] = "New"
    assert parse_index(data, ROOT).stamp != initial.stamp
    for module in ("quiz", "forum", "assign", "unknown"):
        data["cm"][0]["module"] = module
        assert not parse_index(data, ROOT).eligible
    for field in ("current", "hasrestrictions"):
        data = outline()
        data["section"][0][field] = True
        assert not parse_index(data, ROOT).eligible
    data = outline()
    data["cm"][0]["uservisible"] = False
    assert not parse_index(data, ROOT).eligible
    data["section"][0]["cmlist"] = []
    with pytest.raises(ValueError):
        parse_index(data, ROOT)
    with pytest.raises(ValueError):
        parse_index(outline(), ROOT + "0")


@pytest.mark.parametrize("reason", ["stealth", "unavailable"])
def test_moodle_unlisted_activities_never_authorize_deferral_or_new_links(reason):
    data = outline()
    section = {**data["section"][0], "id": "5", "sectionurl": SECTION[:-1] + "5", "cmlist": []}
    extra = {**data["cm"][0], "id": "6", "sectionid": "5", "url": PAGE[:-1] + "6"}
    data["section"].append(section)
    data["course"]["sectionlist"].append("5")
    data["cm"].append(extra)
    with pytest.raises(ValueError, match="unexplained unlisted"):
        parse_index(data, ROOT)
    if reason == "stealth":
        extra["stealth"] = True
    else:
        section["hasrestrictions"] = True
        section.pop("sectionurl")
    verified = parse_index(data, ROOT)
    assert verified.eligible == {SECTION, PAGE}
    extra["name"] = "Updated"
    assert parse_index(data, ROOT).stamp != verified.stamp
    for invalid in (["3"], ["999"]):
        section["cmlist"] = invalid
        with pytest.raises(ValueError, match="missing or duplicate"):
            parse_index(data, ROOT)


def test_detail_clock_cannot_advance_by_reuse_and_near_dates_stay_live():
    now = datetime(2026, 12, 27, 21, 30, tzinfo=UTC)
    index = parse_index(outline(), ROOT)
    page = PageCapture(1, SECTION, SECTION + "#", "Lecture", "", ["Intro"])
    index.record(page, now)
    due = _due_at(SECTION, now)
    assert now < due <= now + timedelta(hours=72)
    assert index.can_defer(page, SECTION, now)
    assert not index.can_defer(page, SECTION, due)
    assert not index.can_defer(page, SECTION, now - timedelta(seconds=1))
    for label in ("4 янв.", "1 января", "03.01", "2027-01-02", "Deadline", "Срок сдачи"):
        page.links = [Link(label, TASK)]
        assert not index.can_defer(page, SECTION, now)
    page.links = []
    page.buttons = [Button("Сдать до завтра")]
    assert not index.can_defer(page, SECTION, now)
    page.buttons = []
    page.downloaded_files = ["ERROR network"]
    assert not index.can_defer(page, SECTION, now)
    assert not CourseIndex().can_defer(page, SECTION, now)


@pytest.fixture
def smart_course(monkeypatch, tmp_path, no_shader_disk_cache):
    """Only Playwright's local route handler supplies pages; no live LMS requests."""
    source = SimpleNamespace(
        state=outline(), counts=Counter(), fail=False, feedback="first", empty=False
    )
    launch = cli.launch_context

    async def serve(route):
        url = route.request.url
        source.counts[url] += 1
        if urlparse(url).path == "/lib/ajax/service.php":
            return await route.fulfill(json=[{"error": False, "data": json.dumps(source.state)}])
        if url == ROOT:
            body = """<h1>Course</h1><a href="/course/section.php?id=2">Part</a>
                <script>fetch('/lib/ajax/service.php?info=core_courseformat_get_state')</script>"""
            if source.empty:
                body = body[body.index("<script>") :]
        elif url == SECTION:
            body = '<h1>Section</h1><a href="/mod/page/view.php?id=3">Lecture</a>'
        elif url == PAGE:
            body = "<h1>Lecture</h1><p>Read the chapter</p>"
        elif url == GRADE:
            body = """<main id="region-main"><table class="user-grade"><tr>
                <td><a href="/mod/assign/view.php?id=4">Assignment</a></td><td>8</td>
                </tr></table></main>"""
        elif url == TASK:
            body = f"<h1>Assignment</h1><p>{source.feedback}</p>"
        else:
            return await route.abort()
        await route.fulfill(
            status=503 if url == PAGE and source.fail else 200, content_type="text/html", body=body
        )

    async def offline_context(*args):
        context = await launch(*args)
        await context.route("**/*", serve)
        return context

    monkeypatch.setattr(cli, "launch_context", offline_context)

    def sync(limit=8):
        args = cli.build_parser().parse_args(
            [
                "harvest",
                "--url",
                ROOT,
                "--course-gradebook",
                "--smart-lms-incremental",
                "--resume-latest",
                "--headless",
                "--load-page-assets",
                "--out",
                str(tmp_path / "out"),
                "--profile",
                str(tmp_path / "profile"),
                "--course-network-idle-timeout-ms",
                "0",
                "--screenshot-mode",
                "off",
                "--max-pages",
                str(limit),
                "--page-concurrency",
                "2",
            ]
        )
        status = asyncio.run(cli.run_harvest(args))
        source.path = latest_manifest_path(tmp_path / "out")
        assert source.path is not None
        snapshot = json.loads(source.path.read_text())
        assert status == (0 if snapshot["coverage"]["status"] == "complete" else 1)
        return snapshot

    source.sync = sync
    return source


def test_browser_rotates_only_static_details_and_recovers_invalid_or_failed_pages(smart_course):
    s = smart_course
    full = s.sync()
    s.feedback = "changed"
    warm = s.sync()
    assert [p["url"] for p in warm["pages"]] == [p["url"] for p in full["pages"]]
    by_url = {p["url"]: p for p in warm["pages"]}
    assert "changed" in by_url[TASK]["text_lines"]
    assert set(warm["coverage"]["confirmed_urls"]) == {ROOT, GRADE, TASK}
    assert set(warm["coverage"]["deferred_urls"]) == {PAGE, SECTION}
    assert warm["coverage"]["detail_max_age_hours"] == 72
    for url in (PAGE, SECTION):
        assert s.counts[url] == 1
        previous = next(p for p in full["pages"] if p["url"] == url)
        assert by_url[url]["content_fingerprint"] == previous["content_fingerprint"]
        assert by_url[url]["source_metadata"] == previous["source_metadata"]
    by_url[PAGE]["source_metadata"]["detail_checked_at"] = "2026-99-99T00:00:00+00:00"
    by_url[SECTION]["text_lines"] = ["Corrupt"]
    s.path.write_text(json.dumps(warm))
    s.fail = True
    broken = s.sync()
    assert broken["coverage"]["status"] == "partial"
    assert s.counts[PAGE] == s.counts[SECTION] == 2
    s.fail = False
    fixed = s.sync()
    assert fixed["coverage"]["status"] == "complete"
    assert s.counts[PAGE] == 3
    s.state["cm"][0]["name"] = "Renamed"
    assert "deferred_urls" not in s.sync()["coverage"]
    s.state["course"]["id"] = "999"
    assert "deferred_urls" not in s.sync()["coverage"]
    assert s.counts[ROOT] == s.counts[GRADE] == s.counts[TASK] == 6
    events = (s.path.parent / "debug/events.jsonl").read_text().splitlines()
    warning = next(json.loads(line) for line in events if "smart_lms_full_refresh" in line)
    assert warning["details"]["reason"] == "unverified Moodle course"
    assert "999" not in json.dumps(warning["details"])


def test_empty_root_does_not_confirm_removals(smart_course):
    smart_course.empty = True
    result = smart_course.sync()
    assert result["coverage"]["status"] == "partial"
    assert ROOT in result["coverage"]["remaining_urls"]
    assert "deferred_urls" not in result["coverage"]


def test_failed_root_file_keeps_partial_delta_without_deferrals(smart_course, monkeypatch):
    smart_course.sync()
    capture = cli.capture_page

    async def fail_root_file(*args, **kwargs):
        page = await capture(*args, **kwargs)
        if page.url == ROOT:
            page.downloaded_files.append("ERROR remote file")
        return page

    monkeypatch.setattr(cli, "capture_page", fail_root_file)
    result = smart_course.sync()
    assert result["coverage"]["status"] == "partial"
    assert ROOT in result["coverage"]["remaining_urls"]
    assert PAGE in result["coverage"]["confirmed_urls"]
    assert "deferred_urls" not in result["coverage"]


def test_deferred_pages_do_not_consume_resume_budget(smart_course):
    s = smart_course
    snapshots = [s.sync(1) for _ in range(5)]
    assert [len(m["pages"]) for m in snapshots] == [1, 2, 3, 4, 5]
    assert SECTION in snapshots[-2]["coverage"]["deferred_urls"]
    assert snapshots[-1]["coverage"]["status"] == "complete"
    assert s.counts[SECTION] == 1


@pytest.mark.parametrize(
    "extra", [["--page-cache", "trust"], ["--allow-state-changes"], ["--trust-file-cache"]]
)
def test_incremental_rejects_unverified_modes(extra):
    args = cli.build_parser().parse_args(
        ["harvest", "--url", ROOT, "--smart-lms-incremental", *extra]
    )
    with pytest.raises(ValueError, match="read-only"):
        asyncio.run(cli.run_harvest(args))
