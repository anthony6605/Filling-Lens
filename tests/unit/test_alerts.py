"""Alert config, email text and senders (no database, no network)."""

from datetime import UTC, date, datetime
from typing import ClassVar

import httpx
import pytest

from filinglens.alerts import sender as sender_mod
from filinglens.alerts.emails import render
from filinglens.alerts.rules import AlertConfig, Candidate
from filinglens.alerts.sender import LogSender, SmtpSender, get_sender
from filinglens.config import Settings
from filinglens.product.ui import Api, ApiError, cut, linkify, pct, pp, usd

CFG = AlertConfig.from_dict(
    {
        "watchlist": ["nvda", "AAPL"],
        "eight_k_items": {"2.02": "Results of operations", "5.02": "Officer change"},
        "periodic_forms": ["10-K", "10-Q"],
    }
)


def cand(**kw):
    base = dict(
        accession_no="0001045810-26-000100",
        cik="0001045810",
        ticker="NVDA",
        company="NVIDIA CORP",
        form="8-K",
        filed_at=date(2026, 12, 9),
        listed_at=datetime(2026, 12, 9, 12, tzinfo=UTC),
        primary_doc="nvda-8k.htm",
        items=("5.02", "9.01"),
        kind="8-K",
        matched_items=("5.02",),
    )
    return Candidate(**{**base, **kw})


def test_config_from_repo_file():
    cfg = AlertConfig.load()
    assert set(cfg.eight_k_items) == {"1.01", "2.01", "2.02", "5.02"}
    assert cfg.periodic_forms == ("10-K", "10-Q")
    assert cfg.wait_forms == ("10-K",)  # pipeline.yaml extract_risk_forms (not 10-Q)


def test_config_validation():
    assert CFG.watchlist == ("NVDA", "AAPL")
    with pytest.raises(ValueError, match="watchlist"):
        AlertConfig.from_dict({"watchlist": []})
    with pytest.raises(ValueError):
        AlertConfig.from_dict({"watchlist": ["A"], "max_attempts": 0})


def test_8k_email():
    e = render(cand(), CFG)
    assert e.subject == "[FilingLens] NVDA 8-K: 5.02 Officer change"
    assert "NVIDIA CORP (NVDA) filed an 8-K on 2026-12-09." in e.body
    assert "Other items in the filing: 9.01" in e.body
    assert (
        "https://www.sec.gov/Archives/edgar/data/1045810/000104581026000100/nvda-8k.htm" in e.body
    )
    amended = render(cand(form="8-K/A", matched_items=("2.02", "5.02")), CFG)
    assert amended.subject == (
        "[FilingLens] NVDA 8-K/A (amendment): 2.02 Results of operations; 5.02 Officer change"
    )


def test_10k_email_with_report():
    changes = {
        "fiscal_year": 2026,
        "prior_fiscal_year": 2025,
        "has_report": True,
        "new_risk_count": 1,
        "removed_risk_count": 0,
        "rewritten_risk_count": 2,
        "sections_changed": 3,
        "new_risk_titles": ["Export controls on AI chips could hurt sales."],
        "number_moves": [
            {"label": "Gross margin", "value": 71.07, "prior_value": 74.99, "change_pp": -3.92}
        ],
        "report": "Export rules tightened [r:1, s:2]. Margin fell [f:NVDA:gross_margin:FY2026].",
        "report_citations": {
            "r:1": {"kind": "risk", "title": "Export controls", "sec_url": "https://sec/1a"},
            "s:2": {"kind": "stat", "item": "1A", "sec_url": "https://sec/stats"},
            "f:NVDA:gross_margin:FY2026": {"kind": "fact", "metric": "gross_margin"},
            "p:9": {"kind": "paragraph", "section": "Item 7", "sec_url": "https://sec/7"},
        },
    }
    e = render(cand(form="10-K", kind="periodic", matched_items=(), changes=changes), CFG)
    assert e.subject == "[FilingLens] NVDA filed its 10-K for fiscal 2026: what changed"
    assert "Risk factors: 1 new, 0 removed, 2 rewritten" in e.body
    assert "  - Export controls on AI chips could hurt sales." in e.body
    assert "  Gross margin: 75.0% -> 71.1% (-3.9 pp)" in e.body
    assert "[r:1] Export controls\n        https://sec/1a" in e.body
    assert "[s:2] Item 1A: paragraph counts" in e.body
    assert "[p:9]" not in e.body  # only sources the report actually cites


def test_periodic_email_without_report_says_why():
    e = render(cand(form="10-Q", kind="periodic", matched_items=(), note="Not for 10-Qs."), CFG)
    assert e.subject == "[FilingLens] NVDA filed its 10-Q"
    assert "Not for 10-Qs." in e.body


def test_log_sender_prints(capsys):
    LogSender(["a@example.com"]).send(render(cand(), CFG))
    out = capsys.readouterr().out
    assert "SMTP_HOST not set" in out and "To: a@example.com" in out
    assert "Subject: [FilingLens] NVDA 8-K: 5.02 Officer change" in out


def _settings(**kw):
    return Settings(_env_file=None, **kw)


def test_get_sender_picks_log_without_smtp():
    s = get_sender(_settings(alert_email_to="x@example.com, y@example.com"))
    assert s.channel == "log" and s.recipients == ["x@example.com", "y@example.com"]


def test_smtp_sender_requires_recipients_and_sender():
    with pytest.raises(ValueError, match="ALERT_EMAIL_TO"):
        get_sender(_settings(smtp_host="smtp.example.com"))
    with pytest.raises(ValueError, match="ALERT_EMAIL_FROM"):
        get_sender(_settings(smtp_host="smtp.example.com", alert_email_to="a@example.com"))


class FakeSmtp:
    instances: ClassVar[list] = []

    def __init__(self, host, port, timeout=None, **_):
        self.host, self.port, self.calls = host, port, []
        FakeSmtp.instances.append(self)

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False

    def starttls(self, context=None):
        self.calls.append("starttls")

    def login(self, user, password):
        self.calls.append(("login", user, password))

    def send_message(self, msg):
        self.calls.append(("send", msg["To"], msg["Subject"], msg.get_content()))


def test_smtp_sender_uses_starttls_and_login(monkeypatch):
    FakeSmtp.instances = []
    monkeypatch.setattr(sender_mod.smtplib, "SMTP", FakeSmtp)
    s = SmtpSender(
        _settings(
            smtp_host="smtp.example.com",
            smtp_port=587,
            smtp_user="bot@example.com",
            smtp_password="app-password",
            alert_email_to="me@example.com",
        )
    )
    s.send(render(cand(), CFG))
    smtp = FakeSmtp.instances[0]
    assert (smtp.host, smtp.port) == ("smtp.example.com", 587)
    assert smtp.calls[0] == "starttls"
    assert smtp.calls[1] == ("login", "bot@example.com", "app-password")
    assert smtp.calls[2][1:3] == ("me@example.com", "[FilingLens] NVDA 8-K: 5.02 Officer change")


# ----------------------------------------------------------------------------- dashboard helpers
def test_linkify_groups_and_unknown_refs():
    urls = {"r:3": "https://a", "p:5": "https://b"}
    assert linkify("New AI risks [r:3, p:5].", urls) == (
        "New AI risks \\[[r:3](https://a), [p:5](https://b)\\]."
    )
    assert linkify("Plain [x:9] and [not a ref]", urls) == "Plain \\[x:9\\] and [not a ref]"
    assert linkify("[f:MSFT:operating_margin:FY2026]", {}) == (
        "\\[f:MSFT:operating_margin:FY2026\\]"
    )


def test_formatting():
    assert usd(478_834_000_000) == "$478.8B"
    assert usd(-2_500_000) == "-$2.5M"
    assert usd(1_200_000_000_000) == "$1.2T"
    assert usd(None) == pct(None) == "n/a"
    assert pct(48.7856) == "48.8%"
    assert pp(-1.66) == "-1.7 pp" and pp(None) is None
    assert cut("a  b   c", 10) == "a b c" and cut("abcdefghij", 5) == "abcd…"


def test_api_client_raises_with_detail():
    def handler(request):
        if request.url.path == "/companies/ZZZ/risks":
            return httpx.Response(404, json={"detail": "unknown ticker 'ZZZ'"})
        return httpx.Response(200, json={"ok": True, "params": dict(request.url.params)})

    api = Api("http://test", transport=httpx.MockTransport(handler))
    assert api.get("/x", a=1, b=None) == {"ok": True, "params": {"a": "1"}}
    with pytest.raises(ApiError) as e:
        api.get("/companies/ZZZ/risks")
    assert e.value.status == 404 and e.value.detail == "unknown ticker 'ZZZ'"
