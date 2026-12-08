from scripts.run_live_workers import _is_loopback_host, redact_line, worker_environment


def test_live_worker_log_redaction_covers_credentials_database_and_admin_ids():
    token = "123456789:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghi"
    secret_key = "a-very-long-secret-key-that-must-not-leak"
    database_url = "postgresql+psycopg://cts:private-password@db.example.test:5432/cts?sslmode=require"
    internal_id = "123e4567-e89b-42d3-a456-426614174000"
    line = (
        f"sending bot{token} with key {secret_key} using {database_url}; "
        f"admin chat=987654321 alert={internal_id}"
    )

    safe = redact_line(line, (token, secret_key), (987654321,))

    assert token not in safe
    assert secret_key not in safe
    assert database_url not in safe
    assert "private-password" not in safe
    assert "987654321" not in safe
    assert "[REDACTED_BOT_TOKEN]" in safe
    assert "[REDACTED_ADMIN_ID]" in safe
    assert "[REDACTED_DATABASE_URL]" in safe
    assert internal_id not in safe
    assert "[REDACTED_ID]" in safe


def test_loopback_database_can_use_local_postgres_without_tls_but_remote_cannot():
    assert _is_loopback_host("localhost")
    assert _is_loopback_host("127.0.0.1")
    assert _is_loopback_host("::1")
    assert not _is_loopback_host("db.example.test")
    assert not _is_loopback_host(None)


def test_worker_environment_exposes_telegram_credentials_only_to_alert_worker():
    source = {
        "PATH": "/usr/bin",
        "CTS_DATABASE_URL": "postgresql+psycopg://user:password@host/database?sslmode=require",
        "CTS_SECRET_KEY": "a-long-secret-value-that-is-not-logged",
        "TELEGRAM_BOT_TOKEN": "123456789:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghi",
        "TELEGRAM_ADMIN_IDS": "987654321",
        "UNRELATED_GITHUB_SECRET": "must-not-be-forwarded",
    }

    feed_env = worker_environment("feed", source)
    engine_env = worker_environment("engine", source)
    alert_env = worker_environment("alert", source)

    assert feed_env["CTS_ROLE"] == "feed"
    assert engine_env["CTS_ROLE"] == "engine"
    assert alert_env["CTS_ROLE"] == "alert"
    for env in (feed_env, engine_env):
        assert "TELEGRAM_BOT_TOKEN" not in env
        assert "TELEGRAM_ADMIN_IDS" not in env
        assert "UNRELATED_GITHUB_SECRET" not in env
    assert alert_env["TELEGRAM_BOT_TOKEN"] == source["TELEGRAM_BOT_TOKEN"]
    assert alert_env["TELEGRAM_ADMIN_IDS"] == source["TELEGRAM_ADMIN_IDS"]
    assert "UNRELATED_GITHUB_SECRET" not in alert_env
