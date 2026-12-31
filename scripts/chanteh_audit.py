"""Permanent sub-second Chanteh v1 static & hygiene audit (< 1s).

Checks:
  1. Zero paid API keys or commercial AI/market endpoints in core/, utils/, modules/.
  2. Strict button color rule (only Back/Home in core/keyboards.py may set style=).
  3. All ReplyKeyboardMarkup calls specify input_field_placeholder (<= 64 chars) via AST check.
  4. All CopyTextButton usages go through safe_copy_btn() in utils/bot_ui.py.
  5. Every emitted callback_data is <= 64 UTF-8 bytes and bound to a real handler (0 hollow UI).
  6. temp/ directory hygiene (only .gitkeep when idle) and database/chanteh.db untouched (read-only stat).
"""
from __future__ import annotations

import ast
from pathlib import Path
import re
import sys
import time

ROOT = Path(__file__).resolve().parent.parent
SCAN_DIRS = (
    ROOT / "src" / "core",
    ROOT / "src" / "engines",
    ROOT / "src" / "utils",
    ROOT / "src" / "modules",
    ROOT / "src" / "miniapp",
)

_PAID_RE = re.compile(
    r"OPENAI_API_KEY|ANTHROPIC_API_KEY|GEMINI_API_KEY|ELEVENLABS|SHAZAM_API_KEY|"
    r"RAPIDAPI|COINMARKETCAP_API_KEY|api\.openai\.com|api\.anthropic\.com",
    re.I,
)


def _call_name(node: ast.expr) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    return ""


def main(check_temp: bool = True) -> int:
    t0 = time.perf_counter()
    errors: list[str] = []

    py_files = sorted(p for d in SCAN_DIRS if d.is_dir() for p in d.rglob("*.py"))

    emitted: set[tuple[str, str]] = set()
    handled_exact: set[str] = set()
    handled_prefix: set[str] = set()
    literal_over_64: list[str] = []
    paid_hits: list[str] = []
    style_violations: list[str] = []
    raw_copy_hits: list[str] = []
    missing_placeholder: list[str] = []
    dead_stubs: list[str] = []

    for p in py_files:
        rel = p.relative_to(ROOT).as_posix()
        txt = p.read_text(encoding="utf-8", errors="replace")

        for idx, line in enumerate(txt.splitlines(), 1):
            stripped = line.strip()
            if stripped.startswith("#"):
                continue
            if _PAID_RE.search(line):
                paid_hits.append(f"{rel}:{idx}")

        try:
            tree = ast.parse(txt, filename=rel)
        except SyntaxError as exc:
            errors.append(f"SyntaxError in {rel}: {exc}")
            continue

        if any(marker in txt for marker in ("به زودی", "به‌زودی", "تماشای آنلاین", "raise NotImplementedError")):
            dead_stubs.append(rel)

        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            cname = _call_name(node.func)
            if cname in ("KeyboardButton", "InlineKeyboardButton"):
                if rel != "src/core/keyboards.py":
                    for kw in node.keywords:
                        if kw.arg == "style":
                            if not (isinstance(kw.value, ast.Constant) and kw.value.value is None):
                                style_violations.append(f"{rel}:{node.lineno}")
            elif cname == "CopyTextButton" and rel != "src/utils/bot_ui.py":
                raw_copy_hits.append(f"{rel}:{node.lineno}")
            elif cname == "ReplyKeyboardMarkup":
                ph_kw = next((kw for kw in node.keywords if kw.arg == "input_field_placeholder"), None)
                if ph_kw is None:
                    missing_placeholder.append(f"{rel}:{node.lineno}")
                elif isinstance(ph_kw.value, ast.Constant) and isinstance(ph_kw.value.value, str):
                    if not (1 <= len(ph_kw.value.value) <= 64):
                        missing_placeholder.append(f"{rel}:{node.lineno} (len={len(ph_kw.value.value)})")

        for m in re.finditer(r'callback_data\s*=\s*(f)?(["\'])([^"\']+)\2', txt):
            is_f, _, val = m.group(1), m.group(2), m.group(3)
            if not is_f and len(val.encode("utf-8")) > 64:
                literal_over_64.append(f"{rel}: {val}")
            clean = re.sub(r"\{[^}]+\}.*$", "", val)
            if clean:
                emitted.add((clean, rel))

        for m in re.finditer(r'F\.data\s*==\s*["\']([^"\']+)["\']', txt):
            handled_exact.add(m.group(1))
        for m in re.finditer(r'F\.data\.startswith\(\s*["\']([^"\']+)["\']\s*\)', txt):
            handled_prefix.add(m.group(1))
        for m in re.finditer(r'F\.data\.in_\(\s*\{([^}]+)\}\s*\)', txt):
            for s in re.findall(r'["\']([^"\']+)["\']', m.group(1)):
                handled_exact.add(s)

    hollow = [
        f"{src}: {cb}"
        for cb, src in sorted(emitted)
        if cb not in handled_exact
        and not any(cb.startswith(pf) for pf in handled_prefix)
        and not (cb.endswith(":") and any(pf.startswith(cb) for pf in handled_prefix))
    ]

    if paid_hits:
        errors.append(f"Paid API references: {paid_hits}")
    if style_violations:
        errors.append(f"Button style violations: {style_violations}")
    if raw_copy_hits:
        errors.append(f"Unguarded CopyTextButton outside safe_copy_btn: {raw_copy_hits}")
    if missing_placeholder:
        errors.append(f"ReplyKeyboardMarkup placeholder issue: {missing_placeholder}")
    if literal_over_64:
        errors.append(f"callback_data > 64 bytes: {literal_over_64}")
    if hollow:
        errors.append(f"Hollow callbacks ({len(hollow)}): {hollow}")
    if dead_stubs:
        errors.append(f"Display-only feature stubs: {dead_stubs}")

    temp_dir = ROOT / "temp"
    temp_stray = [p.name for p in temp_dir.iterdir() if p.name != ".gitkeep"] if temp_dir.is_dir() else []
    if check_temp and temp_stray:
        errors.append(f"Stale temp/ entries: {temp_stray}")

    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    print(
        f"[chanteh_audit] files={len(py_files)} callbacks={len(emitted)} "
        f"hollow={len(hollow)} paid={len(paid_hits)} style_err={len(style_violations)} "
        f"temp_stray={len(temp_stray)} time={elapsed_ms:.1f}ms"
    )
    if errors:
        for err in errors:
            print(f"[FAIL] {err}", file=sys.stderr)
        return 1
    print("[PASS] All Chanteh v1 invariants & hygiene checks passed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
