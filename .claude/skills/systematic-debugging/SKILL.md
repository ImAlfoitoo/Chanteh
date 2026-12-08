# systematic-debugging
Reproduce → isolate → verify, for Chanteh's aiogram+CLI stack.

1. **Reproduce** minimal case; capture exact traceback / CLI stderr (not the summary).
2. **Localize** the layer: handler (FSM/update parsing) vs service (lib/CLI) vs env (missing binary, PATH, .env).
3. **Bisect**: for CLIs run the exact command manually in a shell; for async bugs check awaited coroutines, missing `await`, blocking calls.
4. **Instrument** with `logging` (logger per module), not prints; log user_id + temp path.
5. **Fix root cause**, not symptom; add a guard/validation so it can't recur.
6. **Verify**: rerun the failing path end-to-end, confirm temp cleanup ran, check no unclosed subprocess/DB handles.
Common failures: ffmpeg/soffice not in PATH; unawaited coroutine; state never cleared → generic catch-all replies; missing `parse_mode`.
