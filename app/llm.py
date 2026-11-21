"""app.llm — Ollama Qwen3.5:9b extraction & German localization.

Stub. Implementation is **Phase 1** of `docs/PLAN.md`.
- single-call structured extraction (`format=json`, `think=false`, `temperature=0.1`)
- German culinary glossary rules + metric unit conversion
- deterministic provenance post-processing (`stated` / `missing` / `from_web`)
- compute `needs_web_fill` in Python — never trust the LLM boolean
- base `LLM_BASE_URL`, model `LLM_MODEL`
"""
