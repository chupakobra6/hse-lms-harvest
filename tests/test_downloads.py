import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from playwright.async_api import BrowserContext

from hse_lms_harvest.debug import DiagnosticRecorder, RunLogger, ScreenshotPolicy
from hse_lms_harvest.downloads import (
    cache_entry_can_name_target,
    download_files,
    download_one_file,
    extension_from_metadata,
    is_moodle_fileserver_url,
    metadata_from_cache_entry,
    moodle_resource_file_url,
    should_block_page_resource,
    target_with_metadata_extension,
)
from hse_lms_harvest.file_cache import FileCache, FileMetadata
from hse_lms_harvest.model import Link


def test_extension_from_metadata_prefers_real_course_file_types() -> None:
    assert (
        extension_from_metadata(
            FileMetadata(
                content_type=(
                    "application/vnd.openxmlformats-officedocument.presentationml.presentation"
                )
            )
        )
        == ".pptx"
    )
    assert extension_from_metadata(FileMetadata(content_type="image/vnd.djvu")) == ".djvu"
    assert (
        extension_from_metadata(
            FileMetadata(content_disposition='attachment; filename="task.docx"')
        )
        == ".docx"
    )
    assert (
        extension_from_metadata(
            FileMetadata(content_disposition="attachment; filename*=UTF-8''task%2Epdf")
        )
        == ".pdf"
    )


def test_target_with_metadata_extension_appends_after_title_dots(tmp_path) -> None:
    target = tmp_path / "презентация-02.02"

    fixed = target_with_metadata_extension(
        target,
        FileMetadata(
            content_type="application/vnd.openxmlformats-officedocument.presentationml.presentation"
        ),
    )

    assert fixed.name == "презентация-02.02.pptx"


def test_detects_moodle_fileserver_urls_without_affecting_resource_pages() -> None:
    assert is_moodle_fileserver_url("https://edu.hse.ru/pluginfile.php/1/material.pdf")
    assert is_moodle_fileserver_url("https://edu.hse.ru/webservice/pluginfile.php/1/a.docx")
    assert not is_moodle_fileserver_url("https://edu.hse.ru/mod/resource/view.php?id=1941152")


def test_resource_wrapper_accepts_only_one_same_origin_moodle_file() -> None:
    page = "https://example.test/mod/resource/view.php?id=1"
    file = "/pluginfile.php/7/mod_resource/content/1/guide.pdf"
    html = f'<body id="page-mod-resource-view"><div class="resourceworkaround"><a href="{file}">Guide</a></div></body>'
    assert moodle_resource_file_url(page, html) == "https://example.test" + file
    assert (
        moodle_resource_file_url(page, html.replace("page-mod-resource-view", "page-login-index"))
        is None
    )
    assert (
        moodle_resource_file_url(page, html.replace(file, "https://other.invalid" + file)) is None
    )
    assert moodle_resource_file_url(page, html.replace("<a href", "<a hidden href")) is None
    ambiguous = html.replace(
        "</div>", f'<a href="{file.replace("guide", "other")}">Other</a></div>'
    )
    assert moodle_resource_file_url(page, ambiguous) is None


@pytest.mark.parametrize("skip_file_server", [False, True])
def test_download_reads_resource_wrapper_without_ignoring_the_file_server_opt_out(
    tmp_path, skip_file_server
) -> None:
    source = "https://example.test/mod/resource/view.php?id=1"
    pointer = "https://example.test/pluginfile.php/7/mod_resource/content/1/guide.pdf"
    wrapper = SimpleNamespace(
        ok=True,
        status=200,
        url=source,
        headers={"content-type": "text/html"},
        text=AsyncMock(
            return_value=f'<body id="page-mod-resource-view"><div class="resourceworkaround"><a href="{pointer}">Guide</a></div></body>'
        ),
    )
    pdf = SimpleNamespace(
        ok=True,
        status=200,
        url=pointer,
        headers={"content-type": "application/pdf"},
        body=AsyncMock(return_value=b"%PDF-test"),
    )
    get = AsyncMock(side_effect=[wrapper, pdf])
    context = Mock(spec_set=BrowserContext, request=SimpleNamespace(get=get))
    logger = RunLogger(tmp_path / "harvest.log")
    diagnostics = DiagnosticRecorder(
        tmp_path / "debug", logger, ScreenshotPolicy(mode="off"), dump_mode="off"
    )
    files = tmp_path / "files"
    result = asyncio.run(
        download_one_file(
            context,
            files,
            Link("Guide", source, "file"),
            files / "guide",
            logger,
            False,
            1000,
            0,
            1000,
            False,
            None,
            diagnostics,
            skip_lms_file_server=skip_file_server,
        )
    )
    if skip_file_server:
        assert result.startswith("SKIP lms-file-server:")
        assert get.await_count == 1
    else:
        assert (files / "guide.pdf").read_bytes() == b"%PDF-test"
        assert f"source:{source}" in result
        get.assert_awaited_with(pointer, timeout=1000, max_redirects=0)
    assert not diagnostics.errors


def test_download_files_skips_personal_submission_files(tmp_path) -> None:
    logger = RunLogger(tmp_path / "harvest.log")
    diagnostics = DiagnosticRecorder(
        tmp_path / "debug",
        logger,
        ScreenshotPolicy(mode="off"),
        dump_mode="off",
    )
    url = (
        "https://edu.hse.ru/pluginfile.php/1/assignsubmission_file/"
        "submission_files/2/my-answer.docx"
    )

    context = Mock(spec_set=BrowserContext)
    results = asyncio.run(
        download_files(
            context,
            tmp_path / "files",
            [Link("Мой ответ", url, "file")],
            "https://edu.hse.ru/course/view.php?id=1",
            logger,
            set(),
            False,
            False,
            80,
            1,
            0,
            1000,
            False,
            None,
            diagnostics,
        )
    )

    assert results == []
    assert not context.mock_calls
    assert not (tmp_path / "files").exists()


def test_blocks_heavy_page_assets_by_default() -> None:
    assert should_block_page_resource(
        "image", "https://edu.hse.ru/theme/image.php/logo.png", load_page_assets=False
    )
    assert should_block_page_resource(
        "document", "https://edu.hse.ru/video/lecture.mp4", load_page_assets=False
    )
    assert not should_block_page_resource(
        "document", "https://edu.hse.ru/course/view.php?id=1", load_page_assets=False
    )
    assert not should_block_page_resource(
        "image", "https://edu.hse.ru/theme/image.php/logo.png", load_page_assets=True
    )


def test_metadata_from_cache_entry_supports_trusted_cache_extension() -> None:
    metadata = metadata_from_cache_entry(
        {
            "content_type": "application/pdf",
            "content_disposition": "",
            "content_length": 123,
            "etag": '"v1"',
            "last_modified": "Wed, 13 May 2026 10:00:00 GMT",
        }
    )

    assert metadata.content_type == "application/pdf"
    assert metadata.content_length == 123
    assert target_with_metadata_extension(Path("lecture"), metadata).name == "lecture.pdf"


def test_cache_without_extension_metadata_is_refreshed_instead_of_materialized(
    tmp_path,
) -> None:
    cache = FileCache(tmp_path / "cache")
    incomplete: dict[str, object] = {"path": "files/aa/hash"}
    source = cache.entry_path(incomplete)
    source.parent.mkdir(parents=True)
    source.write_bytes(b"data")

    assert not cache_entry_can_name_target(incomplete, tmp_path / "lecture", cache)
    assert cache_entry_can_name_target(incomplete, tmp_path / "lecture.pdf", cache)
    assert cache_entry_can_name_target(
        {"path": "files/aa/hash", "content_type": "application/pdf"},
        tmp_path / "lecture",
        cache,
    )


def test_course_resources_cache_static_assets_but_revalidate_document_and_data(
    tmp_path, serve_http, no_shader_disk_cache
):
    from collections import Counter
    from http.server import BaseHTTPRequestHandler

    from playwright.async_api import async_playwright

    from hse_lms_harvest.downloads import block_heavy_page_resource, filter_course_resources

    counts = Counter()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            counts[self.path] += 1
            body = {
                "/app.js": (
                    "text/javascript",
                    "fetch('/data').then(r=>r.text()).then(t=>document.title=t)",
                ),
                "/style.css": ("text/css", "body {color:blue}"),
                "/data": ("text/plain", str(counts[self.path])),
            }.get(
                self.path,
                (
                    "text/html",
                    """
                <link rel="stylesheet" href="/style.css">
                <img src="/photo"><script src="/app.js"></script>
            """,
                ),
            )
            self.send_response(200)
            self.send_header("Cache-Control", "public, max-age=3600")
            self.send_header("Content-Type", body[0])
            self.end_headers()
            self.wfile.write(body[1].encode())

        def log_message(self, format, *args):
            pass

    url = serve_http(Handler)
    diagnostics = DiagnosticRecorder(
        tmp_path / "debug", RunLogger(tmp_path / "harvest.log"), ScreenshotPolicy(mode="off")
    )

    async def check():
        async with async_playwright() as playwright:
            context = await playwright.chromium.launch_persistent_context(
                tmp_path / "profile", channel="chrome", headless=True
            )
            await context.route("**/*", block_heavy_page_resource)
            page = context.pages[0]
            await context.unroute("**/*", block_heavy_page_resource)
            await filter_course_resources(page, diagnostics)
            for i, path in enumerate(("/a", "/b", "/a"), 1):
                await page.goto(url + path)
                await page.wait_for_function(
                    "i => document.title === String(i)", arg=i, timeout=2000
                )
            await context.close()

    asyncio.run(check())
    assert counts["/a"] == 2 and counts["/data"] == 3
    assert counts["/style.css"] == counts["/app.js"] == 1
    assert counts["/photo"] == 0
