# Product Decisions

Append-only product decision log (written only after explicit operator `Go`).

| Date | Decision | Reason |
|---|---|---|
| 2026-12-15 | Run the PM agent as an external companion (`dopflow-pm`) with Option A local file-backed memory (`~/.dopflow-pm/<project>/PM_STATE.md` and `log/YYYY-MM.md`) | Preserves ADR-0001 P1–P6, avoids Git merge conflicts on feature branches, and shares context between Slack Socket Mode and local terminal harnesses (`claude`, `agy`). |
