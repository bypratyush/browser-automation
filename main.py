"""Entry point: wire configuration, tools, and the Nova agent together.

Run with:  python main.py
"""

from __future__ import annotations

import logging
import sys
from pathlib import Path

from agent import NovaAgent
from config import settings
from tools import BrowserTools


def setup_logging() -> None:
    """Log to both the console and a timestamped-ish file under ./logs."""
    Path("logs").mkdir(exist_ok=True)
    fmt = "%(asctime)s | %(levelname)-7s | %(name)s | %(message)s"
    logging.basicConfig(
        level=logging.INFO,
        format=fmt,
        handlers=[
            logging.StreamHandler(sys.stdout),
            logging.FileHandler("logs/agent.log", mode="w", encoding="utf-8"),
        ],
    )
    # boto3/botocore are very chatty at INFO — keep them at WARNING.
    for noisy in ("boto3", "botocore", "urllib3"):
        logging.getLogger(noisy).setLevel(logging.WARNING)


def build_goal() -> str:
    """Compose the natural-language goal handed to the agent."""
    return (
        "Your task is to fill out the form on a web page.\n\n"
        f"Steps:\n"
        f"1. Open the browser.\n"
        f"2. Navigate to: {settings.target_url}\n"
        f"3. Take a screenshot to see the page. The form has a single-line text "
        f"input for a title/name (it may be labelled 'Name', 'Username', or "
        f"'Bug Title') and a multi-line 'Description' text area. You may need to "
        f"scroll down to reach the form.\n"
        f"4. Fill the title/name text input with exactly: \"{settings.name_value}\"\n"
        f"5. Fill the Description text area with exactly: \"{settings.description_value}\"\n"
        f"6. Verify with a screenshot, then call report_done.\n\n"
        "Click a field's listed centre coordinates to focus it before typing."
    )


def main() -> int:
    setup_logging()
    log = logging.getLogger("agent")

    log.info("Starting browser-automation agent")
    log.info("Model: %s  |  Region: %s", settings.model_id, settings.aws_region)
    log.info("Target: %s", settings.target_url)

    tools = BrowserTools(
        headless=settings.headless,
        viewport_width=settings.viewport_width,
        viewport_height=settings.viewport_height,
        save_screenshots=settings.save_screenshots,
    )

    exit_code = 0
    try:
        agent = NovaAgent(
            tools,
            region=settings.aws_region,
            model_id=settings.model_id,
        )
        result = agent.run(build_goal(), max_steps=settings.max_steps)
        log.info("=" * 70)
        log.info("RESULT: %s", result)
        log.info("=" * 70)
    except KeyboardInterrupt:
        log.warning("Interrupted by user.")
        exit_code = 130
    except Exception as exc:  # noqa: BLE001 — top-level guard for a clean message
        log.exception("Agent run failed: %s", exc)
        exit_code = 1
    finally:
        tools.close()

    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
