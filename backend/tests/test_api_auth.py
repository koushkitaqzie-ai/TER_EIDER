import pytest

from tests.factories import user


@pytest.mark.asyncio
async def test_login_and_me(client, db) -> None:
    await user(db)
    await db.commit()

    response = await client.post(
        "/api/auth/login",
        json={
            "email": "owner@example.test",
            "password": "correct-horse-battery-staple",
        },
    )
    assert response.status_code == 200
    assert response.json()["user"]["role"] == "owner"

    response = await client.get("/api/auth/me")
    assert response.status_code == 200


@pytest.mark.asyncio
async def test_float_input_is_refused(client, db) -> None:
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
        "/api/demo/accounts",
        headers={"X-CSRF-Token": csrf},
        json={
            "name": "demo",
            "exchange_code": "binance",
            "quote_asset": "USDT",
            "initial_balance": 1000.5,
        },
    )
    assert response.status_code == 422
