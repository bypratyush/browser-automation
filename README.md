# Website Automation Agent

An intelligent, vision-driven browser-automation agent. Given a goal in plain
English, it controls a real Chromium browser **by looking at screenshots and
reasoning about them** — a mini Browser-Use built on **Playwright** and
**Amazon Nova** (multimodal LLM) via the **AWS Bedrock Converse API**.

The reference task: navigate to a shadcn/ui forms page, find the **Name** and
**Description** fields, and fill them in autonomously.

---

## How it works (in one picture)

```
            ┌──────────────────────── Agent loop (agent.py) ───────────────────────┐
            │                                                                       │
  goal ───▶ │  take_screenshot ─▶ Amazon Nova (vision + tool-use) ─▶ chooses a tool │
            │        ▲                                                      │        │
            │        └───────────── tool result (text / new image) ◀───────┘        │
            └───────────────────────────────────┬───────────────────────────────────┘
                                                 │ dispatch
                                                 ▼
                       ┌──────────── Tools layer (tools.py) ─────────────┐
                       │ open_browser · navigate_to_url · take_screenshot │
                       │ click_on_screen(x,y) · double_click · send_keys  │
                       │ scroll · click_field(n)  → Playwright (Chromium) │
                       └──────────────────────────────────────────────────┘
```

The model never touches Playwright directly. It only emits **tool calls**; the
tools layer performs the mechanics and reports back. All seven capabilities the
assignment requires are implemented as first-class tools.

See **[ARCHITECTURE.md](ARCHITECTURE.md)** for the design rationale.

---

## Prerequisites

- **Python 3.10+**
- An **AWS account with Bedrock access**, and **model access enabled** for
  `amazon.nova-pro-v1:0` in your chosen region
  (Bedrock console → *Model access* → enable Amazon Nova Pro).
- Credentials, via **either**:
  - **A Bedrock API key** (simplest) — set `AWS_BEARER_TOKEN_BEDROCK` in `.env`.
    boto3 ≥ 1.39 reads it automatically; no access key/secret required.
  - **Standard AWS credentials** — env vars, a shared profile, or an IAM role
    (boto3's default credential chain).

---

## Setup

```bash
# 1. (recommended) create a virtual environment
python -m venv .venv
source .venv/bin/activate          # Windows: .venv\Scripts\activate

# 2. install dependencies
pip install -r requirements.txt

# 3. install the Chromium browser Playwright drives
playwright install chromium

# 4. configure environment
cp .env.example .env
#    then edit .env — set AWS_REGION + credentials, and tweak the task if you like
```

### `.env` at a glance

| Variable | Purpose | Default |
|---|---|---|
| `AWS_REGION` | Bedrock region (must match where model access is enabled) | `us-east-1` |
| `AWS_BEARER_TOKEN_BEDROCK` | Bedrock API key (simplest auth; no key/secret needed) | — |
| `AWS_ACCESS_KEY_ID` / `AWS_SECRET_ACCESS_KEY` | Alternative: standard creds (or use a profile/role) | — |
| `BEDROCK_MODEL_ID` | Nova model | `amazon.nova-pro-v1:0` |
| `TARGET_URL` | Page to automate | shadcn react-hook-form docs |
| `NAME_VALUE` / `DESCRIPTION_VALUE` | Text to fill in | sample values |
| `HEADLESS` | Run without a visible window | `false` |
| `MAX_STEPS` | Safety cap on the loop | `30` |
| `SAVE_SCREENSHOTS` | Dump every screenshot to `./screenshots` | `true` |

---

## Run

```bash
python main.py
```

You'll see the agent narrate each step. With `HEADLESS=false` a browser window
opens and you can watch it work live — ideal for the viva.

Artifacts produced:

- **`logs/agent.log`** — full, timestamped trace of every decision and action.
- **`screenshots/step_NN.png`** — what the agent saw at each step.

---

## Project layout

| File | Responsibility |
|---|---|
| `config.py` | Loads settings from `.env` into an immutable `Settings` object. |
| `tools.py` | `BrowserTools` — Playwright wrappers for the 7 capabilities. No AI here. |
| `agent.py` | `NovaAgent` — the Bedrock Converse perceive-think-act loop + tool dispatch. |
| `main.py` | Wiring: logging, config, build the goal, run the agent, clean up. |

---

## Required capabilities → implementation

| Required tool | Method in `tools.py` |
|---|---|
| `take_screenshot` | `BrowserTools.take_screenshot` |
| `open_browser` | `BrowserTools.open_browser` |
| `navigate_to_url` | `BrowserTools.navigate_to_url` |
| `click_on_screen(x, y)` | `BrowserTools.click_on_screen` (with DOM-grounding snap) |
| `send_keys` | `BrowserTools.send_keys` |
| `scroll` | `BrowserTools.scroll` |
| `double_click` | `BrowserTools.double_click` |

Plus one **added reliability tool**, `click_field(index)` — clicks a form field
by the number drawn on it in the screenshot (Set-of-Marks). See ARCHITECTURE.md §3.

---

## Troubleshooting

| Symptom | Fix |
|---|---|
| `AccessDeniedException` / `model access` error | Enable Amazon Nova Pro in Bedrock → *Model access* for your region. |
| `Could not connect` / credential errors | Check `AWS_REGION` and that credentials are valid (`aws sts get-caller-identity`). |
| `playwright: executable doesn't exist` | Run `playwright install chromium`. |
| Agent clicks the wrong spot | The DOM-grounding snap corrects most drift; try a larger `VIEWPORT_*` or check `screenshots/` to see what it saw. |
| Page content not loaded | Increase the post-navigation wait in `tools.navigate_to_url`. |

---

## Notes & limitations

- **Vision + Set-of-Marks grounding.** Nova *sees* numbered boxes drawn over the
  real form fields and refers to them by number (`click_field`), so clicks land
  precisely instead of relying on the model to estimate pixels. The required
  `click_on_screen(x, y)` coordinate tool is still implemented (with a snap
  fallback). See ARCHITECTURE.md §3 for why this design was chosen.
- **The target page** is a "Bug Report" demo form whose fields are labelled
  **Bug Title** and **Description** (not literally "Name"). The agent discovers
  and adapts to the actual labels; `NAME_VALUE` fills the title field.
- **Cost:** each step sends a screenshot to Bedrock, so runs cost real tokens.
  Use `amazon.nova-lite-v1:0` for cheaper runs, or `nova-premier` for max
  capability — just change `BEDROCK_MODEL_ID`.
- The target shadcn page is documentation that renders a live form example; the
  agent discovers the fields rather than assuming fixed positions.
