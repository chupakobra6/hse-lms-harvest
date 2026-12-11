import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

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
    context = SimpleNamespace(request=SimpleNamespace(get=get))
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

    results = asyncio.run(
        download_files(
            object(),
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
    incomplete = {"path": "files/aa/hash"}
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
