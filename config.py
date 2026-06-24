"""Central configuration for the browser-automation agent.

All tunables come from environment variables (loaded from a local `.env` file
if present) so nothing is hard-coded and no secrets live in source control.
"""

from __future__ import annotations

import os
from dataclasses import dataclass

from dotenv import load_dotenv

# Load variables from a `.env` file in the project root, if one exists.
load_dotenv()


def _get_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _get_int(name: str, default: int) -> int:
    raw = os.getenv(name)
    try:
        return int(raw) if raw is not None else default
    except ValueError:
        return default


@dataclass(frozen=True)
class Settings:
    """Immutable snapshot of the agent's runtime configuration."""

    # AWS / Bedrock
    aws_region: str
    model_id: str

    # Task
    target_url: str
    name_value: str
    description_value: str

    # Agent behaviour
    headless: bool
    max_steps: int
    viewport_width: int
    viewport_height: int
    save_screenshots: bool

    @classmethod
    def from_env(cls) -> "Settings":
        return cls(
            aws_region=os.getenv("AWS_REGION", "us-east-1"),
            model_id=os.getenv("BEDROCK_MODEL_ID", "amazon.nova-pro-v1:0"),
            target_url=os.getenv(
                "TARGET_URL",
                "https://ui.shadcn.com/docs/forms/react-hook-form",
            ),
            name_value=os.getenv("NAME_VALUE", "Pratyush Mohanty"),
            description_value=os.getenv(
                "DESCRIPTION_VALUE",
                "Hey there, I am an autonomous browser automation agent, built using Playwright and I use AWS Bedrock - Amazon Nova Pro model .",
            ),
            headless=_get_bool("HEADLESS", False),
            max_steps=_get_int("MAX_STEPS", 30),
            viewport_width=_get_int("VIEWPORT_WIDTH", 1280),
            viewport_height=_get_int("VIEWPORT_HEIGHT", 900),
            save_screenshots=_get_bool("SAVE_SCREENSHOTS", True),
        )


settings = Settings.from_env()
