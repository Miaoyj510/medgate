import pytest
from pydantic import ValidationError

from medgate import config


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    """隔离宿主机环境变量，避免全局 DATABASE_URL/APP_ENV 导致假红（评审 S9）。"""
    for key in ("APP_ENV", "LOG_LEVEL", "LLM_MODE", "MINIMAX_API_KEY", "DATABASE_URL"):
        monkeypatch.delenv(key, raising=False)


def test_defaults_are_dev_and_sqlite():
    s = config.get_settings()
    assert s.app_env == "dev"
    assert s.llm_mode == "stub"
    assert s.is_sqlite is True
    # 未配置 API Key 时不得外发
    assert s.llm_enabled is False


def test_env_override(monkeypatch):
    monkeypatch.setenv("APP_ENV", "prod")
    monkeypatch.setenv("LOG_LEVEL", "warning")
    monkeypatch.setenv("LLM_MODE", "api")
    monkeypatch.setenv("MINIMAX_API_KEY", "dummy-key")
    config.get_settings.cache_clear()

    s = config.get_settings()
    assert s.app_env == "prod"
    assert s.log_level == "WARNING"
    assert s.llm_enabled is True


@pytest.mark.parametrize(
    "field,value",
    [("APP_ENV", "unknown"), ("LOG_LEVEL", "LOUD"), ("LLM_MODE", "magic")],
)
def test_invalid_values_are_rejected(monkeypatch, field, value):
    monkeypatch.setenv(field, value)
    config.get_settings.cache_clear()
    with pytest.raises(ValidationError):
        config.get_settings()


def test_public_fingerprint_hides_secret(monkeypatch):
    monkeypatch.setenv("MINIMAX_API_KEY", "super-secret-value")
    config.get_settings.cache_clear()
    s = config.get_settings()
    fingerprint = s.public_fingerprint()
    assert "super-secret-value" not in str(fingerprint)
    assert fingerprint["minimax_key_set"] is True


def test_repr_does_not_leak_secret(monkeypatch):
    """SecretStr：repr 里不能出现明文密钥（评审 S2）。"""
    monkeypatch.setenv("MINIMAX_API_KEY", "super-secret-value")
    config.get_settings.cache_clear()
    assert "super-secret-value" not in repr(config.get_settings())


def test_empty_secret_is_falsy(monkeypatch):
    """空 SecretStr 本身是 truthy，必须显式取 value 判断（评审 S2 联动点）。"""
    monkeypatch.setenv("LLM_MODE", "api")
    config.get_settings.cache_clear()
    s = config.get_settings()
    assert s.llm_enabled is False
