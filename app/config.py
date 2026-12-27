"""Runtime settings. Read from the environment once at import; tests may monkeypatch attributes."""
from __future__ import annotations

import os
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _env(name: str, default: str | None = None) -> str | None:
    """os.getenv that also drops inline comments ("groq   # or openai"): pasting a .env into a host's form keeps them."""
    v = os.getenv(name)
    return default if v is None else re.split(r"\s+#", v, maxsplit=1)[0].strip()


def _bool(name: str, default: bool) -> bool:
    v = _env(name)
    return default if v is None else v.strip().lower() in ("1", "true", "yes", "on")


def _db_url(url: str | None) -> str:
    url = url or f"sqlite:///{ROOT / 'twiggy.db'}"
    # Neon / Render / Heroku hand out postgres:// or postgresql:// - use the psycopg3 driver.
    if url.startswith("postgres://"):
        url = "postgresql://" + url[len("postgres://"):]
    if url.startswith("postgresql://"):
        url = "postgresql+psycopg://" + url[len("postgresql://"):]
    return url


# provider presets: (base_url, api-key env var, example model). Any OpenAI-compatible endpoint works.
LLM_PRESETS = {
    "groq": ("https://api.groq.com/openai/v1", "GROQ_API_KEY", "openai/gpt-oss-120b"),   # llama-3.3-70b was shut down 2026-08-16
    "openrouter": ("https://openrouter.ai/api/v1", "OPENROUTER_API_KEY", "meta-llama/llama-3.3-70b-instruct"),
    "gemini": ("https://generativelanguage.googleapis.com/v1beta/openai", "GEMINI_API_KEY", "gemini-2.0-flash"),
    "openai": ("https://api.openai.com/v1", "OPENAI_API_KEY", "gpt-4o-mini"),
}


class Settings:
    def __init__(self) -> None:
        e = _env
        self.on_vercel = bool(e("VERCEL"))
        db_url = e("DATABASE_URL") or e("POSTGRES_URL")
        if self.on_vercel and not db_url:
            raise RuntimeError("DATABASE_URL is not set. Vercel's filesystem is read-only and not shared between instances, so "
                               "SQLite cannot work there. Create a free Neon Postgres database and add its pooled connection "
                               "string as DATABASE_URL in the Vercel project's environment variables, then redeploy.")
        self.database_url = _db_url(db_url)
        self.data_dir = Path(e("TWIGGY_DATA_DIR") or ROOT / "data")
        self.port = int(e("PORT", "8000"))

        # ---- commerce rules (all tunable, none hidden in code)
        self.confirmation_ttl_s = int(e("CONFIRMATION_TTL_SECONDS", "600"))
        self.high_value_threshold_inr = int(e("HIGH_VALUE_THRESHOLD_INR", "2000"))
        self.max_qty_per_line = int(e("MAX_QTY_PER_LINE", "25"))
        self.max_total_qty = int(e("MAX_TOTAL_QTY", "60"))
        self.avg_speed_kmph = float(e("AVG_SPEED_KMPH", "25"))
        self.handover_min = int(e("HANDOVER_MIN", "3"))
        # The official dataset defines no delivery fee or tax, and requests like "a dessert under 150" only make sense
        # against menu prices, so fees are off by default. FEES_ENABLED=1 turns on a realistic bill.
        self.fees_enabled = _bool("FEES_ENABLED", False)
        self.free_delivery_above_inr = int(e("FREE_DELIVERY_ABOVE_INR", "599"))
        self.delivery_base_inr = 20
        self.delivery_per_km_inr = 6
        self.delivery_cap_inr = 80
        self.platform_fee_inr = 5
        self.gst_rate = 0.05
        # one simulated minute = this many real seconds (60 = real time; small values for demos/evals)
        self.sim_seconds_per_minute = float(e("SIM_SECONDS_PER_MIN", "3"))

        # ---- auth
        self.session_ttl_days = int(e("SESSION_TTL_DAYS", "14"))
        self.mcp_token_ttl_days = int(e("MCP_TOKEN_TTL_DAYS", "90"))
        self.eval_token_ttl_hours = int(e("EVAL_TOKEN_TTL_HOURS", "24"))
        self.enable_eval_token = _bool("ENABLE_EVAL_TOKEN", True)
        self.eval_rate_per_min = int(e("EVAL_TOKEN_RATE_PER_MIN", "120"))
        self.auth_rate_per_min = int(e("AUTH_RATE_PER_MIN", "30"))
        self.seed_demo_users = _bool("SEED_DEMO_USERS", True)     # the public test logins listed in the README
        self.stream_max_s = float(e("STREAM_MAX_SECONDS", "55"))   # one live-update response; the browser reconnects

        # ---- guardrail switches (for ablations in evals; leave ON in production)
        self.sanitize_untrusted = _bool("SANITIZE_UNTRUSTED", True)

        # ---- LLM (Genie). Any OpenAI-compatible chat-completions endpoint with tool calling.
        provider = (e("LLM_PROVIDER") or "").lower()
        p_base, p_keyvar, p_model = LLM_PRESETS.get(provider, ("", "", ""))
        self.llm_provider = provider or "custom"
        self.llm_base_url = (e("LLM_BASE_URL") or p_base).rstrip("/")
        self.llm_api_key = e("LLM_API_KEY") or (e(p_keyvar) if p_keyvar else None) or ""
        self.llm_model = e("LLM_MODEL") or p_model
        # Groq's free tier gives each model its own rate-limit bucket (8k tokens/min for gpt-oss), so a second model is
        # a cheap way to stay up when the first answers 429. Set LLM_FALLBACK_MODEL= (empty) to turn it off.
        self.llm_fallback_model = e("LLM_FALLBACK_MODEL", "openai/gpt-oss-20b" if provider == "groq" else "")
        self.llm_reasoning_effort = e("LLM_REASONING_EFFORT", "low")   # only sent to gpt-oss models
        self.llm_max_tokens = int(e("LLM_MAX_TOKENS", "1000"))
        self.llm_max_wait_s = float(e("LLM_MAX_WAIT_SECONDS", "12"))     # longer retry-after than this: switch model / give up
        self.rules_fallback = _bool("RULES_FALLBACK", True)              # answer with the rules planner if the LLM is unavailable
        list_price = (0.15, 0.60) if self.llm_model == "openai/gpt-oss-120b" else (0.0, 0.0)   # Groq, USD per 1M tokens
        self.llm_price_in = float(e("LLM_PRICE_IN_PER_MTOK") or list_price[0])
        self.llm_price_out = float(e("LLM_PRICE_OUT_PER_MTOK") or list_price[1])
        self.llm_stream = _bool("LLM_STREAM", True)
        self.llm_max_retries = int(e("LLM_MAX_RETRIES", "3"))
        self.agent_max_steps = int(e("AGENT_MAX_STEPS", "10"))

        # Genie is an MCP client of this same server. By default the MCP requests are dispatched in-process (no network
        # hop, works on serverless); set GENIE_MCP_URL to send them to another deployment instead.
        self.genie_mcp_url = e("GENIE_MCP_URL") or ""
        self.public_base_url = (e("PUBLIC_BASE_URL") or "").rstrip("/")

        # password reset email: any SMTP server (e.g. smtp.gmail.com, port 587, with an app password)
        self.smtp_host = e("SMTP_HOST") or ""
        self.smtp_port = int(e("SMTP_PORT") or "587")
        self.smtp_user = e("SMTP_USER") or ""
        self.smtp_password = e("SMTP_PASSWORD") or ""
        self.smtp_from = e("SMTP_FROM") or self.smtp_user

    @property
    def llm_configured(self) -> bool:
        return bool(self.llm_base_url and self.llm_api_key and self.llm_model)


settings = Settings()
