# tests/

- `test_smoke.py` — standalone smoke test (safe local checks by default: DB
  round-trip in a temp dir, frame extraction, shortcode/comment-id parsing,
  config presence; `--full` adds live ASR/LLM/Cookbook checks).

Dev scratch (test URL lists) stays out of the repo — see `.gitignore`.
