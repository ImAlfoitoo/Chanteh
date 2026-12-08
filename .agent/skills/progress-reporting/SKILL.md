---
name: progress-reporting
description: >-
  Structured milestone progress reporting protocol for Chanteh v1 (@ChantehTools_bot).
  Use whenever delivering a numbered Progress Report (e.g. Progress Report #1, #2, ...)
  after research, architectural upgrades, UI/UX passes, or test verification.
---

# Chanteh v1 — Evidence-Backed Progress Reporting Skill

Every numbered milestone report (`Progress Report #N`) in Chanteh v1 MUST be concise, verifiable, and grounded in real command/browser/MCP outputs rather than vague claims.

## Mandatory Structure for `Progress Report #N`

### 1. Milestone Header & Executive Summary
- **Title:** `## 📊 Chanteh v1 — Progress Report #<N>: <Milestone Title>`
- **Status Badge:** `🟢 VERIFIED` | `🟡 IN PROGRESS (Pre-Edit Plan Ready)` | `🔴 BLOCKED`
- **1–2 sentence executive summary** stating exact scope completed and current workspace health.

### 2. Live Research & Skill Upgrades (When Applicable)
- Bullet list of **host-verified external sources** consulted (exact GitHub repos, `core.telegram.org` anchors, Hugging Face model cards, W3C/ONNX docs) and the concrete engineering rules extracted.
- Clickable `file://` links to every `.agent/skills/` and `.claude/skills/` file created or upgraded.

### 3. Pass-by-Pass Engineering Changes
Group code changes by logical pass (e.g., *Pass 1: Navigation & Layout*, *Pass 2: Persian Typography & BiDi*, *Pass 3: Interactive Feedback & Zero Hollow UI*):
- Link every modified file with `[basename](file:///...)`.
- State **what changed** and **why** in 1 crisp line per file/group.

### 4. Chanteh Non-Negotiable Invariant Matrix
Always include a compact verification table confirming zero regressions across core invariants:

| Invariant | Target | Verified Status |
|---|---|---|
| **Zero Paid APIs** | 100% OSS / local CLI / keyless | `✅ Verified` |
| **Main Menu & Coming Soon** | `3x2` grid (`3` active + `3` «به زودی») | `✅ Verified` |
| **Strict Button Color Rule** | Only `🔙 بازگشت` (`primary`) & `🏠 منوی اصلی` (`danger`); all else `style=None` | `✅ Verified` |
| **Reply vs. Inline Separation** | Navigation in Reply; contextual presets/actions/`CopyTextButton` (`1–256` chars) in Inline | `✅ Verified` |
| **BiDi & Glass Typography** | Non-nested `<blockquote>` + `bidi_safe()` (`U+2066..U+2069`) + `TidyOutgoingMiddleware` | `✅ Verified` |
| **Zero Hollow UI** | `100%` emitted `callback_data` (`<= 64` bytes) bound to real handlers | `✅ Verified (N/N)` |
| **8 GB RAM VPS Readiness** | `MAX_CONCURRENT_JOBS=2`, single-session ONNX, `temp/` clean | `✅ Verified` |

### 5. Automated Regression & Audit Evidence
- Exact command run (e.g., `.\venv\Scripts\python.exe -m pytest tests --ignore=tests\test_vps_ai_upgrades.py -q`).
- Exact pass count, duration, callback count, and confirmation that `temp/` and `logs/` remain clean.
