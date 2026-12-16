import asyncio
from unittest.mock import Mock

import pytest
from playwright.async_api import Error as PlaywrightError
from playwright.async_api import Locator, Page, async_playwright
from playwright.async_api import TimeoutError as PlaywrightTimeoutError

from hse_lms_harvest.cli import build_parser
from hse_lms_harvest.netology import (
    is_course_page,
    is_expected_final_page,
    is_netology_url,
    open_assignment_for_reading,
    practice_tests_url,
    prepare_page,
)

START = "https://netology.ru/profile/program/bhebfs-25-abcos-3/schedule"
TASK = "https://netology.ru/profile/program/bhebfs-25-abcos-3/lessons/659457/lesson_items/3552339"


def assignment_page(present: bool, title: str = "Задание: работа") -> Mock:
    page = Mock(spec_set=Page)
    page.title.return_value = title
    button = Mock(spec_set=Locator)
    button.count.return_value = int(present)
    page.get_by_role.return_value = button
    page.locator.return_value.first = Mock(spec_set=Locator)
    return page


def test_netology_module_traversal_never_leaves_selected_module() -> None:
    assert is_netology_url(START)
    assert not is_netology_url(START.replace("https://", "http://"))
    assert is_course_page(TASK, START)
    assert is_course_page(START.removesuffix("schedule") + "execution", START)
    assert not is_course_page(TASK.replace("abcos-3", "ks-3"), START)
    assert not is_course_page("https://netology.ru/profile/9953343", START)
    assert not is_course_page(TASK + "?next=other", START)
    catalog = "https://netology.ru/profile/program/bhebfs-25/schedule/all"
    assert not is_course_page(START, catalog)
    assert not is_course_page(catalog, START)
    test_tab = practice_tests_url(START)
    assert test_tab and is_course_page(test_tab, START)
    assert practice_tests_url(catalog) is None


def test_netology_final_page_stays_in_requested_module_and_view() -> None:
    practice = START.removesuffix("schedule") + "execution"
    assert is_expected_final_page(practice, practice + "/tasks")
    assert is_expected_final_page(TASK, TASK)
    assert not is_expected_final_page(practice, practice.replace("abcos-3", "ks-3") + "/tasks")
    assert not is_expected_final_page(practice, "https://netology.ru/login")
    assert not is_expected_final_page(TASK, START)


def test_starting_assignment_is_explicit_and_never_submits() -> None:
    parser = build_parser()
    assert not parser.parse_args(["harvest", "--url", START]).open_netology_assignments
    assert parser.parse_args(
        ["harvest", "--url", START, "--open-netology-assignments"]
    ).open_netology_assignments
    page = assignment_page(True)
    assert asyncio.run(open_assignment_for_reading(page, TASK))
    page.get_by_role.assert_called_once_with("button", name="Приступить к заданию", exact=True)
    page.get_by_role.return_value.click.assert_awaited_once_with()
    page.locator.assert_called_once_with('[id^="markdown-"]')
    page.locator.return_value.first.wait_for.assert_awaited_once_with(
        state="visible", timeout=15_000
    )
    other = assignment_page(True)
    assert not asyncio.run(open_assignment_for_reading(other, START))
    other.get_by_role.return_value.click.assert_not_awaited()
    started = assignment_page(False)
    assert not asyncio.run(open_assignment_for_reading(started, TASK))
    started.get_by_role.return_value.click.assert_not_awaited()
    quiz = assignment_page(True, title="Тест: итоговый")
    assert not asyncio.run(open_assignment_for_reading(quiz, TASK))
    quiz.get_by_role.return_value.click.assert_not_awaited()


def test_practice_readiness_accepts_loaded_empty_state_but_not_loading() -> None:
    async def check() -> None:
        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch(channel="chrome", headless=True)
            page = await browser.new_page()
            url = START.removesuffix("schedule") + "execution/tasks"

            async def short_wait(expression: str, *, timeout: int) -> None:
                assert timeout == 15_000
                await page.wait_for_function(expression, timeout=200)

            def short_timeout_page(current_url: str) -> Mock:
                view = Mock(spec_set=Page, url=current_url)
                view.wait_for_function.side_effect = short_wait
                return view

            await page.set_content(
                "<title>Практика test</title><main>На данном курсе нет практических заданий</main>"
            )
            await prepare_page(short_timeout_page(url), url)
            await page.set_content("<title>Практика test</title><main>Загрузка</main>")
            with pytest.raises(PlaywrightTimeoutError):
                await prepare_page(short_timeout_page(url), url)
            with pytest.raises(PlaywrightError, match="unexpected page"):
                await prepare_page(short_timeout_page(url.replace("abcos-3", "ks-3")), url)
            with pytest.raises(PlaywrightError, match="unexpected page"):
                await prepare_page(short_timeout_page("https://netology.ru/login"), url)
            tests_url = practice_tests_url(START)
            assert tests_url is not None
            await page.set_content(
                "<title>Практика test</title><main>На данном курсе нет тестов</main>"
            )
            await prepare_page(short_timeout_page(tests_url), tests_url)
            await page.set_content(
                "<title>Практика test</title><main>Ошибка: вкладка недоступна</main>"
            )
            with pytest.raises(PlaywrightTimeoutError):
                await prepare_page(short_timeout_page(tests_url), tests_url)
            await page.route(
                tests_url,
                lambda route: route.fulfill(
                    content_type="text/html; charset=utf-8",
                    body=f'<title>Практика test</title><a href="{TASK}">Итоговый тест</a>',
                ),
            )
            await page.goto(tests_url)
            await prepare_page(short_timeout_page(tests_url), tests_url)
            await browser.close()

    asyncio.run(check())
