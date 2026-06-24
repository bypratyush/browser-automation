"""Deterministic integration test of the BrowserTools layer.

This exercises every required tool against the live target page and asserts the
form actually ends up filled — WITHOUT calling Amazon Nova / Bedrock, so it costs
no tokens and is safe to run repeatedly (e.g. before a demo or a commit).

It complements the live, LLM-driven run (`python main.py`): that proves the agent
*reasons* correctly; this proves the *mechanics* work regardless of the model.

Run:  .venv/bin/python test_tools.py
"""

from __future__ import annotations

import sys

from config import settings
from tools import BrowserTools

_failures: list[str] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}{(' — ' + detail) if detail else ''}")
    if not ok:
        _failures.append(name)


def read_form_values(tools: BrowserTools) -> dict[str, str]:
    """Read every named input/textarea value straight from the DOM."""
    pairs = tools.page.evaluate(
        """() => Array.from(document.querySelectorAll('input[name], textarea[name]'))
                    .map(e => [e.name, e.value])"""
    )
    return {name: value for name, value in pairs}


def main() -> int:
    print(f"Testing BrowserTools against: {settings.target_url}\n")

    with BrowserTools(
        headless=True,
        viewport_width=settings.viewport_width,
        viewport_height=settings.viewport_height,
        save_screenshots=True,
        screenshot_dir="screenshots_test",
    ) as tools:
        # 1. open_browser
        tools.open_browser()
        check("open_browser launches a page", tools.page is not None)

        # 2. navigate_to_url
        nav = tools.navigate_to_url(settings.target_url)
        check("navigate_to_url loads the page", "Loaded" in nav, nav)

        # 3. take_screenshot + Set-of-Marks field detection
        png = tools.take_screenshot()
        check("take_screenshot returns PNG bytes", png[:8] == b"\x89PNG\r\n\x1a\n")
        labels = [f["label"] for f in tools.last_fields]
        check("detects >= 2 form fields", len(tools.last_fields) >= 2, f"found {labels}")

        # 4. click_field + send_keys — fill the title field (mark [1])
        c1 = tools.click_field(1)
        check("click_field(1) focuses a field", "Focused element: none" not in c1, c1)
        tools.send_keys(settings.name_value)

        # 5. click_field + send_keys — fill the description field (mark [2])
        c2 = tools.click_field(2)
        check("click_field(2) focuses a field", "Focused element: none" not in c2, c2)
        tools.send_keys(settings.description_value)

        # 6. read the values back from the DOM and assert they match
        values = read_form_values(tools)
        title_ok = any(settings.name_value in v for v in values.values())
        desc_ok = any(settings.description_value in v for v in values.values())
        check("title field contains NAME_VALUE", title_ok, str(values))
        check("description field contains DESCRIPTION_VALUE", desc_ok)

        # 7. scroll (smoke) — should not raise
        try:
            tools.scroll("up", 200)
            tools.scroll("down", 200)
            check("scroll up/down", True)
        except Exception as exc:  # noqa: BLE001
            check("scroll up/down", False, str(exc))

        # 8. click_on_screen + DOM-grounding snap — refresh marks, click a field
        tools.take_screenshot()
        if tools.last_fields:
            f = tools.last_fields[0]
            res = tools.click_on_screen(f["x"], f["y"])
            check("click_on_screen + snap focuses a field",
                  "Focused element: none" not in res, res)
        else:
            check("click_on_screen + snap focuses a field", False, "no fields after scroll")

        # 9. double_click (smoke) — should not raise
        try:
            if tools.last_fields:
                f = tools.last_fields[0]
                tools.double_click(f["x"], f["y"])
            check("double_click", True)
        except Exception as exc:  # noqa: BLE001
            check("double_click", False, str(exc))

    print()
    if _failures:
        print(f"RESULT: {len(_failures)} FAILURE(S): {_failures}")
        return 1
    print("RESULT: ALL CHECKS PASSED ✓")
    return 0


if __name__ == "__main__":
    sys.exit(main())
