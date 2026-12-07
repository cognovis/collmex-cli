"""Tests for the XDG app config."""

from unittest.mock import patch

from collmex_cli.app_config import load_config

# =============================================================================
# AppConfig / XDG tests
# =============================================================================


class TestAppConfig:
    """Tests for XDG config loading."""

    def test_load_config_no_file(self, tmp_path):
        """Without config file, returns empty bank_accounts."""
        with patch("collmex_cli.app_config.config_path", return_value=tmp_path / "nonexistent.toml"):
            cfg = load_config()
        assert cfg.bank_accounts == {}

    def test_load_config_xdg(self, tmp_path):
        """Config is loaded from XDG path."""
        config_file = tmp_path / "config.toml"
        config_file.write_text('[bank_accounts]\nGeschaeftskonto = 1200\nTagesgeld = 1210\n')
        with patch("collmex_cli.app_config.config_path", return_value=config_file):
            cfg = load_config()
        assert cfg.bank_accounts == {"Geschaeftskonto": 1200, "Tagesgeld": 1210}

    def test_xdg_config_home_respected(self, tmp_path, monkeypatch):
        """XDG_CONFIG_HOME env var is used when set."""
        monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
        from collmex_cli.app_config import config_path
        assert config_path() == tmp_path / "collmex-cli" / "config.toml"


    def test_web_section_is_loaded(self, tmp_path, monkeypatch):
        config_dir = tmp_path / "collmex-cli"
        config_dir.mkdir()
        (config_dir / "config.toml").write_text('[web]\nbrowser = "firefox"\nkeep_session = true\n')
        monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))

        cfg = load_config()

        assert cfg.web.browser == "firefox"
        assert cfg.web.session == "collmex"
        assert cfg.web.keep_session is True
