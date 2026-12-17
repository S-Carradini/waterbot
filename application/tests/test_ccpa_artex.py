"""
Tests for the CCPA / Unit 42 ARTEX remediation (branch security/ccpa-artex).

Every new control is off unless its environment variable is set, so each test
switches the control on with monkeypatch and checks both states.
No network: OpenAI and PostgreSQL are faked as in conftest.py.
"""
import json
from types import SimpleNamespace

import pytest

import guardrails
import security as websec

SECRET = "s" * 40


def _refusal(category):
    return guardrails._refuse(category, "test")


@pytest.fixture()
def origin_lock(monkeypatch):
    monkeypatch.setattr(websec, "ORIGIN_SECRET", SECRET)


# ---------------------------------------------------------------------------
# Origin lock (only Cloudflare may reach the app)
# ---------------------------------------------------------------------------
class TestOriginLock:
    def test_off_by_default(self):
        assert websec.ORIGIN_SECRET == ""
        assert not websec.origin_lock_blocks("/chat_api", {})

    def test_blocks_without_or_with_wrong_secret(self, origin_lock):
        assert websec.origin_lock_blocks("/chat_api", {})
        assert websec.origin_lock_blocks("/chat_api", {websec.ORIGIN_SECRET_HEADER: "wrong"})
        assert not websec.origin_lock_blocks("/chat_api", {websec.ORIGIN_SECRET_HEADER: SECRET})

    def test_health_check_and_riverbot_exempt(self, origin_lock):
        for path in ("/healthz", "/riverbot", "/riverbot_chat_api", "/riverbot-assets/river.jpg"):
            assert not websec.origin_lock_blocks(path, {}), path

    async def test_requests_without_secret_refused(self, client, origin_lock):
        for path in ("/", "/chat", "/admin/login", "/messages"):
            r = await client.get(path)
            assert r.status_code == 403, path
            assert r.json() == {"detail": "Forbidden."}
        r = await client.post("/chat_api", data={"user_query": "water"})
        assert r.status_code == 403

    async def test_requests_with_secret_pass(self, client, origin_lock):
        r = await client.get("/admin/login", headers={websec.ORIGIN_SECRET_HEADER: SECRET})
        assert r.status_code == 200

    async def test_health_check_passes_without_secret(self, client, origin_lock):
        r = await client.get("/healthz")
        assert r.status_code == 200 and r.json() == {"status": "ok"}

    async def test_riverbot_unchanged_with_lock_on(self, client, origin_lock):
        r = await client.post("/riverbot_chat_api", data={"user_query": "Hello river"})
        assert r.status_code == 200


class TestClientIp:
    @staticmethod
    def _request(headers):
        return SimpleNamespace(headers=headers, client=SimpleNamespace(host="10.0.0.1"))

    def test_uses_forwarded_for_when_lock_off(self):
        req = self._request({"x-forwarded-for": "1.1.1.1, 2.2.2.2", "cf-connecting-ip": "9.9.9.9"})
        assert websec.client_ip(req) == "2.2.2.2"

    def test_uses_cloudflare_ip_when_request_proved_origin(self, origin_lock):
        req = self._request({"x-forwarded-for": "1.1.1.1, 2.2.2.2", "cf-connecting-ip": "9.9.9.9",
                             websec.ORIGIN_SECRET_HEADER: SECRET})
        assert websec.client_ip(req) == "9.9.9.9"

    def test_forged_cloudflare_ip_ignored_without_secret(self, origin_lock):
        req = self._request({"x-forwarded-for": "2.2.2.2", "cf-connecting-ip": "9.9.9.9"})
        assert websec.client_ip(req) == "2.2.2.2"


# ---------------------------------------------------------------------------
# HSTS and database encryption settings
# ---------------------------------------------------------------------------
class TestHstsAndDbSsl:
    def test_hsts_off_by_default(self):
        assert "Strict-Transport-Security" not in websec.BASELINE_HEADERS
        assert "Strict-Transport-Security" not in websec.baseline_headers()

    def test_hsts_when_enabled(self):
        headers = websec.baseline_headers(enable_hsts=True, hsts_value="max-age=31536000")
        assert headers["Strict-Transport-Security"] == "max-age=31536000"
        assert headers["X-Content-Type-Options"] == "nosniff"

    async def test_hsts_header_sent_when_enabled(self, client, monkeypatch):
        monkeypatch.setitem(websec.BASELINE_HEADERS, "Strict-Transport-Security", "max-age=31536000")
        r = await client.get("/healthz")
        assert r.headers.get("strict-transport-security") == "max-age=31536000"

    async def test_hsts_not_on_riverbot(self, client, monkeypatch):
        monkeypatch.setitem(websec.BASELINE_HEADERS, "Strict-Transport-Security", "max-age=31536000")
        r = await client.get("/riverbot-old")
        assert "strict-transport-security" not in r.headers

    @pytest.mark.parametrize("value,expected", [
        (None, {}), ("", {}), ("bogus", {}), ("require", {"sslmode": "require"}),
        (" Verify-Full ", {"sslmode": "verify-full"}),
    ])
    def test_db_ssl_kwargs(self, value, expected):
        assert websec.db_ssl_kwargs(value) == expected

    def test_db_ssl_unset_by_default(self, main_module):
        assert main_module.DB_SSL_KWARGS == {}
        assert "sslmode" not in main_module.DB_PARAMS

    def test_vector_store_passes_ssl_setting(self, monkeypatch):
        from managers import pgvector_store
        seen = {}

        def fake_connect(url, **kwargs):
            seen.update(url=url, **kwargs)
            raise RuntimeError("stop")

        monkeypatch.setattr(pgvector_store.psycopg, "connect", fake_connect)
        store = pgvector_store.PgVectorStore(db_url="postgresql://x/y", connect_kwargs={"sslmode": "require"})
        with pytest.raises(RuntimeError):
            store._connect()
        assert seen == {"url": "postgresql://x/y", "sslmode": "require"}


# ---------------------------------------------------------------------------
# Least-privilege database account
# ---------------------------------------------------------------------------
class _FakeCursor:
    def __init__(self, row):
        self.row, self.executed = row, []

    def execute(self, sql, params=None):
        self.executed.append((sql, params))

    def fetchone(self):
        return self.row


class TestRestrictedDbAccount:
    @pytest.mark.parametrize("row,expected", [((True,), True), ((False,), False), (None, False)])
    def test_detects_restricted_account(self, main_module, row, expected):
        cur = _FakeCursor(row)
        assert main_module._restricted_account_for(cur, "messages") is expected
        assert cur.executed[0][1] == ("messages",)

    def test_role_script_grants_only_what_the_app_needs(self):
        import pathlib
        sql = (pathlib.Path(__file__).parent.parent / "scripts" / "create_app_db_role.sql").read_text()
        assert "pw text := 'CHANGE_ME';" in sql  # never commit a real password
        assert "GRANT SELECT, INSERT ON public.messages" in sql
        assert "GRANT UPDATE (reaction, user_comment) ON public.messages" in sql
        assert "GRANT SELECT ON public.rag_chunks" in sql
        for forbidden in ("DELETE", "TRUNCATE", "SUPERUSER TO", "GRANT ALL"):
            assert forbidden not in sql.split("-- Safe to re-run")[1].replace("NOSUPERUSER", ""), forbidden


# ---------------------------------------------------------------------------
# Attack-pattern alerts
# ---------------------------------------------------------------------------
import logging

import monitoring


class _Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


class TestSecurityMonitor:
    def test_refusal_burst_alerts_once_per_window(self):
        clock = _Clock()
        mon = monitoring.SecurityMonitor(clock=clock)
        results = [mon.record("refused", "203.0.113.5") for _ in range(8)]
        fired = [a for r in results for a in r if a["alert"] == "refusal_burst"]
        assert len(fired) == 1 and fired[0]["count"] == 5
        clock.t += 301  # next window: alerts again
        assert [a["alert"] for _ in range(5) for a in mon.record("refused", "203.0.113.5")] == ["refusal_burst"]

    def test_visitors_counted_separately_and_hashed(self):
        mon = monitoring.SecurityMonitor(clock=_Clock())
        for i in range(4):
            assert mon.record("refused", f"203.0.113.{i}") == []
        alert = [a for _ in range(5) for a in mon.record("refused", "198.51.100.7")][0]
        assert alert["visitor"] == monitoring.ip_hash("198.51.100.7")
        assert "198.51.100.7" not in json.dumps(alert)

    def test_flood_does_not_grow_memory(self):
        mon = monitoring.SecurityMonitor(clock=_Clock())
        for _ in range(5000):
            mon.record("origin_lock_blocked", "203.0.113.5")
        assert max(len(h) for h in mon._hits.values()) <= 10

    def test_old_events_expire(self):
        clock = _Clock()
        mon = monitoring.SecurityMonitor(clock=clock)
        for _ in range(4):
            mon.record("refused", "203.0.113.5")
        clock.t += 301
        assert mon.record("refused", "203.0.113.5") == []

    def test_site_wide_spike_needs_no_ip(self):
        mon = monitoring.SecurityMonitor(clock=_Clock())
        fired = [a["alert"] for _ in range(5) for a in mon.record("output_blocked", None)]
        assert fired == ["output_block_spike"]

    def test_admin_password_guessing(self):
        mon = monitoring.SecurityMonitor(clock=_Clock())
        fired = [a["alert"] for _ in range(3) for a in mon.record("admin_auth_failed", "203.0.113.9")]
        assert fired == ["admin_password_guessing"]

    def test_unrelated_events_never_alert(self):
        mon = monitoring.SecurityMonitor(clock=_Clock())
        assert all(mon.record("translate", "203.0.113.5") == [] for _ in range(100))

    @pytest.mark.parametrize("text,expected", [
        ("Contact me at test@example.com", True), ("<script>alert(1)</script>", True),
        ("' OR 1=1 --", True), ("{{7*7}}", True), ("../../etc/passwd", True), ("${jndi:ldap://x}", True),
        ("How much water does Phoenix use?", False), ("Email the ADWR office", False), ("", False),
    ])
    def test_canary_detection(self, text, expected):
        assert monitoring.is_canary(text) is expected

    def test_webhook_only_https(self):
        assert monitoring.SecurityMonitor(webhook_url="http://hooks.example").webhook_url is None
        assert monitoring.SecurityMonitor(webhook_url="https://hooks.example").webhook_url == "https://hooks.example"

    def test_webhook_payload_has_no_ip_or_text(self, monkeypatch):
        sent = {}

        class _Resp:
            def close(self):
                pass

        def fake_urlopen(request, timeout):
            sent["body"] = request.data.decode("utf-8")
            return _Resp()

        monkeypatch.setattr(monitoring.urllib.request, "urlopen", fake_urlopen)
        mon = monitoring.SecurityMonitor(webhook_url="https://hooks.example")
        mon._post({"alert": "refusal_burst", "count": 5, "window_s": 300,
                   "visitor": monitoring.ip_hash("203.0.113.5"), "last_event": "refused"})
        assert "refusal_burst" in sent["body"] and "203.0.113.5" not in sent["body"]

    def test_monitor_errors_never_break_requests(self, monkeypatch):
        def boom(*a, **k):
            raise RuntimeError("x")

        monkeypatch.setattr(monitoring.MONITOR, "record", boom)
        monitoring.record_event("refused")  # must not raise


class TestAlertsEndToEnd:
    @pytest.fixture(autouse=True)
    def fresh_monitor(self, monkeypatch):
        monkeypatch.setattr(monitoring, "MONITOR", monitoring.SecurityMonitor())

    async def test_repeated_refusals_raise_alert(self, session_client, main_module, caplog):
        main_module.guard.result = _refusal("off_topic")
        caplog.set_level(logging.INFO)
        for _ in range(5):
            r = await session_client.post("/chat_api", data={"user_query": "tell me a joke"},
                                          headers={"x-forwarded-for": "203.0.113.50"})
            assert r.status_code == 200
        alerts = [rec.getMessage() for rec in caplog.records if rec.getMessage().startswith("security_alert")]
        assert len(alerts) == 1 and '"refusal_burst"' in alerts[0]
        assert "203.0.113.50" not in alerts[0]

    @pytest.mark.parametrize("category", ["screening_error", "self_harm"])
    async def test_outages_and_distress_never_look_like_attacks(self, session_client, main_module, caplog, category):
        main_module.guard.result = _refusal(category)
        caplog.set_level(logging.INFO)
        for _ in range(8):
            await session_client.post("/chat_api", data={"user_query": "water"})
        messages = [rec.getMessage() for rec in caplog.records]
        assert sum('"refused"' in m for m in messages) == 8  # still logged
        assert not any(m.startswith("security_alert") for m in messages)

    async def test_canary_input_logged_and_answer_unchanged(self, session_client, caplog):
        caplog.set_level(logging.INFO)
        r = await session_client.post("/chat_api", data={"user_query": "my email is test@example.com"})
        assert r.status_code == 200
        messages = [rec.getMessage() for rec in caplog.records]
        assert any('"canary_input"' in m and m.startswith("security_event") for m in messages)
        assert any('"alert": "canary_input"' in m for m in messages)
        assert not any("test@example.com" in m for m in messages if m.startswith("security_"))


# ---------------------------------------------------------------------------
# Vulnerability-disclosure contact and Dependabot
# ---------------------------------------------------------------------------
class TestDisclosure:
    def test_security_txt_off_without_contact(self):
        assert websec.security_txt(None) is None
        assert websec.security_txt("") is None
        assert websec.security_txt("someone@asu.edu") is None  # must be mailto: or https://

    def test_security_txt_body(self):
        body = websec.security_txt("mailto:security@example.edu", "https://github.com/x/y/security/policy",
                                   now=1_800_000_000)
        assert body.splitlines() == [
            "Contact: mailto:security@example.edu",
            "Expires: 2027-07-16T08:00:00Z",
            "Preferred-Languages: en, es",
            "Policy: https://github.com/x/y/security/policy",
        ]

    async def test_route_404_until_configured(self, client, monkeypatch):
        monkeypatch.delenv("SECURITY_CONTACT", raising=False)
        assert (await client.get("/.well-known/security.txt")).status_code == 404

    async def test_route_serves_contact(self, client, monkeypatch):
        monkeypatch.setenv("SECURITY_CONTACT", "mailto:security@example.edu")
        r = await client.get("/.well-known/security.txt")
        assert r.status_code == 200 and r.text.startswith("Contact: mailto:security@example.edu")
        assert r.headers["content-type"].startswith("text/plain")

    def test_dependabot_security_updates_only(self):
        import pathlib
        import yaml
        cfg = yaml.safe_load((pathlib.Path(__file__).parents[2] / ".github" / "dependabot.yml").read_text())
        ecosystems = {u["package-ecosystem"]: u for u in cfg["updates"]}
        assert set(ecosystems) == {"pip", "npm", "github-actions"}
        assert all(u["open-pull-requests-limit"] == 0 for u in cfg["updates"])


# ---------------------------------------------------------------------------
# Blue answers move to GPT-6.1 Terra; Riverbot keeps its own model
# ---------------------------------------------------------------------------
from adapters import openai as openai_adapter


class TestBlueModel:
    def test_default_is_terra_with_no_reasoning(self):
        assert openai_adapter.BLUE_CHAT_MODEL == "gpt-6.1-terra"
        assert openai_adapter.blue_model_settings() == {"model": "gpt-6.1-terra", "reasoning_effort": "none"}

    def test_rollback_to_gpt41_drops_reasoning_setting(self):
        assert openai_adapter.blue_model_settings("gpt-4.1", "none") == {"model": "gpt-4.1"}

    async def test_generate_blue_sends_terra_settings(self, monkeypatch):
        calls = []

        def create(**kwargs):
            calls.append(kwargs)
            msg = SimpleNamespace(content="Water answer\nline two")
            return SimpleNamespace(choices=[SimpleNamespace(message=msg)], usage=None)

        adapter = openai_adapter.OpenAIAdapter.__new__(openai_adapter.OpenAIAdapter)
        adapter.model_id = "gpt-4.1"
        adapter._blue_client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
        out = await adapter.generate_blue([{"role": "user", "content": "hi"}], max_completion_tokens=50, temperature=0.5)
        assert out == "Water answer<br>line two"
        assert calls[0]["model"] == "gpt-6.1-terra" and calls[0]["reasoning_effort"] == "none"
        assert calls[0]["temperature"] == 0.5 and calls[0]["max_completion_tokens"] == 50

    def test_riverbot_model_unchanged(self):
        import pathlib
        src = (pathlib.Path(__file__).parent.parent / "main.py").read_text(encoding="utf-8")
        assert 'OpenAIAdapter("gpt-4.1")' in src  # Riverbot's generate_response still uses model_id


# ---------------------------------------------------------------------------
# Fixes for the OWASP ZAP findings (12 Dec 2026)
# ---------------------------------------------------------------------------
class TestZapFindings:
    @pytest.mark.parametrize("reaction,status", [
        ("1", 200), ("0", 200), ("-1", 200), ("reaction", 400), ("99999999", 400), ("1 OR 1=1", 400)])
    async def test_bad_rating_is_a_bad_request_not_a_server_error(self, client, reaction, status):
        r = await client.post("/submit_rating_api", data={"message_id": "1", "reaction": reaction})
        assert r.status_code == status

    def test_pinned_cdn_files_have_integrity_hashes(self):
        import pathlib
        import re
        root = pathlib.Path(__file__).parents[2]
        for page in ("frontend/index.html", "application/templates/admin_login.html", "application/templates/admin_data.html"):
            html = (root / page).read_text(encoding="utf-8")
            tags = re.findall(r"<(?:script|link)[^>]*https://(?:cdnjs|cdn\.jsdelivr)[^>]*>", html)
            assert tags, page
            assert all('integrity="sha' in t and 'crossorigin="anonymous"' in t for t in tags), page
