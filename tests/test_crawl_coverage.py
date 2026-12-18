import asyncio
import json
import threading
import time
from collections import Counter
from http.server import BaseHTTPRequestHandler
from types import SimpleNamespace

import pytest

from hse_lms_harvest import cli
from hse_lms_harvest.cli import build_parser, run_harvest
from hse_lms_harvest.manifest import latest_manifest_path, render_dump_from_manifest


@pytest.fixture
def course_source(serve_http, no_shader_disk_cache):
    state = SimpleNamespace(
        links=[1, 2],
        pages={},
        failed=set(),
        validators=True,
        counts=Counter(),
        delay=0.0,
        active=0,
        max_active=0,
        lock=threading.Lock(),
    )

    class Handler(BaseHTTPRequestHandler):
        def do_HEAD(self):
            self.respond(False)

        def do_GET(self):
            self.respond(True)

        def respond(self, body):
            state.counts[(self.command, self.path)] += 1
            delayed = body and state.delay and self.path.startswith("/mod/")
            if delayed:
                with state.lock:
                    state.active += 1
                    state.max_active = max(state.max_active, state.active)
                time.sleep(state.delay)
            root = self.path.startswith("/course/")
            status = 503 if self.path in state.failed else 200
            html = (
                "<h1>Course</h1>"
                + "".join(
                    f'<a href="/mod/page/view.php?id={item}">Assignment {item}</a>'
                    for item in state.links
                )
                if root
                else "<h1>Assignment</h1><p>Required work</p>"
            )
            html = state.pages.get(self.path, html)
            self.send_response(status)
            is_file = self.path.startswith(("/mod/resource/view.php", "/pluginfile.php/"))
            self.send_header(
                "Content-Type", "application/pdf" if is_file else "text/html; charset=utf-8"
            )
            self.send_header("Content-Length", str(len(html.encode())))
            if state.validators:
                self.send_header("ETag", '"' + str(hash(html)) + '"')
            self.end_headers()
            if body:
                self.wfile.write(html.encode())
            if delayed:
                with state.lock:
                    state.active -= 1

        def log_message(self, format, *args):
            pass

    state.url = serve_http(Handler)
    return state


def args_for(tmp_path, source, *extra):
    return build_parser().parse_args(
        [
            "harvest",
            "--url",
            source.url + "/course/view.php?id=1",
            "--profile",
            str(tmp_path / "profile"),
            "--out",
            str(tmp_path / "dumps"),
            "--file-cache-dir",
            str(tmp_path / "cache"),
            "--headless",
            "--course-network-idle-timeout-ms",
            "0",
            "--screenshot-mode",
            "off",
            "--debug-dump-mode",
            "off",
            "--skip-action-pages",
            *extra,
        ]
    )


def harvest(tmp_path, source, *extra):
    exit_code = asyncio.run(run_harvest(args_for(tmp_path, source, *extra)))
    path = latest_manifest_path(tmp_path / "dumps")
    assert path is not None
    return exit_code, path, json.loads(path.read_text())


def test_missing_browser_snapshot_is_not_confirmed(tmp_path, course_source, monkeypatch):
    monkeypatch.setattr("hse_lms_harvest.capture.PAGE_SNAPSHOT_SCRIPT", "() => null")
    code, path, manifest = harvest(tmp_path, course_source)
    assert code == 1
    assert manifest["coverage"]["confirmed_urls"] == []
    assert manifest["coverage"]["remaining_urls"] == [course_source.url + "/course/view.php?id=1"]
    assert "page_snapshot_failed" in (path.parent / "debug" / "events.jsonl").read_text()


@pytest.mark.parametrize("assignments_only", [False, True])
def test_course_crawl_reaches_nested_assignment_without_following_forum_section(
    tmp_path, course_source, assignments_only
):
    source = course_source
    source.pages = {
        "/course/view.php?id=1": (
            '<a href="/course/section.php?id=10">Part 1</a>'
            '<a href="/course/section.php?id=90&amp;additional=">Not an exact section URL</a>'
            '<a href="/course/section.php?id=91">Архив</a><p>Не доступен</p>'
            '<a href="/course/view.php?id=1">Перейти в секцию Архив</a>'
            '<a href="/mod/forum/view.php?id=3">Announcements</a>'
            '<a href="/mod/page/view.php?id=99">Lecture</a>'
        ),
        "/course/section.php?id=10": '<a href="/course/section.php?id=11">Work</a>',
        "/course/section.php?id=11": (
            '<a href="/mod/assign/view.php?id=7">Assignment</a>'
            '<a href="/mod/wiki/edit.php?pageid=8">Edit page</a>'
        ),
        "/mod/assign/view.php?id=7": (
            "<p>Срок сдачи: 22 декабря</p>"
            '<a href="/mod/assign/view.php?id=7&amp;action=editsubmission">Добавить ответ на задание</a>'
        ),
        "/mod/forum/view.php?id=3": '<a href="/course/section.php?id=999">Other course</a>',
    }

    args = args_for(tmp_path, source, *("--assignments-only",) if assignments_only else ())
    if assignments_only:
        args.visit_action_pages = True
    assert asyncio.run(run_harvest(args)) == 0
    path = latest_manifest_path(tmp_path / "dumps")
    assert path is not None
    manifest = json.loads(path.read_text())

    assert not manifest["coverage"]["scope"]["visit_action_pages"]
    assignment = next(page for page in manifest["pages"] if page["url"].endswith("id=7"))
    assert "Срок сдачи: 22 декабря" in assignment["text_lines"]
    assert source.counts["GET", "/mod/assign/view.php?id=7&action=editsubmission"] == 0
    assert source.counts["GET", "/mod/page/view.php?id=99"] == (0 if assignments_only else 1)
    assert source.url + "/mod/assign/view.php?id=7" in manifest["coverage"]["confirmed_urls"]
    assert source.counts["GET", "/course/section.php?id=999"] == 0
    assert source.counts["GET", "/course/section.php?id=90&additional="] == 0
    assert source.counts["GET", "/course/section.php?id=91"] == 0
    assert source.counts["GET", "/mod/wiki/edit.php?pageid=8"] == 0


@pytest.mark.parametrize("mode", ["visible-list", "explicitly-empty", "unloaded-shell"])
def test_direct_moodle_forum_confirms_the_index_and_its_listed_discussions(
    tmp_path, course_source, mode
):
    source = course_source
    index = "/mod/forum/view.php?id=1"
    discussion = "/mod/forum/discuss.php?d=2"
    source.pages = {
        index: (
            "<main id='region-main'><table><tr data-region='discussion-list-item'><td>"
            f'<a href="{discussion}">Announcement</a>'
            "</td></tr></table>"
            '<a href="/mod/forum/discuss.php?d=5">Unrelated link outside the list</a></main>'
            '<a href="/mod/forum/view.php?id=1&amp;page=1">Older page</a>'
            '<a href="/mod/forum/view.php?id=3">Another forum</a>'
            '<a href="/course/view.php?id=99">Parent course</a>'
        ),
        discussion: (
            "<h1>Deadline announcement</h1>"
            '<a href="/mod/forum/discuss.php?d=4">Cross-link to another thread</a>'
        ),
    }
    if mode == "explicitly-empty":
        source.pages[index] = "<p>There are no discussion topics yet in this forum.</p>"
    elif mode == "unloaded-shell":
        source.pages[index] = "<main id='region-main'><p>Loading</p></main>"
    args = args_for(tmp_path, source)
    args.url = source.url + index
    assert asyncio.run(run_harvest(args)) == (1 if mode == "unloaded-shell" else 0)
    expected = {index, discussion} if mode == "visible-list" else {index}
    assert {path for method, path in source.counts if method == "GET"} == expected


@pytest.mark.parametrize(
    "mode", ["disabled", "enabled", "no-grades", "header-only", "missing-table"]
)
@pytest.mark.usefixtures("no_shader_disk_cache")
def test_exact_course_gradebook_discovers_only_visible_assessments(tmp_path, monkeypatch, mode):
    origin = "https://edu.hse.ru"
    report = origin + "/grade/report/user/index.php?id=1"
    exam = origin + "/mod/quiz/view.php?id=72"
    responses = {
        origin + "/course/view.php?id=1": (
            "<h1>Course outline has no exam</h1>"
            f'<a href="{report}">Grades</a>'
            '<a href="/grade/report/user/index.php?id=99">Other course grades</a>'
        ),
        report: "<main id='region-main'><title>Personal grades</title>"
        "<table class='user-grade'>"
        f'<tr><th><a href="{exam}">Final exam</a></th><td>9/10</td></tr>'
        "<tr><td><a hidden href='/mod/quiz/view.php?id=99'>Hidden assessment</a>"
        "<a href='/mod/assign/view.php?id=3&amp;action=editsubmission'>Edit submission</a>"
        "<a href='/mod/quiz/review.php?id=72'>Review attempt</a>"
        "<a href='https://other.invalid/mod/quiz/view.php?id=4'>Other site</a></td></tr>"
        "</table><a href='/mod/quiz/view.php?id=5'>Outside the grade table</a></main>",
        exam: "<p>Opens 2 April 00:00</p><p>Closes 2 April 23:59</p>",
    }
    if mode == "missing-table":
        responses[report] = "<main id='region-main'><p>Access denied</p></main>"
    elif mode == "header-only":
        responses[report] = (
            "<main id='region-main'><table class='user-grade'>"
            "<tr><th>Activity</th><th>Grade</th></tr></table></main>"
        )
    elif mode == "no-grades":
        responses[report] = (
            "<main id='region-main'><table class='user-grade'>"
            "<tr><th>Activity</th><th>Grade</th></tr>"
            "<tr><th>Course total</th><td>-</td></tr></table></main>"
        )

    requested = []
    launch = cli.launch_context

    async def launch_fixture(playwright, args, profile):
        context = await launch(playwright, args, profile)

        async def route_request(route):
            url = route.request.url
            requested.append((route.request.method, url))
            if url in responses:
                await route.fulfill(status=200, content_type="text/html", body=responses[url])
            else:
                await route.abort()

        await context.route("**/*", route_request)
        return context

    monkeypatch.setattr(cli, "launch_context", launch_fixture)
    options = ["--assignments-only", "--load-page-assets", "--page-cache", "off"]
    if mode != "disabled":
        options.append("--course-gradebook")
    code, _, manifest = harvest(tmp_path, SimpleNamespace(url=origin), *options)
    expected = [("GET", origin + "/course/view.php?id=1")]
    if mode != "disabled":
        expected.append(("GET", report))
    if mode == "enabled":
        expected.append(("GET", exam))
        personal_table = manifest["pages"][1]
        assert personal_table["text_lines"][0] == "Final exam | 9/10"
        assert [link["url"] for link in personal_table["links"]] == [exam]
        assert "Closes 2 April 23:59" in manifest["pages"][2]["text_lines"]
    assert requested == expected
    if mode in {"header-only", "missing-table"}:
        assert code == 1
        assert manifest["coverage"]["remaining_urls"] == [report]
    else:
        assert code == 0
        assert manifest["coverage"]["status"] == "complete"


@pytest.mark.parametrize("validators", [True, False])
def test_partial_resume_progresses_and_validates_the_full_current_scope(
    tmp_path, course_source, validators
):
    source = course_source
    source.validators = validators
    code, path, partial = harvest(tmp_path, source, "--max-pages", "1")
    assert code == 1
    coverage = partial["coverage"]
    assert coverage["status"] == "partial"
    assert coverage["stop_reason"] == "max_pages"
    assert coverage["confirmed_urls"] == [source.url + "/course/view.php?id=1"]
    assert len(coverage["remaining_urls"]) == 2
    code, path, second = harvest(tmp_path, source, "--max-pages", "1", "--resume-dump", str(path))
    assert code == 1
    assert len(second["coverage"]["confirmed_urls"]) == 2
    code, _, complete = harvest(tmp_path, source, "--max-pages", "1", "--resume-latest")
    assert code == 0
    assert complete["coverage"]["status"] == "complete"
    assert complete["coverage"]["remaining_urls"] == []
    assert len(complete["pages"]) == 3
    assert complete["coverage"]["scope"] == partial["coverage"]["scope"]
    if validators:
        assert (
            sum(
                value
                for (method, path), value in source.counts.items()
                if method == "GET" and path.startswith(("/course/", "/mod/"))
            )
            == 3
        )
        assert complete["page_cache"]["reused_pages"] == 2
    else:
        assert complete["page_cache"]["reused_pages"] == 0


def test_error_is_partial_then_retry_completes_and_new_crawl_sees_real_removal(
    tmp_path, course_source
):
    source = course_source
    source.failed = {"/mod/page/view.php?id=2"}
    code, path, partial = harvest(tmp_path, source)
    assert code == 1
    assert partial["coverage"]["stop_reason"] == "capture_error"
    assert source.url + "/mod/page/view.php?id=2" not in partial["coverage"]["confirmed_urls"]
    source.failed.clear()
    code, _, complete = harvest(tmp_path, source, "--resume-dump", str(path), "--max-pages", "1")
    assert code == 0
    assert len(complete["coverage"]["confirmed_urls"]) == 3
    source.links = [1]
    code, _, removed = harvest(tmp_path, source)
    assert code == 0
    assert len(removed["pages"]) == 2
    assert source.url + "/mod/page/view.php?id=2" not in removed["coverage"]["confirmed_urls"]


def test_suspended_network_stops_before_next_batch_then_resumes(
    tmp_path, course_source, monkeypatch
):
    original = cli.capture_page

    async def suspend_on_first_detail(*args, **kwargs):
        page = await original(*args, **kwargs)
        if page.index == 2:
            page.errors.append("navigation: Page.goto: net::ERR_NETWORK_IO_SUSPENDED")
        return page

    with monkeypatch.context() as patch:
        patch.setattr(cli, "capture_page", suspend_on_first_detail)
        code, _, partial = harvest(tmp_path, course_source, "--page-concurrency", "1")
    assert code == 1
    assert partial["coverage"]["stop_reason"] == "capture_error"
    assert len(partial["pages"]) == 2
    assert len(partial["coverage"]["remaining_urls"]) == 2

    code, _, complete = harvest(tmp_path, course_source, "--resume-latest")
    assert code == 0
    assert len(complete["coverage"]["confirmed_urls"]) == 3
    assert not complete["coverage"]["remaining_urls"]


def test_interruption_checkpoint_can_continue_and_migration_does_not_certify_old_dump(
    tmp_path, course_source, monkeypatch
):
    import hse_lms_harvest.cli as cli

    original = cli.capture_page
    count = 0

    async def interrupt_once(*args, **kwargs):
        nonlocal count
        count += 1
        if count == 2:
            raise RuntimeError("fixture browser interruption")
        return await original(*args, **kwargs)

    monkeypatch.setattr(cli, "capture_page", interrupt_once)
    code, path, partial = harvest(tmp_path, course_source)
    assert code == 1
    assert partial["coverage"]["stop_reason"] == "interrupted"
    assert len(partial["coverage"]["remaining_urls"]) == 2
    monkeypatch.setattr(cli, "capture_page", original)
    code, _, complete = harvest(tmp_path, course_source, "--resume-dump", str(path))
    assert code == 0
    assert len(complete["pages"]) == 3
    before = partial["coverage"]
    render_dump_from_manifest(path)
    assert json.loads(path.read_text())["coverage"] == before
    partial.pop("coverage")
    path.write_text(json.dumps(partial))
    render_dump_from_manifest(path)
    assert "coverage" not in json.loads(path.read_text())


def test_trust_and_changed_scope_cannot_silently_certify_or_resume(tmp_path, course_source):
    code, path, _ = harvest(tmp_path, course_source, "--max-pages", "1")
    assert code == 1
    with pytest.raises(RuntimeError, match="same capture scope"):
        harvest(tmp_path, course_source, "--resume-dump", str(path), "--download-files")
    code, _, changed = harvest(
        tmp_path, course_source, "--resume-latest", "--download-files", "--max-pages", "1"
    )
    assert code == 1
    assert changed["resumed_from"] == ""
    assert len(changed["pages"]) == 1
    code, _, unverified = harvest(tmp_path, course_source, "--page-cache", "trust")
    assert code == 1
    assert unverified["coverage"]["status"] == "unknown"
    assert unverified["coverage"]["confirmed_urls"] == []


def test_resume_latest_skips_other_scopes_and_stops_at_compatible_complete(tmp_path, course_source):
    source = course_source
    options = ("--download-files", "--refresh-start-page", "--max-pages", "1")
    harvest(tmp_path, source, *options, "--resume-latest")
    code, previous, partial = harvest(tmp_path, source, *options, "--resume-latest")
    assert code == 1
    assert len(partial["coverage"]["confirmed_urls"]) == 2

    code, _, other = harvest(tmp_path, source, *options, "--skip-lms-file-server")
    assert code == 1
    assert other["coverage"]["scope"] != partial["coverage"]["scope"]

    code, _, complete = harvest(tmp_path, source, *options, "--resume-latest")
    assert code == 0
    assert complete["resumed_from"] == str(previous)
    assert len(complete["coverage"]["confirmed_urls"]) == 3
    assert complete["coverage"]["remaining_urls"] == []

    harvest(tmp_path, source, *options, "--skip-lms-file-server")
    code, _, restarted = harvest(tmp_path, source, *options, "--resume-latest")
    assert code == 1
    assert restarted["resumed_from"] == ""
    assert len(restarted["coverage"]["confirmed_urls"]) == 1


@pytest.mark.parametrize("contents", ["{", "[]"])
def test_resume_latest_skips_unreadable_manifest(tmp_path, course_source, contents):
    code, previous, _ = harvest(tmp_path, course_source, "--max-pages", "1")
    assert code == 1
    unreadable = previous.parent.parent / "unreadable" / "manifest.json"
    unreadable.parent.mkdir()
    unreadable.write_text(contents)

    code, current, complete = harvest(tmp_path, course_source, "--resume-latest")
    assert code == 0
    assert complete["resumed_from"] == str(previous)
    assert len(complete["coverage"]["confirmed_urls"]) == 3
    events = (current.parent / "debug" / "events.jsonl").read_text()
    assert "resume_manifest_unreadable" in events


@pytest.mark.parametrize("invalid_field", ["confirmed_urls", "deferred_urls", "version"])
def test_explicit_resume_rejects_malformed_coverage(tmp_path, course_source, invalid_field):
    code, path, broken = harvest(tmp_path, course_source, "--max-pages", "1")
    assert code == 1
    coverage = broken["coverage"]
    coverage[invalid_field] = {
        "confirmed_urls": "not a list",
        "deferred_urls": coverage["remaining_urls"],
        "version": True,
    }[invalid_field]
    path.write_text(json.dumps(broken))

    with pytest.raises(RuntimeError, match="same capture scope"):
        harvest(tmp_path, course_source, "--resume-dump", str(path))


@pytest.mark.parametrize("invalid_field", ["pages", "confirmed_urls", "remaining_urls"])
def test_resume_latest_skips_invalid_checkpoint(tmp_path, course_source, invalid_field):
    code, previous, broken = harvest(tmp_path, course_source, "--max-pages", "1")
    assert code == 1
    if invalid_field == "pages":
        broken["pages"][0]["index"] = "oops"
    else:
        broken["coverage"][invalid_field] = [3] if invalid_field == "confirmed_urls" else "oops"
    invalid = previous.parent.parent / "invalid" / "manifest.json"
    invalid.parent.mkdir()
    invalid.write_text(json.dumps(broken))

    code, current, complete = harvest(tmp_path, course_source, "--resume-latest")
    assert code == 0
    assert complete["resumed_from"] == str(previous)
    assert len(complete["coverage"]["confirmed_urls"]) == 3
    events = (current.parent / "debug" / "events.jsonl").read_text()
    assert "resume_manifest_unreadable" in events


def test_resume_latest_skips_dangling_manifest(tmp_path, course_source):
    code, previous, _ = harvest(tmp_path, course_source, "--max-pages", "1")
    assert code == 1
    dangling = previous.parent.parent / "dangling" / "manifest.json"
    dangling.parent.mkdir()
    dangling.symlink_to(dangling.with_name("missing.json"))

    code = asyncio.run(run_harvest(args_for(tmp_path, course_source, "--resume-latest")))
    assert code == 0
    dangling.unlink()
    current = latest_manifest_path(tmp_path / "dumps")
    assert current is not None
    complete = json.loads(current.read_text())
    assert complete["resumed_from"] == str(previous)
    events = (current.parent / "debug" / "events.jsonl").read_text()
    assert "resume_manifest_unreadable" in events


def test_explicit_resume_accepts_checkpoint_before_first_page(tmp_path, course_source, monkeypatch):
    import hse_lms_harvest.cli as cli

    async def interrupt_root(*args, **kwargs):
        raise RuntimeError("fixture interruption before first page")

    with monkeypatch.context() as interrupted:
        interrupted.setattr(cli, "capture_page", interrupt_root)
        code, previous, checkpoint = harvest(tmp_path, course_source)
    assert code == 1
    assert checkpoint["coverage"]["status"] == "partial"
    assert checkpoint["coverage"]["remaining_urls"] == [course_source.url + "/course/view.php?id=1"]
    assert checkpoint["pages"] == []

    code, _, complete = harvest(tmp_path, course_source, "--resume-dump", str(previous))
    assert code == 0
    assert complete["resumed_from"] == str(previous)
    assert len(complete["coverage"]["confirmed_urls"]) == 3


def test_resume_moves_past_persistently_broken_first_link(tmp_path, course_source):
    source = course_source
    source.failed = {"/mod/page/view.php?id=1"}
    _, _, first = harvest(tmp_path, source, "--max-pages", "1")
    assert len(first["pages"]) == 1
    _, _, failed = harvest(tmp_path, source, "--max-pages", "1", "--resume-latest")
    assert failed["coverage"]["remaining_urls"] == [
        source.url + "/mod/page/view.php?id=2",
        source.url + "/mod/page/view.php?id=1",
    ]
    code, _, progressed = harvest(tmp_path, source, "--max-pages", "1", "--resume-latest")
    assert code == 1
    assert source.url + "/mod/page/view.php?id=2" in progressed["coverage"]["confirmed_urls"]
    assert source.url + "/mod/page/view.php?id=1" not in progressed["coverage"]["confirmed_urls"]
    source.failed.clear()
    code, _, complete = harvest(tmp_path, source, "--max-pages", "1", "--resume-latest")
    assert code == 0
    assert len(complete["coverage"]["confirmed_urls"]) == 3


def test_two_pages_capture_concurrently_without_losing_scope(tmp_path, course_source):
    source = course_source
    source.links = [1, 2, 3, 4]
    source.delay = 0.2
    code, _, first = harvest(tmp_path, source, "--page-concurrency", "2", "--max-pages", "3")
    assert code == 1
    assert len(first["pages"]) == 3
    assert len(first["coverage"]["remaining_urls"]) == 2
    code, _, complete = harvest(
        tmp_path, source, "--page-concurrency", "2", "--max-pages", "2", "--resume-latest"
    )
    assert code == 0
    assert complete["coverage"]["status"] == "complete"
    assert len(complete["pages"]) == len(complete["coverage"]["confirmed_urls"]) == 5
    assert len({page["url"] for page in complete["pages"]}) == 5
    assert source.max_active >= 2


def test_repeated_full_harvest_shares_views_without_changing_history(tmp_path, course_source):
    import sys

    if sys.platform != "darwin":
        pytest.skip("macOS clonefile")
    from hse_lms_harvest.snapshot_storage import clone_file

    probe = tmp_path / "probe"
    probe.write_text("probe")
    if not clone_file(probe, tmp_path / "probe-clone"):
        pytest.skip("filesystem does not support clonefile")
    source = course_source
    code1, path1, first = harvest(tmp_path, source, "--page-cache", "off")
    original_manifest = path1.read_bytes()
    original_mtime = path1.stat().st_mtime_ns
    code2, path2, second = harvest(tmp_path, source, "--page-cache", "off")
    assert code1 == code2 == 0
    assert path1 != path2
    assert first["coverage"]["status"] == second["coverage"]["status"] == "complete"
    assert path1.read_bytes() == original_manifest
    assert path1.stat().st_mtime_ns == original_mtime
    assert path2.stat().st_mtime_ns >= path1.stat().st_mtime_ns
    log = (path2.parent / "harvest.log").read_text()
    assert "shared unchanged render:" in log
    previous = sorted((path1.parent / "pages").glob("*.md"))[0]
    current = path2.parent / "pages" / previous.name
    assert previous.read_bytes() == current.read_bytes()
    assert previous.stat().st_ino != current.stat().st_ino
    original = previous.read_bytes()
    current.write_text("local edit")
    assert previous.read_bytes() == original
    code3, path3, third = harvest(tmp_path, source, "--resume-latest")
    assert code3 == 0 and third["coverage"]["status"] == "complete"
    assert path3 != path2
    assert path1.read_bytes() == original_manifest


@pytest.mark.parametrize("mode", ["mixed", "archive", "unfiltered"])
def test_forum_academic_year_keeps_new_activity_and_uncertain_dates(tmp_path, course_source, mode):
    index = "/mod/forum/view.php?id=1"
    discussion = "/mod/forum/discuss.php?d="
    cutoff = 1788210000  # 2026-09-01 00:00 Moscow
    old = cutoff - 1
    dates = [(old, old)]
    if mode == "mixed":
        dates.extend([(old, cutoff), (cutoff, cutoff), (old, ""), ("bad", old), (old, old - 1)])
    rows = "".join(
        f'<tr data-region="discussion-list-item"><td><a href="{discussion}{i}">Topic-{i}</a>'
        f'<time id="time-created-{i}" data-timestamp="{created}"></time>'
        f'<time id="time-modified-{i}" data-timestamp="{modified}"></time></td></tr>'
        for i, (created, modified) in enumerate(dates, 1)
    )
    course_source.pages[index] = f'<main id="region-main"><table>{rows}</table></main>'
    options = [] if mode == "unfiltered" else ["--forum-year", "2026/2027"]
    code, _, data = harvest(tmp_path, course_source, "--url", course_source.url + index, *options)
    assert code == 0 and data["coverage"]["status"] == "complete"
    assert data["coverage"]["scope"].get("forum_year") == (options[-1] if options else None)
    expected = {index, *(discussion + str(i) for i in range(2, len(dates) + 1))}
    if mode == "unfiltered":
        expected.add(discussion + "1")
    assert {path for method, path in course_source.counts if method == "GET"} == expected
    assert ("Topic-1" in str(data["pages"])) == (mode == "unfiltered")


@pytest.mark.parametrize("prefix,extra", [("https://other.invalid", ""), ("", "&bad=2")])
def test_archive_does_not_confirm_unrecognized_forum_links(tmp_path, course_source, prefix, extra):
    index = "/mod/forum/view.php?id=1"
    course_source.pages[index] = (
        '<main id="region-main"><table><tr data-region="discussion-list-item"><td>'
        f'<a href="{prefix}/mod/forum/discuss.php?d=1{extra}">Topic</a>'
        '<time id="time-created-1" data-timestamp="1760000000"></time>'
        '<time id="time-modified-1" data-timestamp="1760000000"></time></td></tr></table></main>'
    )
    code, _, data = harvest(
        tmp_path, course_source, "--url", course_source.url + index, "--forum-year", "2026/2027"
    )
    assert code == 1 and data["coverage"]["status"] == "partial"


def test_parent_restriction_overrides_queued_sidebar_link_until_release(tmp_path, course_source):
    source = course_source
    root = "/course/view.php?id=1"
    parent = "/course/section.php?id=10"
    child = "/course/section.php?id=11"
    source.pages = {
        root: f'<a href="{parent}">Unit</a><a href="{child}">Webinar</a>',
        parent: (
            f'<p><a href="{child}">Webinar</a></p>'
            f'<p><a href="{parent}">Go to section Webinar</a></p>'
            "<p>Available from</p><p>Tomorrow</p>"
        ),
        child: "<h1>Released material</h1>",
    }
    code, _, snapshot = harvest(tmp_path, source)
    assert code == 0
    assert source.counts["GET", child] == 0
    assert source.url + child not in snapshot["coverage"]["confirmed_urls"]
    assert "Tomorrow" in snapshot["pages"][1]["text_lines"]

    source.pages[parent] = f'<a href="{child}">Go to section Webinar</a>'
    code, _, released = harvest(tmp_path, source)
    assert code == 0
    assert source.url + child in released["coverage"]["confirmed_urls"]
    assert source.counts["GET", child] == 1


def test_connection_closed_keeps_failed_and_unvisited_urls_for_resume(
    tmp_path, course_source, monkeypatch
):
    from playwright.async_api import Error as PlaywrightError
    from playwright.async_api import Page

    source = course_source
    original = Page.goto

    async def close_connection(page, url, **kwargs):
        if url.endswith("/mod/page/view.php?id=1"):
            raise PlaywrightError("Page.goto: net::ERR_CONNECTION_CLOSED")
        return await original(page, url, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Page, "goto", close_connection)
        code, path, broken = harvest(tmp_path, source)
    assert code == 1
    assert broken["coverage"]["stop_reason"] == "capture_error"
    assert set(broken["coverage"]["remaining_urls"]) == {
        source.url + "/mod/page/view.php?id=1",
        source.url + "/mod/page/view.php?id=2",
    }
    assert not broken["pages"][1]["text_lines"]
    assert not broken["pages"][1]["links"]
    assert source.counts["GET", "/mod/page/view.php?id=2"] == 0
    code, _, resumed = harvest(tmp_path, source, "--resume-dump", str(path))
    assert code == 0
    assert len(resumed["coverage"]["confirmed_urls"]) == 3


def test_complete_atomic_snapshot_is_saved_before_browser_shutdown(
    tmp_path, course_source, monkeypatch
):
    close = cli.close_context
    saved = []

    async def inspect_before_close(*args, **kwargs):
        path = latest_manifest_path(tmp_path / "dumps")
        assert path is not None
        saved.append(json.loads(path.read_text()))
        await close(*args, **kwargs)

    monkeypatch.setattr(cli, "close_context", inspect_before_close)
    code, _, snapshot = harvest(tmp_path, course_source, "--page-concurrency", "2")
    assert code == 0
    assert saved == [snapshot]
    assert snapshot["coverage"]["status"] == "complete"
    assert snapshot["page_count"] == 3


@pytest.mark.parametrize("detail", ["forum", "assign", "quiz"])
def test_assignment_only_ignores_only_unrelated_sidebar_files_even_on_cache_hit(
    tmp_path, course_source, detail
):
    source = course_source
    page = f"/mod/{detail}/view.php?id=2"
    slides = "/mod/resource/view.php?id=3"
    linked = "/mod/resource/view.php?id=4"
    handout = "/pluginfile.php/5/handout.pdf"
    syllabus = "/mod/resource/view.php?id=6"
    source.pages = {
        "/course/view.php?id=1": f'<a href="{page}">Assessment</a>',
        page: (
            '<div id="theme_boost-drawers-courseindex"><div id="course-index">'
            f'<a href="{slides}">Webinar slides</a>'
            f'<a href="{linked}">Also in sidebar</a>'
            f'<a href="{syllabus}">Силлабус</a></div></div>'
            '<main id="region-main">'
            f'<a href="{linked}#attachment">Same file in task</a>'
            f'<a href="{handout}">Required handout</a></main>'
        ),
        slides: "%PDF-slides",
        linked: "%PDF-attached",
        handout: "%PDF-handout",
        syllabus: "%PDF-syllabus",
    }
    source.failed.add(slides)
    for warm in (False, True):
        code, path, snapshot = harvest(tmp_path, source, "--assignments-only", "--download-files")
        assert code == 0
        capture = snapshot["pages"][1]
        assert bool(capture["reused_from"]) == warm
        assert snapshot["coverage"]["scope"]["capture_version"] == 8
        assert any("Webinar slides" in line for line in capture["text_lines"])
        kinds = {link["url"]: link["kind"] for link in capture["links"]}
        assert kinds[source.url + slides] == "course-index-file"
        assert kinds[source.url + linked] == "file"
        assert source.counts["GET", slides] == source.counts["HEAD", slides] == 0
        assert {file.read_bytes() for file in (path.parent / "files").iterdir()} == {
            b"%PDF-attached",
            b"%PDF-handout",
            b"%PDF-syllabus",
        }
    # The same failed request in full mode, or inside a real task, must stay partial.
    code, _, full = harvest(tmp_path, source, "--download-files")
    assert code == 1
    assert full["coverage"]["scope"]["capture_version"] == 7
    assert full["coverage"]["stop_reason"] == "capture_error"
    source.pages[page] += f'<main><a href="{slides}">Required document</a></main>'
    code, _, failed = harvest(tmp_path, source, "--assignments-only", "--download-files")
    assert code == 1
    assert failed["coverage"]["remaining_urls"] == [source.url + page]
