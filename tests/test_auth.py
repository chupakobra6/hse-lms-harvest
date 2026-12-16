import asyncio
from unittest.mock import Mock

from playwright.async_api import Page

from hse_lms_harvest.auth import HSE_SSO_LOGIN_SELECTORS, maybe_click_hse_sso_login
from hse_lms_harvest.debug import RunLogger


class FakeLocator:
    def __init__(self, *, visible: bool = False) -> None:
        self.visible = visible
        self.clicked = False

    @property
    def first(self) -> "FakeLocator":
        return self

    async def count(self) -> int:
        return 1 if self.visible else 0

    async def is_visible(self, timeout: int) -> bool:
        return self.visible

    async def click(self, timeout: int) -> None:
        self.clicked = True


def login_page(visible_selector: str | None) -> tuple[Mock, dict[str, FakeLocator]]:
    locators = {
        selector: FakeLocator(visible=selector == visible_selector)
        for selector in HSE_SSO_LOGIN_SELECTORS
    }
    page = Mock(spec_set=Page)
    page.locator.side_effect = locators.__getitem__
    return page, locators


def test_maybe_click_hse_sso_login_clicks_elk_button() -> None:
    page, locators = login_page('button:has-text("Войти через ЕЛК")')
    logger = Mock(spec_set=RunLogger)

    clicked = asyncio.run(maybe_click_hse_sso_login(page, logger))

    assert clicked is True
    assert locators['button:has-text("Войти через ЕЛК")'].clicked is True
    page.wait_for_load_state.assert_awaited_once()
    logger.log.assert_called_once_with("auto-login clicked HSE SSO login")


def test_maybe_click_hse_sso_login_ignores_page_without_elk_button() -> None:
    page, locators = login_page(None)
    logger = Mock(spec_set=RunLogger)

    clicked = asyncio.run(maybe_click_hse_sso_login(page, logger))

    assert clicked is False
    assert {call.args[0] for call in page.locator.call_args_list} == set(HSE_SSO_LOGIN_SELECTORS)
    assert not any(locator.clicked for locator in locators.values())
    logger.log.assert_not_called()
