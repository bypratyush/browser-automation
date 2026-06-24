"""The reasoning agent: an Amazon Nova (Bedrock) perceive-think-act loop.

The agent is given a goal and a set of tools. On each turn it sees the latest
screenshot, decides on one or more tool calls, and we execute them and feed the
results (text confirmations, or a fresh screenshot image) back. The loop ends
when the model calls ``report_done`` or stops requesting tools.

Bedrock's **Converse API** is used because it exposes both image input and
tool-use (function calling) through a single, model-agnostic interface that
Amazon Nova supports.
"""

from __future__ import annotations

import json
import logging
from typing import Any

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError

from tools import BrowserTools, ToolError

logger = logging.getLogger("agent.brain")


# ── Tool schemas advertised to the model (Converse `toolConfig`) ──────────────
# Each entry mirrors a method on BrowserTools. Descriptions are written *for the
# model* — they are how it decides which tool to call and with what arguments.
TOOL_SPECS: list[dict[str, Any]] = [
    {
        "toolSpec": {
            "name": "open_browser",
            "description": "Launch the web browser. Must be called once before any other action.",
            "inputSchema": {"json": {"type": "object", "properties": {}}},
        }
    },
    {
        "toolSpec": {
            "name": "navigate_to_url",
            "description": "Open a specific URL in the browser. Call after open_browser.",
            "inputSchema": {
                "json": {
                    "type": "object",
                    "properties": {
                        "url": {"type": "string", "description": "The full URL to load."}
                    },
                    "required": ["url"],
                }
            },
        }
    },
    {
        "toolSpec": {
            "name": "take_screenshot",
            "description": (
                "Capture the current browser viewport so you can SEE the page. "
                "Call this after navigating and after each action to verify the result. "
                "The returned image's pixels map 1:1 to click coordinates."
            ),
            "inputSchema": {"json": {"type": "object", "properties": {}}},
        }
    },
    {
        "toolSpec": {
            "name": "click_field",
            "description": (
                "Focus a form field by its NUMBER (the number shown in its red box in "
                "the most recent screenshot). This is the most reliable way to click a "
                "field — it uses the field's exact location, no coordinate guessing. "
                "Always take_screenshot first so the numbers are current."
            ),
            "inputSchema": {
                "json": {
                    "type": "object",
                    "properties": {
                        "index": {
                            "type": "integer",
                            "description": "The field number from the red boxes.",
                        }
                    },
                    "required": ["index"],
                }
            },
        }
    },
    {
        "toolSpec": {
            "name": "click_on_screen",
            "description": (
                "Left-click at pixel coordinate (x, y) in the viewport. Origin (0,0) is "
                "the TOP-LEFT corner. Use this to focus a form field before typing. "
                "Coordinates are automatically snapped to the nearest form field if close."
            ),
            "inputSchema": {
                "json": {
                    "type": "object",
                    "properties": {
                        "x": {"type": "number", "description": "Horizontal pixel from left edge."},
                        "y": {"type": "number", "description": "Vertical pixel from top edge."},
                    },
                    "required": ["x", "y"],
                }
            },
        }
    },
    {
        "toolSpec": {
            "name": "double_click",
            "description": "Double-click at pixel coordinate (x, y). Useful to select existing text in a field.",
            "inputSchema": {
                "json": {
                    "type": "object",
                    "properties": {
                        "x": {"type": "number"},
                        "y": {"type": "number"},
                    },
                    "required": ["x", "y"],
                }
            },
        }
    },
    {
        "toolSpec": {
            "name": "send_keys",
            "description": (
                "Type text into the currently focused element. You MUST click the target "
                "field first so it is focused. Provide the exact text to type."
            ),
            "inputSchema": {
                "json": {
                    "type": "object",
                    "properties": {
                        "text": {"type": "string", "description": "The text to type."}
                    },
                    "required": ["text"],
                }
            },
        }
    },
    {
        "toolSpec": {
            "name": "scroll",
            "description": "Scroll the page vertically to reveal hidden content.",
            "inputSchema": {
                "json": {
                    "type": "object",
                    "properties": {
                        "direction": {"type": "string", "enum": ["up", "down"]},
                        "amount": {"type": "number", "description": "Pixels to scroll (default 400)."},
                    },
                    "required": ["direction"],
                }
            },
        }
    },
    {
        "toolSpec": {
            "name": "report_done",
            "description": (
                "Call this ONCE the task is fully complete (both the Name and Description "
                "fields are filled with the requested values, verified via a screenshot)."
            ),
            "inputSchema": {
                "json": {
                    "type": "object",
                    "properties": {
                        "summary": {"type": "string", "description": "What was accomplished."}
                    },
                    "required": ["summary"],
                }
            },
        }
    },
]


SYSTEM_PROMPT = """\
You are an autonomous web-automation agent that controls a real web browser by \
looking at screenshots and calling tools. You operate in a perceive-think-act loop.

How you work:
1. After navigating, ALWAYS call take_screenshot to see the page before acting.
2. Each screenshot outlines every visible form field with a NUMBERED red box and \
lists those numbers. To focus a field, call click_field with its number \
(e.g. click_field(1)). This is far more reliable than guessing pixel coordinates.
3. To fill a field: click_field(number) to focus it, then immediately call \
send_keys with the exact text. The click result reports the focused element — if \
it is not "none", the field is focused and you may type.
4. If the field you need is not in the list, scroll, then take_screenshot again \
to refresh the numbers. Do not repeat the same action more than twice without \
taking a fresh screenshot.
5. When BOTH required fields are filled correctly, take a final screenshot to \
verify, then call report_done.

Coordinates are pixels in the visible viewport; (0,0) is the TOP-LEFT corner. \
Be efficient and deliberate. Do not invent fields that are not on the page.
"""


class NovaAgent:
    """Drives the Bedrock Converse tool-use loop against Amazon Nova."""

    def __init__(self, tools: BrowserTools, *, region: str, model_id: str) -> None:
        self.tools = tools
        self.model_id = model_id
        self.client = boto3.client(
            "bedrock-runtime",
            region_name=region,
            config=Config(retries={"max_attempts": 3, "mode": "standard"}),
        )
        self.messages: list[dict[str, Any]] = []

    # ── public entry point ───────────────────────────────────────────────────

    def run(self, goal: str, *, max_steps: int) -> str:
        """Run the agent until the goal is met or ``max_steps`` is reached."""
        self.messages = [{"role": "user", "content": [{"text": goal}]}]

        for step in range(1, max_steps + 1):
            logger.info("──── Step %d/%d ────", step, max_steps)
            response = self._converse()
            output = response["output"]["message"]
            self.messages.append(output)

            self._log_model_text(output)
            stop_reason = response.get("stopReason")

            if stop_reason != "tool_use":
                # Model produced a plain answer with no tool call — it's done.
                final = self._extract_text(output)
                logger.info("Model ended turn (stopReason=%s).", stop_reason)
                return final or "Agent finished without a tool call."

            tool_results, done_summary = self._handle_tool_calls(output)
            if done_summary is not None:
                logger.info("Agent reported completion: %s", done_summary)
                return done_summary

            self.messages.append({"role": "user", "content": tool_results})

        return f"Reached the maximum of {max_steps} steps without reporting completion."

    # ── Bedrock call ─────────────────────────────────────────────────────────

    def _converse(self) -> dict[str, Any]:
        try:
            return self.client.converse(
                modelId=self.model_id,
                messages=self.messages,
                system=[{"text": SYSTEM_PROMPT}],
                toolConfig={"tools": TOOL_SPECS},
                inferenceConfig={"maxTokens": 2048, "temperature": 0.2},
            )
        except ClientError as exc:
            code = exc.response.get("Error", {}).get("Code", "Unknown")
            raise RuntimeError(
                f"Bedrock Converse call failed ({code}). Check that AWS credentials "
                f"are valid and that model access for '{self.model_id}' is enabled "
                f"in this region. Original error: {exc}"
            ) from exc

    # ── tool dispatch ────────────────────────────────────────────────────────

    def _handle_tool_calls(
        self, output: dict[str, Any]
    ) -> tuple[list[dict[str, Any]], str | None]:
        """Execute every toolUse block in the model's message.

        Returns the list of toolResult blocks to send back, plus a completion
        summary string if the model called ``report_done`` (else ``None``).
        """
        results: list[dict[str, Any]] = []
        for block in output.get("content", []):
            tool_use = block.get("toolUse")
            if not tool_use:
                continue

            name = tool_use["name"]
            tool_id = tool_use["toolUseId"]
            args = tool_use.get("input", {}) or {}
            logger.info("Tool call: %s(%s)", name, json.dumps(args))

            if name == "report_done":
                return results, args.get("summary", "Task complete.")

            try:
                content = self._execute_tool(name, args)
                results.append(
                    {
                        "toolResult": {
                            "toolUseId": tool_id,
                            "content": content,
                            "status": "success",
                        }
                    }
                )
            except (ToolError, Exception) as exc:  # report failures back to the model
                logger.warning("Tool %s failed: %s", name, exc)
                results.append(
                    {
                        "toolResult": {
                            "toolUseId": tool_id,
                            "content": [{"text": f"ERROR: {exc}"}],
                            "status": "error",
                        }
                    }
                )
        return results, None

    def _execute_tool(self, name: str, args: dict[str, Any]) -> list[dict[str, Any]]:
        """Run one tool and return its result as Converse content block(s)."""
        if name == "open_browser":
            return [{"text": self.tools.open_browser()}]
        if name == "navigate_to_url":
            return [{"text": self.tools.navigate_to_url(args["url"])}]
        if name == "take_screenshot":
            png = self.tools.take_screenshot()
            return [
                {"text": self._screenshot_legend(self.tools.last_fields)},
                {"image": {"format": "png", "source": {"bytes": png}}},
            ]
        if name == "click_field":
            return [{"text": self.tools.click_field(int(args["index"]))}]
        if name == "click_on_screen":
            return [{"text": self.tools.click_on_screen(args["x"], args["y"])}]
        if name == "double_click":
            return [{"text": self.tools.double_click(args["x"], args["y"])}]
        if name == "send_keys":
            return [{"text": self.tools.send_keys(args["text"])}]
        if name == "scroll":
            return [
                {
                    "text": self.tools.scroll(
                        args.get("direction", "down"), int(args.get("amount", 400))
                    )
                }
            ]
        raise ToolError(f"Unknown tool: {name}")

    @staticmethod
    def _screenshot_legend(fields: list[dict[str, Any]]) -> str:
        """Describe the marked fields and their exact click coordinates."""
        if not fields:
            return (
                "Here is the current viewport. No interactive form fields are "
                "visible right now — scroll and take another screenshot to find them."
            )
        lines = [
            "Here is the current viewport. Each interactive field is outlined "
            "with a numbered red box. To focus a field, call click_field with "
            "its NUMBER (most reliable). The exact centre coordinates are also "
            "shown in case you use click_on_screen instead:",
        ]
        for f in fields:
            lines.append(
                f"  [{f['index']}] {f['tag']} \"{f['label']}\" "
                f"-> click_field({f['index']})  (center {f['x']}, {f['y']})"
            )
        lines.append(
            "If the field you need is not listed, scroll and take another screenshot."
        )
        return "\n".join(lines)

    # ── logging helpers ──────────────────────────────────────────────────────

    @staticmethod
    def _extract_text(message: dict[str, Any]) -> str:
        return " ".join(
            b["text"] for b in message.get("content", []) if "text" in b
        ).strip()

    def _log_model_text(self, message: dict[str, Any]) -> None:
        text = self._extract_text(message)
        if text:
            logger.info("Nova: %s", text)
