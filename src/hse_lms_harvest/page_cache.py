from __future__ import annotations

import argparse
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, TypeGuard
from urllib.parse import urlparse

from playwright.async_api import BrowserContext, Page
from playwright.async_api import Error as PlaywrightError

from .coverage import COVERAGE_VERSION, ResumeCoverage, capture_contract, coverage_scope
from .debug import DiagnosticRecorder, RunLogger, safe_url
from .downloads import concise_error, download_files, page_download_links
from .file_cache import FileCache
from .manifest import (
    clone_page_for_reuse,
    latest_manifest_path,
    load_manifest,
    manifest_paths,
    metadata_has_validators,
    metadata_matches,
    page_content_fingerprint,
    pages_from_manifest,
    response_metadata,
)
from .model import PageCapture
from .privacy import strip_fragment
from .smart_lms import CourseIndex


@dataclass
class PageReuseIndex:
    manifest_path: Path
    dump_dir: Path
    pages_by_url: dict[str, PageCapture]
    coverage: ResumeCoverage | None = None
    profile_dir: str = ""

    def get(self, url: str) -> PageCapture | None:
        return self.pages_by_url.get(strip_fragment(url))


def load_page_reuse_index(
    args: argparse.Namespace,
    out_root: Path,
    out_dir: Path,
    logger: RunLogger,
    *,
    resume_scope: dict[str, object] | None = None,
    diagnostics: DiagnosticRecorder | None = None,
) -> PageReuseIndex | None:
    if args.page_cache == "off":
        logger.log("page cache disabled")
        return None

    explicit_resume = getattr(args, "resume_dump", None)
    if explicit_resume or args.reuse_dump:
        reuse_target = Path(explicit_resume or args.reuse_dump).expanduser().resolve()
        manifest_path = (
            reuse_target if reuse_target.name == "manifest.json" else reuse_target / "manifest.json"
        )
        if not manifest_path.is_file():
            raise RuntimeError(f"reuse dump manifest not found: {manifest_path}")
        reuse = _index_manifest(manifest_path, load_manifest(manifest_path))
    elif resume_scope is not None:
        reuse = _load_automatic_resume_index(out_root, out_dir, resume_scope, diagnostics)
    else:
        manifest_path = latest_manifest_path(out_root, exclude=out_dir)
        reuse = (
            _index_manifest(manifest_path, load_manifest(manifest_path)) if manifest_path else None
        )

    if reuse is None:
        logger.log("page cache has no previous manifest")
        return None

    is_resume_checkpoint = (
        (explicit_resume or resume_scope is not None)
        and reuse.coverage is not None
        and reuse.coverage["status"] == "partial"
    )
    if not reuse.pages_by_url and not is_resume_checkpoint:
        logger.log(f"page cache empty in {reuse.manifest_path}")
        return None

    logger.log(f"page cache loaded {len(reuse.pages_by_url)} URLs from {reuse.dump_dir}")
    return reuse


def _index_manifest(manifest_path: Path, manifest: dict[str, Any]) -> PageReuseIndex:
    pages_by_url: dict[str, PageCapture] = {}
    coverage = manifest.get("coverage")
    for page in pages_from_manifest(manifest):
        for url in (page.url, page.final_url):
            key = strip_fragment(url)
            if key:
                pages_by_url.setdefault(key, page)

    return PageReuseIndex(
        manifest_path=manifest_path,
        dump_dir=manifest_path.parent,
        pages_by_url=pages_by_url,
        coverage=coverage if _is_resume_coverage(coverage) else None,
        profile_dir=manifest.get("profile_dir", ""),
    )


def _load_automatic_resume_index(
    out_root: Path,
    out_dir: Path,
    scope: dict[str, object],
    diagnostics: DiagnosticRecorder | None,
) -> PageReuseIndex | None:
    paths: list[tuple[float, Path]] = []
    for path in manifest_paths(out_root):
        if out_dir in path.parents:
            continue
        try:
            paths.append((path.stat().st_mtime, path))
        except OSError as exc:
            _warn_skipped_manifest(diagnostics, path, exc)

    fallback = None
    for _, path in sorted(paths, key=lambda entry: entry[0], reverse=True):
        try:
            manifest = load_manifest(path)
            if not isinstance(manifest, dict):
                raise ValueError("manifest must be a JSON object")
            coverage = manifest.get("coverage")
            matches_scope = (
                isinstance(coverage, dict)
                and coverage.get("version") == COVERAGE_VERSION
                and coverage.get("scope") == scope
                and coverage.get("status") in ("partial", "complete")
            )
            if not matches_scope and fallback is not None:
                continue
            pages = manifest.get("pages", None if matches_scope else [])
            if not isinstance(pages, list) or not all(isinstance(page, dict) for page in pages):
                raise ValueError("manifest pages must be a list of objects")
            reuse = _index_manifest(path, manifest)
            if matches_scope:
                if reuse.coverage is None:
                    raise ValueError("invalid resume coverage")
                if reuse.coverage["status"] == "complete" and not reuse.pages_by_url:
                    raise ValueError("complete manifest contains no pages")
                return reuse
            if reuse.pages_by_url:
                fallback = reuse
        except (OSError, ValueError, TypeError, AttributeError, OverflowError) as exc:
            _warn_skipped_manifest(diagnostics, path, exc)

    # Keep the ordinary page cache available when there is no matching checkpoint.
    return fallback


def _is_resume_coverage(coverage: object) -> TypeGuard[ResumeCoverage]:
    if (
        not isinstance(coverage, dict)
        or type(coverage.get("version")) is not int
        or coverage["version"] != COVERAGE_VERSION
        or coverage.get("status") not in ("partial", "complete")
        or not isinstance(coverage.get("scope"), dict)
    ):
        return False
    seen: set[str] = set()
    for key in ("confirmed_urls", "remaining_urls", "deferred_urls"):
        if key == "deferred_urls" and key not in coverage:
            continue
        urls = coverage.get(key)
        if not isinstance(urls, list) or not all(
            isinstance(url, str) and url.strip() for url in urls
        ):
            return False
        if not seen.isdisjoint(urls):
            return False
        seen.update(urls)
    return True


def _warn_skipped_manifest(
    diagnostics: DiagnosticRecorder | None, path: Path, exc: Exception
) -> None:
    if diagnostics is not None:
        diagnostics.warning(
            "resume_manifest_unreadable",
            "Unreadable or invalid manifest skipped while selecting a resume checkpoint",
            details={"dump": path.parent.name, "exception": type(exc).__name__},
        )


async def maybe_reuse_page(
    context: BrowserContext,
    url: str,
    index: int,
    args: argparse.Namespace,
    reuse: PageReuseIndex | None,
    out_dir: Path,
    logger: RunLogger,
    diagnostics: DiagnosticRecorder,
    *,
    file_cache: FileCache | None = None,
    downloaded_urls: set[str] | None = None,
    course_index: CourseIndex | None = None,
    validation_page: Page | None = None,
) -> PageCapture | None:
    if reuse is None:
        return None

    previous = reuse.get(url)
    if previous is None or previous.errors or previous.capture_contract != capture_contract(args):
        return None

    # Smart LMS stamps dynamic HTML with the response time. A date-only probe
    # would repeat the page request, often after a HEAD timeout. Read it live.
    require_etag = urlparse(url).hostname == "edu.hse.ru"
    previous_metadata = previous.source_metadata
    incremental = getattr(args, "smart_lms_incremental", False)
    if incremental:
        if (
            reuse.coverage is None
            or reuse.coverage["scope"] != coverage_scope(args, args.url)
            or reuse.profile_dir != str(Path(args.profile).expanduser().resolve())
        ):
            return None
        try:
            if course_index is None or not course_index.can_defer(previous, url, datetime.now(UTC)):
                return None
        except (ValueError, OverflowError) as exc:
            diagnostics.warning(
                "smart_lms_invalid_detail",
                "Invalid detail timestamp; reading live",
                page_index=index,
                url=url,
                details={"exception": type(exc).__name__},
            )
            return None
    elif args.page_cache == "validate" and (
        not metadata_has_validators(previous_metadata)
        or (require_etag and not previous_metadata.get("etag"))
    ):
        return None
    if previous.content_fingerprint != page_content_fingerprint(previous):
        return None

    if not incremental and args.page_cache == "validate":
        current_metadata = await fetch_page_head_metadata(
            context,
            url,
            timeout_ms=args.page_head_timeout_ms,
            logger=logger,
            diagnostics=diagnostics,
            page_index=index,
        )
        if current_metadata is None or (require_etag and not current_metadata.get("etag")):
            logger.log(f"[{index}/{args.max_pages}] page cache miss no validators {safe_url(url)}")
            return None
        if not metadata_matches(previous_metadata, current_metadata):
            logger.log(f"[{index}/{args.max_pages}] page cache miss changed {safe_url(url)}")
            return None

    page = clone_page_for_reuse(previous, index=index, reused_from=reuse.dump_dir)
    # HTML validity says nothing about attachment contents. Revalidate files through
    # their own cache; missing blobs are downloaded without repeating browser capture.
    page.downloaded_files = []
    if args.download_files:
        page.downloaded_files = await download_files(
            context,
            out_dir / "files",
            page_download_links(page, assignments_only=getattr(args, "assignments_only", False)),
            args.url,
            logger,
            downloaded_urls if downloaded_urls is not None else set(),
            args.download_media,
            args.skip_lms_file_server,
            args.max_file_mb,
            args.download_concurrency,
            args.file_head_timeout_ms,
            args.file_download_timeout_ms,
            args.trust_file_cache,
            file_cache,
            diagnostics,
            validation_page=validation_page if incremental else None,
        )
    logger.log(f"[{index}/{args.max_pages}] reused page cache {safe_url(url)}")
    diagnostics.event(
        "info",
        "page_cache_reused",
        "Reused page from previous manifest",
        page_index=index,
        url=url,
        details={"mode": args.page_cache, "source": str(reuse.manifest_path)},
    )
    return page


async def fetch_page_head_metadata(
    context: BrowserContext,
    url: str,
    *,
    timeout_ms: int,
    logger: RunLogger,
    diagnostics: DiagnosticRecorder,
    page_index: int,
) -> dict[str, str] | None:
    if timeout_ms <= 0:
        return None
    try:
        response = await context.request.head(url, timeout=timeout_ms)
    except PlaywrightError as exc:
        logger.log(f"page HEAD failed for {safe_url(url)}: {concise_error(exc)}")
        diagnostics.warning(
            "page_head_failed",
            "Page HEAD validation failed; live capture will continue",
            page_index=page_index,
            url=url,
            details={"exception": concise_error(exc)},
        )
    else:
        if response.ok:
            metadata = response_metadata(response.headers)
            if metadata_has_validators(metadata):
                return metadata
            logger.log(f"page HEAD had no validators for {safe_url(url)}")
        else:
            logger.log(f"page HEAD skipped validation status={response.status} {safe_url(url)}")

    try:
        response = await context.request.get(url, timeout=max(timeout_ms, 3_000))
    except PlaywrightError as exc:
        logger.log(f"page GET metadata probe failed for {safe_url(url)}: {concise_error(exc)}")
        diagnostics.warning(
            "page_get_probe_failed",
            "Page GET metadata probe failed; live capture will continue",
            page_index=page_index,
            url=url,
            details={"exception": concise_error(exc)},
        )
        return None
    if not response.ok:
        logger.log(f"page GET metadata probe status={response.status} {safe_url(url)}")
        return None
    metadata = response_metadata(response.headers)
    return metadata if metadata_has_validators(metadata) else None
