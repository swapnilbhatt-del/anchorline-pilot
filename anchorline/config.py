"""Settings, hard limits, and the paper-only guard.

Hard limits are code constants. config/rules.yaml (and email rule changes)
may only tighten them, never loosen them.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

PAPER_BASE_URL = "https://paper-api.alpaca.markets"

# Non-negotiable rules from the brief (section 1). Enforced in code.
HARD_LIMITS = {
    "max_position_pct": 0.10,      # rule 4: ceiling; rules may set lower
    "min_cash_buffer_pct": 0.05,   # rule 5: floor; rules may set higher
    "max_hold_trading_days": 3,    # rule 3: ceiling
    "allow_short": False,          # rule 5
    "allow_margin": False,         # rule 5
}

REPORT_TO_DEFAULT = "squad_1@pg27.mesaschool.co"


class PaperOnlyError(RuntimeError):
    """Raised when anything other than the Alpaca paper endpoint is configured."""


def assert_paper(base_url: str | None) -> str:
    """Return the canonical paper URL or raise. Trailing slash tolerated, nothing else."""
    if base_url is None:
        raise PaperOnlyError("ALPACA_BASE_URL is not set; refusing to start.")
    normalized = base_url.strip().rstrip("/")
    if normalized != PAPER_BASE_URL:
        raise PaperOnlyError(
            f"ALPACA_BASE_URL must be exactly {PAPER_BASE_URL}; got {base_url!r}. Refusing to run."
        )
    return PAPER_BASE_URL


@dataclass(frozen=True)
class Settings:
    alpaca_key_id: str
    alpaca_secret: str
    alpaca_base_url: str
    anthropic_api_key: str | None
    llm_model: str
    sender_email: str | None
    sender_app_password: str | None
    imap_host: str
    smtp_host: str
    smtp_port: int
    report_to: str
    command_from: str
    edgar_user_agent: str
    data_dir: Path
    rules_path: Path
    hosting_usd_per_day: float
    trusted_authserv_ids: tuple[str, ...] = field(default=("mx.google.com",))
    require_email_auth: bool = True

    @property
    def db_path(self) -> Path:
        return self.data_dir / "anchorline.db"


def load_settings(env: dict | None = None, *, require_broker: bool = True) -> Settings:
    env = dict(os.environ if env is None else env)
    base_url = assert_paper(env.get("ALPACA_BASE_URL", PAPER_BASE_URL))
    key_id = env.get("ALPACA_API_KEY_ID", "")
    secret = env.get("ALPACA_API_SECRET_KEY", "")
    if require_broker and (not key_id or not secret):
        raise RuntimeError("Alpaca paper keys missing (ALPACA_API_KEY_ID / ALPACA_API_SECRET_KEY).")
    data_dir = Path(env.get("DATA_DIR", "./data"))
    return Settings(
        alpaca_key_id=key_id,
        alpaca_secret=secret,
        alpaca_base_url=base_url,
        anthropic_api_key=env.get("ANTHROPIC_API_KEY"),
        llm_model=env.get("LLM_MODEL", "claude-opus-5-5"),
        sender_email=env.get("SENDER_EMAIL"),
        sender_app_password=env.get("SENDER_APP_PASSWORD"),
        imap_host=env.get("IMAP_HOST", "imap.gmail.com"),
        smtp_host=env.get("SMTP_HOST", "smtp.gmail.com"),
        smtp_port=int(env.get("SMTP_PORT", "465")),
        report_to=env.get("REPORT_TO", REPORT_TO_DEFAULT),
        command_from=env.get("COMMAND_FROM", REPORT_TO_DEFAULT).lower(),
        edgar_user_agent=env.get("EDGAR_USER_AGENT", "AnchorlinePilot research-bot"),
        data_dir=data_dir,
        rules_path=Path(env.get("RULES_PATH", str(data_dir / "rules.yaml"))),
        hosting_usd_per_day=float(env.get("HOSTING_USD_PER_DAY", "0.25")),
        trusted_authserv_ids=tuple(
            s.strip() for s in env.get("TRUSTED_AUTHSERV_IDS", "mx.google.com").split(",") if s.strip()
        ),
        require_email_auth=env.get("REQUIRE_EMAIL_AUTH", "true").lower() != "false",
    )
