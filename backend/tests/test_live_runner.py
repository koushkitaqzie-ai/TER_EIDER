from scripts.run_live_workers import redact_line


def test_live_worker_log_redaction_covers_credentials_database_and_admin_ids():
    token = "123456789:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghi"
    secret_key = "a-very-long-secret-key-that-must-not-leak"
    database_url = "postgresql+psycopg://cts:private-password@db.example.test:5432/cts?sslmode=require"
    line = f"sending bot{token} with key {secret_key} using {database_url}; admin chat=987654321"

    safe = redact_line(line, (token, secret_key), (987654321,))

    assert token not in safe
    assert secret_key not in safe
    assert database_url not in safe
    assert "private-password" not in safe
    assert "987654321" not in safe
    assert "[REDACTED_BOT_TOKEN]" in safe
    assert "[REDACTED_ADMIN_ID]" in safe
    assert "[REDACTED_DATABASE_URL]" in safe
