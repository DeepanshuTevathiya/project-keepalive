"""Open each configured demo app and wake it when necessary."""

from __future__ import annotations

import json
import re
import sys
import time
from pathlib import Path
from typing import Any

from playwright.sync_api import Page, TimeoutError as PlaywrightTimeoutError, sync_playwright


ROOT = Path(__file__).resolve().parent
PROJECTS_FILE = ROOT / "projects.json"
NAVIGATION_TIMEOUT_MS = 60_000
LOAD_STATE_TIMEOUT_MS = 15_000
WAKE_TIMEOUT_SECONDS = 90
WAKE_BUTTON_GRACE_SECONDS = 15
WAKE_CLICK_COOLDOWN_SECONDS = 15
MAX_RETRIES = 2
STREAMLIT_WAKE_PATTERNS = re.compile(
    r"yes,?\s*get this app back up!?|get this app back up|wake up|restart|relaunch",
    re.IGNORECASE,
)
HF_WAKE_PATTERNS = re.compile(
    r"restart this space|wake up|relaunch|^\s*restart\s*$",
    re.IGNORECASE,
)
UNAVAILABLE_MARKERS = (
    "application error",
    "404 not found",
    "page not found",
    "temporarily unavailable",
    "failed to load",
)


def _body_text(target: Any) -> str:
    try:
        return target.locator("body").inner_text(timeout=5_000).lower()
    except Exception:
        return ""


def _is_sleeping(page: Page, project_type: str) -> bool:
    text = _body_text(page.main_frame)
    if project_type == "streamlit":
        return any(
            marker in text
            for marker in (
                "this app has gone to sleep",
                "this app is sleeping",
                "app is sleeping",
                "app is asleep",
                "get this app back up",
            )
        )
    return (
        "space is sleeping" in text
        or "space is asleep" in text
        or "sleeping due to inactivity" in text
        or bool(re.search(r"\bsleeping\b", text))
    )


def _page_has_error(page: Page) -> bool:
    text = _body_text(page.main_frame)
    return any(marker in text for marker in UNAVAILABLE_MARKERS)


def _has_streamlit_app(page: Page) -> bool:
    # Streamlit Community Cloud renders the running app inside a child iframe.
    for frame in page.frames:
        try:
            app_container = frame.locator('[data-testid="stAppViewContainer"]')
            if app_container.count() > 0 and app_container.first.is_visible():
                return True
        except Exception:
            continue
    return False


def _click_wake_control(page: Page, project_type: str) -> bool:
    pattern = STREAMLIT_WAKE_PATTERNS if project_type == "streamlit" else HF_WAKE_PATTERNS
    for frame in page.frames:
        try:
            buttons = frame.get_by_role("button")
            count = buttons.count()
        except Exception:
            continue
        for index in range(count):
            button = buttons.nth(index)
            try:
                if not button.is_visible():
                    continue
                label = button.inner_text(timeout=2_000)
                if pattern.search(label):
                    button.click(timeout=10_000)
                    return True
            except Exception:
                continue
    return False


def _wait_for_streamlit(page: Page) -> None:
    deadline = time.monotonic() + WAKE_TIMEOUT_SECONDS
    sleeping_since: float | None = None
    last_click_at: float | None = None

    while time.monotonic() < deadline:
        if _has_streamlit_app(page):
            return
        if _page_has_error(page):
            raise RuntimeError("the Streamlit URL returned an error page")

        now = time.monotonic()
        if _is_sleeping(page, "streamlit"):
            if sleeping_since is None:
                sleeping_since = now
            if last_click_at is None or (now - last_click_at >= WAKE_CLICK_COOLDOWN_SECONDS):
                if _click_wake_control(page, "streamlit"):
                    last_click_at = now
                elif last_click_at is None and (now - sleeping_since >= WAKE_BUTTON_GRACE_SECONDS):
                    raise RuntimeError("sleeping message found, but no wake-up button was available")

        page.wait_for_timeout(2_000)

    raise RuntimeError(f"Streamlit app content did not finish loading within {WAKE_TIMEOUT_SECONDS} seconds")


def _wait_for_huggingface(page: Page) -> None:
    deadline = time.monotonic() + WAKE_TIMEOUT_SECONDS
    last_click_at: float | None = None

    while time.monotonic() < deadline:
        if _page_has_error(page):
            raise RuntimeError("the Hugging Face URL returned an error page")

        if not _body_text(page.main_frame):
            page.wait_for_timeout(2_000)
            continue

        now = time.monotonic()
        if _is_sleeping(page, "huggingface"):
            if last_click_at is None or (now - last_click_at >= WAKE_CLICK_COOLDOWN_SECONDS):
                if _click_wake_control(page, "huggingface"):
                    last_click_at = now
            page.wait_for_timeout(2_000)
            continue

        return

    raise RuntimeError(f"the huggingface app still shows a sleeping state after {WAKE_TIMEOUT_SECONDS} seconds")


def _check_project(page: Page, project: dict[str, str]) -> None:
    project_type = project["type"]
    response = page.goto(project["url"], wait_until="domcontentloaded", timeout=NAVIGATION_TIMEOUT_MS)
    if response is not None and response.status in {404, 410}:
        raise RuntimeError(f"HTTP {response.status} returned by {project['url']}")

    try:
        page.wait_for_load_state("load", timeout=LOAD_STATE_TIMEOUT_MS)
    except PlaywrightTimeoutError:
        pass

    if project_type == "streamlit":
        _wait_for_streamlit(page)
    else:
        _wait_for_huggingface(page)


def _load_projects() -> list[dict[str, str]]:
    with PROJECTS_FILE.open(encoding="utf-8") as file:
        data: Any = json.load(file)
    if not isinstance(data, list):
        raise ValueError("projects.json must contain a list of project objects")

    projects: list[dict[str, str]] = []
    for index, project in enumerate(data, start=1):
        if not isinstance(project, dict):
            raise ValueError(f"project {index} must be an object")
        if not all(isinstance(project.get(key), str) for key in ("name", "url", "type")):
            raise ValueError(f"project {index} must contain string name, url, and type fields")
        if project["type"] not in {"streamlit", "huggingface"}:
            raise ValueError(f"project {index} has unsupported type {project['type']!r}")
        projects.append({"name": project["name"], "url": project["url"], "type": project["type"]})
    return projects


def main() -> int:
    try:
        projects = _load_projects()
    except (OSError, json.JSONDecodeError, ValueError) as error:
        print(f"Configuration error: {error}", file=sys.stderr)
        return 1

    failures = 0
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True)
        try:
            for project in projects:
                started = time.monotonic()
                error_message = ""
                succeeded = False
                for attempt in range(1, MAX_RETRIES + 2):
                    page = browser.new_page()
                    try:
                        _check_project(page, project)
                        succeeded = True
                        break
                    except Exception as error:  # Keep checking the remaining projects.
                        error_message = str(error)
                    finally:
                        page.close()

                elapsed = time.monotonic() - started
                if succeeded:
                    print(f"{project['name']}: OK ({elapsed:.1f}s)")
                else:
                    failures += 1
                    print(f"{project['name']}: FAILED ({elapsed:.1f}s) - {error_message}")
        finally:
            browser.close()

    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
