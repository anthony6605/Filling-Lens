import pytest

from filinglens.config import REPO_ROOT, Settings, load_tickers, load_yaml


def test_sec_user_agent_format(settings):
    assert settings.sec_user_agent == "FilingLens Test User test@example.com"


@pytest.mark.parametrize(
    ("name", "email"), [("", "a@b.com"), ("Name", ""), ("Name", "not-an-email")]
)
def test_sec_user_agent_requires_name_and_email(name, email):
    s = Settings(_env_file=None, sec_user_agent_name=name, sec_user_agent_email=email)
    with pytest.raises(ValueError, match="SEC_USER_AGENT"):
        _ = s.sec_user_agent


def test_secrets_never_in_repr_or_dump(settings):
    assert "sk-ant-test-secret" not in repr(settings)
    dumped = str(settings.safe_dump())
    assert "sk-ant-test-secret" not in dumped
    assert "supersecret" not in dumped
    assert settings.safe_dump()["anthropic_api_key"] == "***"


def test_empty_api_key_is_none():
    assert Settings(_env_file=None, anthropic_api_key="").anthropic_api_key is None


@pytest.mark.parametrize("rate", [5.01, 6, 10, 11])
def test_sec_rate_limit_capped_well_under_sec_maximum(rate):
    with pytest.raises(ValueError):
        Settings(_env_file=None, sec_max_requests_per_second=rate)


def test_sec_rate_limit_default_is_five():
    assert Settings(_env_file=None).sec_max_requests_per_second == 5


def test_dev_companies_list(settings):
    tickers = load_tickers(settings)
    assert len(tickers) == 10
    assert {"AAPL", "MSFT"} <= set(tickers)


def test_full_env_uses_companies_yaml():
    s = Settings(_env_file=None, filinglens_env="full")
    assert s.companies_file.name == "companies.yaml"


def test_llm_config_has_prices_for_every_model():
    cfg = load_yaml("llm.yaml", REPO_ROOT / "config")
    models = {t["model"] for t in cfg["tasks"].values()}
    assert models <= set(cfg["prices"])
    assert set(cfg["tasks"]) == {"route", "extract_risks", "explain_changes", "answer", "judge"}


def test_alert_items_config():
    cfg = load_yaml("alerts.yaml", REPO_ROOT / "config")
    assert set(cfg["eight_k_items"]) == {"1.01", "2.01", "2.02", "5.02"}
