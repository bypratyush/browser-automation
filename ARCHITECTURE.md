# Architecture & Design Decisions

This document explains *why* the agent is built the way it is — the trade-offs
behind the stack, the agent loop, and the element-detection strategy.

---

## 1. The big picture: a perceive → think → act loop

The agent is a classic LLM agent loop. One iteration:

1. **Perceive** — capture the browser viewport as a PNG screenshot.
2. **Think** — send the screenshot + conversation history to Amazon Nova,
   along with the catalogue of tools it may call. Nova reasons and emits one or
   more **tool calls**.
3. **Act** — the dispatcher executes each tool via Playwright and returns the
   result (a text confirmation, or a fresh screenshot image) to Nova.

Repeat until Nova calls `report_done` (or a `MAX_STEPS` safety cap trips).

This mirrors how production browser agents (Browser-Use, Claude/OpenAI computer
use) work, scaled down to a single, legible codebase.

```
 main.py ──builds──▶ goal ──▶ NovaAgent.run()
                                  │
                 ┌────────────────┴─────────────────┐
                 │  loop: converse() ⇆ tool dispatch │
                 └────────────────┬─────────────────┘
                                  │ calls
                                  ▼
                            BrowserTools  ──▶  Playwright / Chromium
```

---

## 2. Why this stack

| Choice | Rationale |
|---|---|
| **Python** | Most readable language for an agent loop; first-class Playwright + boto3 SDKs. |
| **Playwright** | The recommended automation library — clean async/sync APIs, reliable waits, simple screenshot + coordinate primitives, bundled Chromium. |
| **Amazon Nova Pro** | The constraint was *Amazon-only models on AWS Bedrock*. Among Amazon's own models, the **Nova** family is multimodal; **Nova Pro** offers excellent vision + tool-use at a balanced cost — exactly what a screenshot-reasoning agent needs. (Nova Micro is text-only and therefore unusable here.) |
| **Bedrock Converse API** | A single, model-agnostic interface that supports **both** image input and tool-use (function calling). It also makes the model swappable: change one env var to use `nova-lite` or `nova-premier`. |

---

## 3. Element detection: vision + Set-of-Marks grounding

This is the most important design decision and the source of the agent's
"intelligence." It evolved through real testing (see §3.1).

**The assignment's tool list is coordinate-based** — `click_on_screen(x, y)` —
which signals a *vision-based* approach: the model should look at the page and
decide where to act, rather than being handed CSS selectors. We honour that, but
add grounding so clicks are reliable.

**The core technique — Set-of-Marks (SoM).** Every time `take_screenshot` runs,
a small script walks the DOM, finds the visible interactive fields, and:

1. draws a **numbered red box** over each one (so the model literally *sees* the
   targets and their labels), and
2. records each field's label and exact DOM-computed centre, and tags the
   element with a `data-agent-mark="N"` attribute.

The screenshot the model receives is annotated, and the accompanying text lists
each field by number. The model then refers to a field **by its number**, not by
guessed pixels — e.g. `click_field(1)`. Under the hood `click_field` locates the
tagged element with Playwright, **scrolls it into view, and clicks its true
centre**, which guarantees a real focus even for fields below the fold.

This is the standard, robust pattern used by production vision agents: vision to
*understand and choose*, DOM to *ground the action precisely*.

**The coordinate path is still there.** The required `click_on_screen(x, y)`
tool remains and performs genuine coordinate clicking, with a secondary
**snap**: if the point lands on (or within 120 px of) a field, the click nudges
to that field's centre. It's the fallback for any element without a mark number.

### 3.1 How this design was reached (empirical)

The first version was *pure* vision — the model returned `(x, y)` directly. In
live runs against the target page, Amazon Nova reliably *identified* the fields
("Bug Title", "Description") but its coordinate estimates were ~480 px off and it
never self-corrected, looping until the step cap. Adding the SoM overlay plus the
field-list legend fixed identification, but the model still estimated its own
pixels and missed the short input. Switching the primary interaction to
`click_field(number)` — referencing the mark instead of pixels — made it succeed
in **3 steps**. The lesson, baked into the final design: *let the model choose by
reference, not by coordinate.*

### Coordinate fidelity

A subtle but crucial detail: the browser context is created with
`device_scale_factor=1`, and screenshots capture the **viewport only** (not the
full scrollable page). Consequently:

```
screenshot pixel (x, y)  ==  CSS pixel (x, y)  ==  Playwright mouse (x, y)
```

No scaling math is needed between what the model sees and where the mouse goes.
Because screenshots are viewport-relative, coordinates stay valid after scrolling.

---

## 4. Separation of concerns

| Layer | File | Knows about | Does NOT know about |
|---|---|---|---|
| **Config** | `config.py` | env vars, defaults | browsers, AI |
| **Tools** | `tools.py` | Playwright, the DOM | the LLM, the goal |
| **Agent** | `agent.py` | Bedrock, tool schemas, the loop | how a click is physically performed |
| **Entry** | `main.py` | wiring, logging | internals of either layer |

The tools layer is intentionally "dumb" mechanics; all decision-making lives in
the agent. This makes each piece independently testable and the system easy to
reason about — and means the same tools could be driven by a different model or
even a scripted controller.

---

## 5. Error handling & robustness

- **Tool failures are fed back to the model, not crashed on.** A failed tool
  returns a `toolResult` with `status: "error"` and an explanatory message, so
  Nova can adapt (e.g. take a screenshot, scroll, retry) rather than the program
  dying. This is what lets the agent recover from a misjudged click.
- **Navigation timeouts** raise a clear `ToolError` with the URL.
- **`send_keys` guards focus** — it refuses to type when nothing is focused,
  surfacing a helpful message instead of silently dropping text.
- **Bedrock errors** (bad credentials, missing model access) are caught and
  re-raised with actionable guidance.
- **A `MAX_STEPS` cap** prevents runaway loops.
- **Browser cleanup** always runs in a `finally` block (and via context-manager
  support on `BrowserTools`).

---

## 6. Observability

Every decision and action is logged to stdout **and** `logs/agent.log`:

- the model's natural-language reasoning each turn (`Nova: …`),
- every tool call with its arguments,
- DOM-grounding snaps (`snapped (x,y) -> (x,y)`),
- the focused element after each click.

Every screenshot is also saved to `screenshots/step_NN.png`, so after a run you
can replay exactly what the agent saw and did — invaluable for debugging and for
demonstrating the agent's reasoning during the viva.

---

## 7. What I'd add next

- **A verification tool** that reads a field's value back from the DOM to confirm
  text was entered correctly (closing the loop beyond a visual check).
- **Self-correction budget** — cap retries per field to avoid loops on a stuck page.
- **A pure-DOM mode** toggle for environments where vision cost matters,
  reusing the exact same tool interface.
