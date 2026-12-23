"""app.config — environment-driven application settings.

All runtime configuration for the instagram2cookbook service lives here.
Values are read from environment variables (or a local `.env` file);
see `.env.example` for the full template
for the per-service notes.
"""

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Runtime settings loaded from environment variables / `.env`.

    Field names are intentionally uppercase to match the `.env` template
    exactly (`.env.example`), e.g. `APP_HOST`, `ASR_BASE_URL`, ...
    """

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # --- App / FastAPI ---
    APP_HOST: str = "0.0.0.0"
    APP_PORT: int = 8085
    APP_PUBLIC_URL: str = "http://localhost:8085"
    # Build identifier, injected by the Docker build (defaults to "dev").
    APP_VERSION: str = "dev"

    # --- Login (optional; enabled when both username and password are set) ---
    APP_USERNAME: str = ""
    APP_PASSWORD: str = ""
    APP_SESSION_DAYS: int = 30

    # --- Storage ---
    DATA_DIR: str = "./data"

    # --- ASR (ScribeCrate / whisper-server) ---
    ASR_BASE_URL: str = "http://localhost:9000/v1"
    ASR_MODEL: str = "large-v3-turbo"
    ASR_API_KEY: str = ""

    # --- LLM (Ollama / OpenAI-compatible) ---
    LLM_BASE_URL: str = "http://localhost:11434/v1"
    LLM_MODEL: str = "qwen3.5:9b"
    LLM_API_KEY: str = "ollama"
    # Output budget per LLM request. Long German recipes need a larger budget —
    # the server's default may truncate (finish_reason=length → 502).
    LLM_MAX_TOKENS: int = 16384

    # --- Nextcloud Cookbook ---
    COOKBOOK_BASE_URL: str = ""
    COOKBOOK_USER: str = ""
    COOKBOOK_APP_PASSWORD: str = ""

    # --- Instagram ---
    IG_COOKIES: str = ""

    # --- Web fill (optional SearXNG) ---
    SEARXNG_BASE_URL: str = ""


settings = Settings()
