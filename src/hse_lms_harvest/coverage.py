from __future__ import annotations

import argparse
from typing import Literal, NotRequired, TypedDict

from .model import PageCapture
from .netology import is_netology_url
from .privacy import redact_url, strip_fragment
from .smart_lms import MAX_AGE_DAYS, detail_due

CAPTURE_VERSION = 7
MOODLE_ASSIGNMENTS_CAPTURE_VERSION = 8
COVERAGE_VERSION = 1


class ResumeCoverage(TypedDict):
    version: int
    status: Literal["complete", "partial", "unknown"]
    scope: dict[str, object]
    confirmed_urls: list[str]
    remaining_urls: list[str]
    deferred_urls: NotRequired[list[str]]


class Coverage(ResumeCoverage):
    stop_reason: str
    detail_refresh_due_at: NotRequired[str]
    detail_max_age_hours: NotRequired[int]


def capture_contract(args: argparse.Namespace) -> dict[str, object]:
    """Settings that change extracted HTML, independently of attachment policy."""
    return {
        "capture_version": (
            MOODLE_ASSIGNMENTS_CAPTURE_VERSION
            if getattr(args, "assignments_only", False) and not is_netology_url(args.url)
            else CAPTURE_VERSION
        ),
        **({"forum_year": args.forum_year} if getattr(args, "forum_year", None) else {}),
        "catalog_year": getattr(args, "catalog_year", None),
        "course_gradebook": getattr(args, "course_gradebook", False),
        "open_netology_assignments": getattr(args, "open_netology_assignments", False),
        **{
            name: getattr(args, name)
            for name in (
                "visit_action_pages",
                "allow_state_changes",
                "load_page_assets",
                "network_idle_timeout_ms",
                "course_network_idle_timeout_ms",
            )
        },
    }


def coverage_scope(args: argparse.Namespace, start_url: str) -> dict[str, object]:
    return {
        "source_url": redact_url(strip_fragment(start_url)),
        **capture_contract(args),
        "assignments_only": getattr(args, "assignments_only", False),
        **{
            name: getattr(args, name)
            for name in (
                "include_external",
                "download_files",
                "download_media",
                "skip_lms_file_server",
                "max_file_mb",
            )
        },
    }


def page_confirmed(page: PageCapture) -> bool:
    return not page.errors and not any(item.startswith("ERROR ") for item in page.downloaded_files)


def make_coverage(
    args: argparse.Namespace,
    start_url: str,
    pages: list[PageCapture],
    remaining: list[str],
    *,
    stop_reason: str = "",
) -> Coverage:
    failed = [strip_fragment(page.url) for page in pages if not page_confirmed(page)]
    pending = list(dict.fromkeys([*map(strip_fragment, remaining), *failed]))
    trusted = args.page_cache == "trust" or (args.download_files and args.trust_file_cache)
    status = "unknown" if trusted else "partial" if pending or stop_reason else "complete"
    deferred = {
        strip_fragment(p.url): due
        for p in pages
        if getattr(args, "smart_lms_incremental", False)
        and page_confirmed(p)
        and (due := detail_due(p))
    }
    coverage: Coverage = {
        "version": COVERAGE_VERSION,
        "status": status,
        "scope": coverage_scope(args, start_url),
        "confirmed_urls": []
        if trusted
        else [
            strip_fragment(page.url)
            for page in pages
            if page_confirmed(page) and strip_fragment(page.url) not in deferred
        ],
        "remaining_urls": pending,
        "stop_reason": "unverified_cache"
        if trusted
        else (
            stop_reason or ("capture_error" if failed else "max_pages" if pending else "exhausted")
        ),
    }
    if deferred:
        coverage["deferred_urls"] = list(deferred)
        coverage["detail_refresh_due_at"] = min(deferred.values()).isoformat()
        coverage["detail_max_age_hours"] = MAX_AGE_DAYS * 24
    return coverage
