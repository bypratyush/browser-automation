"""Browser automation tools — thin, well-logged wrappers around Playwright.

This module is deliberately "dumb": every method performs one concrete browser
action and reports what happened. All decision-making lives in the agent
(`agent.py`). Each tool maps 1:1 to a capability required by the assignment:

    open_browser, navigate_to_url, take_screenshot, click_on_screen(x, y),
    double_click(x, y), send_keys, scroll

Design notes
------------
* The browser is launched with ``device_scale_factor=1`` and screenshots are
  taken of the *viewport only*. This makes screenshot pixels map 1:1 to mouse
  coordinates, so coordinates the vision model reads off a screenshot can be
  clicked directly — no scaling math.
* ``click_on_screen`` performs a transparent **DOM-grounding snap**: if the
  requested point is on (or very near) a form field, the click is nudged to
  that element's exact centre. This corrects small vision drift while keeping
  the coordinate-based interface the assignment asks for.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Optional

from playwright.sync_api import (
    Page,
    Playwright,
    TimeoutError as PlaywrightTimeoutError,
    sync_playwright,
)

logger = logging.getLogger("agent.tools")

# JavaScript run inside the page to ground a click on the nearest form field.
# Returns the snapped centre coordinates when a field is found within range.
_SNAP_JS = """
([x, y]) => {
  const isField = (e) =>
    e && (e.tagName === 'INPUT' || e.tagName === 'TEXTAREA' || e.isContentEditable);

  // 1. Is the requested point already on a field?
  const direct = document.elementFromPoint(x, y);
  if (isField(direct)) {
    const r = direct.getBoundingClientRect();
    return { snapped: true, x: r.left + r.width / 2, y: r.top + r.height / 2,
             tag: direct.tagName, reason: 'direct-hit' };
  }

  // 2. Otherwise snap to the closest visible field within a tolerance.
  const fields = Array.from(
    document.querySelectorAll('input, textarea, [contenteditable="true"]')
  );
  let best = null, bestDist = Infinity;
  for (const f of fields) {
    const r = f.getBoundingClientRect();
    if (r.width === 0 || r.height === 0) continue;          // skip hidden
    if (r.bottom < 0 || r.top > window.innerHeight) continue; // skip off-screen
    const cx = r.left + r.width / 2, cy = r.top + r.height / 2;
    const d = Math.hypot(cx - x, cy - y);
    if (d < bestDist) { bestDist = d; best = { x: cx, y: cy, tag: f.tagName }; }
  }
  if (best && bestDist <= 120) {
    return { snapped: true, x: best.x, y: best.y, tag: best.tag,
             reason: 'nearest-field', dist: Math.round(bestDist) };
  }
  return { snapped: false, x, y };
}
"""


# JavaScript that (1) outlines every visible interactive field with a numbered
# red box (a "Set-of-Marks" overlay) and (2) returns each field's label and
# exact viewport-centre coordinates. This grounds the vision model in real DOM
# coordinates instead of relying on it to estimate pixels from the screenshot.
_MARK_JS = """
() => {
  const MARK_ID = '__agent_marks__';
  const existing = document.getElementById(MARK_ID);
  if (existing) existing.remove();

  // Clear any stale marks from a previous capture, then re-number below.
  document.querySelectorAll('[data-agent-mark]').forEach(
    (e) => e.removeAttribute('data-agent-mark')
  );

  const overlay = document.createElement('div');
  overlay.id = MARK_ID;
  overlay.style.cssText =
    'position:fixed;top:0;left:0;width:0;height:0;z-index:2147483647;pointer-events:none;';
  document.body.appendChild(overlay);

  const selector =
    'input:not([type=hidden]):not([type=submit]):not([type=button]),' +
    'textarea, select, [contenteditable="true"]';
  const fields = [];
  let i = 0;
  for (const el of document.querySelectorAll(selector)) {
    const r = el.getBoundingClientRect();
    if (r.width === 0 || r.height === 0) continue;            // hidden
    if (r.bottom <= 0 || r.top >= window.innerHeight) continue; // off-screen
    i++;
    el.setAttribute('data-agent-mark', String(i));  // stable handle for click_field

    // Best-effort human label: associated <label>, aria-label, placeholder, name.
    let label = '';
    if (el.id) {
      const lab = document.querySelector('label[for="' + CSS.escape(el.id) + '"]');
      if (lab) label = lab.innerText.trim();
    }
    if (!label)
      label = el.getAttribute('aria-label') || el.getAttribute('placeholder') ||
              el.getAttribute('name') || el.tagName.toLowerCase();

    const box = document.createElement('div');
    box.style.cssText =
      'position:fixed;box-sizing:border-box;border:2px solid #e11d48;' +
      `left:${r.left}px;top:${r.top}px;width:${r.width}px;height:${r.height}px;`;
    const tag = document.createElement('div');
    tag.textContent = i;
    tag.style.cssText =
      'position:fixed;background:#e11d48;color:#fff;font:bold 12px sans-serif;' +
      `padding:0 4px;border-radius:3px;left:${r.left}px;top:${Math.max(0, r.top - 16)}px;`;
    overlay.appendChild(box);
    overlay.appendChild(tag);

    fields.push({
      index: i,
      tag: el.tagName.toLowerCase(),
      label: String(label).slice(0, 60),
      x: Math.round(r.left + r.width / 2),
      y: Math.round(r.top + r.height / 2),
    });
  }
  return fields;
}
"""

_UNMARK_JS = "() => { const m = document.getElementById('__agent_marks__'); if (m) m.remove(); }"


class ToolError(Exception):
    """Raised when a tool cannot complete its action."""


class BrowserTools:
    """Owns the Playwright browser lifecycle and exposes the agent's tools."""

    def __init__(
        self,
        *,
        headless: bool = False,
        viewport_width: int = 1280,
        viewport_height: int = 900,
        save_screenshots: bool = True,
        screenshot_dir: str = "screenshots",
    ) -> None:
        self.headless = headless
        self.viewport = {"width": viewport_width, "height": viewport_height}
        self.save_screenshots = save_screenshots
        self.screenshot_dir = Path(screenshot_dir)
        self._shot_counter = 0
        # Populated by take_screenshot: the interactive fields visible in the
        # most recent capture, each with its exact centre coordinates.
        self.last_fields: list[dict] = []

        self._pw: Optional[Playwright] = None
        self._browser = None
        self._context = None
        self.page: Optional[Page] = None

    # ── lifecycle ────────────────────────────────────────────────────────────

    def open_browser(self) -> str:
        """Launch a Chromium instance and open a blank page."""
        if self.page is not None:
            return "Browser is already open."

        logger.info("Launching Chromium (headless=%s)…", self.headless)
        self._pw = sync_playwright().start()
        self._browser = self._pw.chromium.launch(headless=self.headless)
        # device_scale_factor=1 keeps screenshot pixels == CSS pixels == mouse coords.
        self._context = self._browser.new_context(
            viewport=self.viewport, device_scale_factor=1
        )
        self.page = self._context.new_page()
        self.page.set_default_timeout(15_000)
        msg = (
            f"Browser launched. Viewport is {self.viewport['width']}x"
            f"{self.viewport['height']} px (origin top-left)."
        )
        logger.info(msg)
        return msg

    def close(self) -> None:
        """Tear down the browser. Safe to call multiple times."""
        logger.info("Closing browser…")
        for closer in (
            getattr(self._context, "close", None),
            getattr(self._browser, "close", None),
            getattr(self._pw, "stop", None),
        ):
            try:
                if closer:
                    closer()
            except Exception as exc:  # best-effort cleanup
                logger.debug("Ignoring error during close: %s", exc)
        self._pw = self._browser = self._context = self.page = None

    # ── navigation ───────────────────────────────────────────────────────────

    def navigate_to_url(self, url: str) -> str:
        """Point the browser at ``url`` and wait for the DOM to be ready."""
        self._require_page()
        logger.info("Navigating to %s", url)
        try:
            self.page.goto(url, wait_until="domcontentloaded")
            # Give client-rendered React content a moment to paint.
            self.page.wait_for_timeout(1500)
        except PlaywrightTimeoutError as exc:
            raise ToolError(f"Timed out loading {url}: {exc}") from exc
        title = self.page.title()
        msg = f"Loaded '{title}' ({url})."
        logger.info(msg)
        return msg

    # ── perception ───────────────────────────────────────────────────────────

    def take_screenshot(self) -> bytes:
        """Capture the current viewport as PNG bytes.

        Visible interactive fields are outlined with numbered red boxes
        (Set-of-Marks) and recorded in ``self.last_fields`` with their exact
        centre coordinates, so the agent can click ground-truth pixels instead
        of estimating them from the image. The overlay is removed immediately
        after capture so it never interferes with subsequent actions.
        """
        self._require_page()
        try:
            self.last_fields = self.page.evaluate(_MARK_JS) or []
        except Exception as exc:  # never let marking break perception
            logger.debug("Field marking failed (%s); capturing unmarked.", exc)
            self.last_fields = []
        png = self.page.screenshot(type="png")  # viewport only (not full_page)
        try:
            self.page.evaluate(_UNMARK_JS)
        except Exception:
            pass
        if self.last_fields:
            logger.info(
                "Detected %d field(s): %s",
                len(self.last_fields),
                ", ".join(
                    f"[{f['index']}] {f['label']!r}@({f['x']},{f['y']})"
                    for f in self.last_fields
                ),
            )
        if self.save_screenshots:
            self.screenshot_dir.mkdir(exist_ok=True)
            self._shot_counter += 1
            path = self.screenshot_dir / f"step_{self._shot_counter:02d}.png"
            path.write_bytes(png)
            logger.info("Screenshot captured (%d bytes) -> %s", len(png), path)
        else:
            logger.info("Screenshot captured (%d bytes)", len(png))
        return png

    # ── actions ──────────────────────────────────────────────────────────────

    def click_on_screen(self, x: float, y: float) -> str:
        """Left-click at viewport coordinate (x, y), snapping to a nearby field."""
        self._require_page()
        cx, cy = self._snap(x, y)
        self.page.mouse.click(cx, cy)
        self.page.wait_for_timeout(300)
        active = self._active_element_summary()
        msg = f"Clicked at ({cx:.0f}, {cy:.0f}). Focused element: {active}."
        logger.info(msg)
        return msg

    def click_field(self, index: int) -> str:
        """Click (focus) a detected field by its number from the last screenshot.

        This is the most reliable way to focus a form field: it uses the exact
        DOM-computed centre of the numbered box, so there is no coordinate
        guesswork. ``index`` refers to the red-box numbers in the most recent
        ``take_screenshot``.
        """
        self._require_page()
        match = next((f for f in self.last_fields if f["index"] == index), None)
        if match is None:
            available = ", ".join(str(f["index"]) for f in self.last_fields) or "none"
            raise ToolError(
                f"No field numbered {index}. Available field numbers: {available}. "
                "Take a fresh screenshot to refresh the field list."
            )
        # Locate by the stable attribute set during marking. Playwright scrolls
        # the element into view and clicks its true centre — this handles fields
        # whose centre was below the fold and guarantees a real focus.
        locator = self.page.locator(f'[data-agent-mark="{index}"]')
        if locator.count() == 0:
            raise ToolError(
                f"Field [{index}] is no longer on the page. Take a fresh screenshot."
            )
        locator.scroll_into_view_if_needed()
        locator.click()
        self.page.wait_for_timeout(300)
        active = self._active_element_summary()
        box = locator.bounding_box() or {}
        cx = box.get("x", 0) + box.get("width", 0) / 2
        cy = box.get("y", 0) + box.get("height", 0) / 2
        msg = (
            f"Clicked field [{index}] '{match['label']}' at "
            f"({cx:.0f}, {cy:.0f}). Focused element: {active}."
        )
        logger.info(msg)
        return msg

    def double_click(self, x: float, y: float) -> str:
        """Double-click at viewport coordinate (x, y), snapping to a nearby field."""
        self._require_page()
        cx, cy = self._snap(x, y)
        self.page.mouse.dblclick(cx, cy)
        self.page.wait_for_timeout(300)
        msg = f"Double-clicked at ({cx:.0f}, {cy:.0f})."
        logger.info(msg)
        return msg

    def send_keys(self, text: str) -> str:
        """Type ``text`` into the currently focused element."""
        self._require_page()
        active = self._active_element_summary()
        if active == "none":
            raise ToolError(
                "No element is focused — click a field before sending keys."
            )
        self.page.keyboard.type(text, delay=20)
        self.page.wait_for_timeout(200)
        preview = text if len(text) <= 60 else text[:57] + "…"
        msg = f"Typed '{preview}' into focused element ({active})."
        logger.info(msg)
        return msg

    def scroll(self, direction: str = "down", amount: int = 400) -> str:
        """Scroll the page vertically. ``direction`` is 'down' or 'up'."""
        self._require_page()
        delta = amount if direction.lower() == "down" else -amount
        self.page.mouse.wheel(0, delta)
        self.page.wait_for_timeout(300)
        msg = f"Scrolled {direction} by {abs(delta)} px."
        logger.info(msg)
        return msg

    # ── helpers ──────────────────────────────────────────────────────────────

    def _snap(self, x: float, y: float) -> tuple[float, float]:
        """Apply the DOM-grounding snap, returning the coordinates to click."""
        try:
            result = self.page.evaluate(_SNAP_JS, [x, y])
        except Exception as exc:  # never let grounding break a click
            logger.debug("Snap evaluation failed (%s); using raw coords.", exc)
            return x, y
        if result.get("snapped"):
            logger.info(
                "DOM-grounding: snapped (%.0f, %.0f) -> (%.0f, %.0f) "
                "[%s, %s]",
                x, y, result["x"], result["y"],
                result.get("tag"), result.get("reason"),
            )
            return result["x"], result["y"]
        logger.info("DOM-grounding: no field near (%.0f, %.0f); clicking raw.", x, y)
        return x, y

    def _active_element_summary(self) -> str:
        """Return a short description of the currently focused element."""
        try:
            return self.page.evaluate(
                """() => {
                    const el = document.activeElement;
                    if (!el || el === document.body) return 'none';
                    const id = el.id ? '#' + el.id : '';
                    const name = el.getAttribute && el.getAttribute('name');
                    return el.tagName.toLowerCase() + id +
                           (name ? `[name=${name}]` : '');
                }"""
            )
        except Exception:
            return "unknown"

    def _require_page(self) -> None:
        if self.page is None:
            raise ToolError("Browser is not open. Call open_browser first.")

    # context-manager sugar so callers can use `with BrowserTools(...) as tools:`
    def __enter__(self) -> "BrowserTools":
        return self

    def __exit__(self, *exc) -> None:
        self.close()
