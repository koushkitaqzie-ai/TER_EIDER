import pytest

from tests.factories import user


@pytest.mark.asyncio
async def test_paper_account_environment_is_server_owned(
    client,
    db,
) -> None:
    await user(db)
    await db.commit()
    login = await client.post(
        "/api/auth/login",
        json={
            "email": "owner@example.test",
            "password": "correct-horse-battery-staple",
        },
    )
    csrf = login.json()["csrf_token"]

    response = await client.post(
        "/api/paper/accounts",
        headers={"X-CSRF-Token": csrf},
        json={
            "name": "paper-one",
            "exchange_code": "binance",
            "quote_asset": "USDT",
            "initial_balance": "10000",
        },
    )
    assert response.status_code == 201
    assert response.json()["environment"] == "paper"

    response = await client.post(
        "/api/paper/accounts",
        headers={"X-CSRF-Token": csrf},
        json={
            "name": "forbidden-environment",
            "exchange_code": "binance",
            "quote_asset": "USDT",
            "initial_balance": "10000",
            "environment": "live",
        },
    )
    assert response.status_code == 422
