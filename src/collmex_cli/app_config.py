"""Application configuration (XDG-based TOML config file).

Manages user-level settings like bank account definitions,
separate from the Collmex API credentials in environment variables.

Config location: $XDG_CONFIG_HOME/collmex-cli/config.toml
(defaults to ~/.config/collmex-cli/config.toml)
"""

import tomllib
from pathlib import Path

from pydantic import BaseModel, Field

APP_NAME = "collmex-cli"
DEFAULT_BANK_ACCOUNTS: dict[str, int] = {}


def _config_dir() -> Path:
    """Return the XDG config directory for this app."""
    xdg = Path.home() / ".config"
    env_xdg = __import__("os").environ.get("XDG_CONFIG_HOME")
    if env_xdg:
        xdg = Path(env_xdg)
    return xdg / APP_NAME


def config_path() -> Path:
    """Return the path to the config file."""
    return _config_dir() / "config.toml"


class WebConfig(BaseModel):
    """Settings of the playwright-cli browser session for the Collmex web UI."""

    browser: str | None = Field(
        default=None,
        description="Browser or channel for playwright-cli (chromium, chrome, msedge, firefox, webkit)",
    )
    session: str = Field(default="collmex", description="playwright-cli session name")
    keep_session: bool = Field(
        default=False,
        description="Leave a session this tool opened running, so the next command reuses its login",
    )


class AppConfig(BaseModel):
    """Application-level configuration loaded from TOML."""

    web: WebConfig = Field(default_factory=WebConfig)

    bank_accounts: dict[str, int] = Field(
        default_factory=lambda: dict(DEFAULT_BANK_ACCOUNTS),
        description="Mapping of account name to account number",
    )
    bank_accounts_web: dict[str, str] = Field(
        default_factory=dict,
        description="Mapping of account name to Collmex web dropdown text",
    )
    mm_accounts: dict[str, str] = Field(
        default_factory=dict,
        description="Mapping of MoneyMoney account name to config account name",
    )


def load_config() -> AppConfig:
    """Load config from XDG config file.

    Returns AppConfig with defaults if file doesn't exist.
    """
    path = config_path()
    if not path.exists():
        return AppConfig()

    with open(path, "rb") as f:
        data = tomllib.load(f)

    return AppConfig(
        bank_accounts=data.get("bank_accounts", dict(DEFAULT_BANK_ACCOUNTS)),
        bank_accounts_web=data.get("bank_accounts_web", {}),
        mm_accounts=data.get("mm_accounts", {}),
        web=WebConfig(**data.get("web", {})),
    )
