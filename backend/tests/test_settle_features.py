import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.transaction import Transaction


@pytest.mark.asyncio
async def test_partial_settle_transaction_creates_remaining_pending(
    client: AsyncClient, db_session: AsyncSession
):
    owners_res = await client.get("/api/v1/owners")
    owner_id = owners_res.json()[0]["id"]
    cards_res = await client.get("/api/v1/cards")
    card_id = cards_res.json()[0]["id"]
    cats_res = await client.get("/api/v1/categories")
    cat_id = cats_res.json()[0]["id"]

    # Criar conta de R$ 240,00 pendente
    create_res = await client.post(
        "/api/v1/transactions",
        json={
            "dt_lcto": "2026-12-15T12:00:00Z",
            "description": "Imposto federal",
            "value": 240.00,
            "owner_id": owner_id,
            "card_id": card_id,
            "type_id": cat_id,
            "invoice_month": "2026-12",
            "is_paid": False,
        },
    )
    assert create_res.status_code == 201
    tx_id = create_res.json()["id"]

    # Quitar parcialmente R$ 100,00
    settle_res = await client.post(
        f"/api/v1/transactions/{tx_id}/partial-settle",
        json={"paid_amount": 100.00},
    )
    assert settle_res.status_code == 200
    items = settle_res.json()
    assert len(items) == 2

    paid_tx, rem_tx = items[0], items[1]
    assert paid_tx["id"] == tx_id
    assert paid_tx["value"] == 100.00
    assert paid_tx["is_paid"] is True

    assert rem_tx["value"] == 140.00
    assert rem_tx["is_paid"] is False
    assert rem_tx["owner_id"] == owner_id
    assert rem_tx["card_id"] == card_id


@pytest.mark.asyncio
async def test_settle_all_transactions_by_card(
    client: AsyncClient, db_session: AsyncSession
):
    owners_res = await client.get("/api/v1/owners")
    owner_id = owners_res.json()[0]["id"]
    cats_res = await client.get("/api/v1/categories")
    cat_id = cats_res.json()[0]["id"]

    # Criar 2 cartões
    c1 = (await client.post("/api/v1/cards", json={"card_name": "Cartao Quitar A", "total_limit": 1000})).json()["id"]
    c2 = (await client.post("/api/v1/cards", json={"card_name": "Cartao Manter B", "total_limit": 1000})).json()["id"]

    # Lançar 2 pendentes no Cartão A e 1 pendente no Cartão B
    for desc, val, cid in [("Compra A1", 50.0, c1), ("Compra A2", 75.5, c1), ("Compra B1", 90.0, c2)]:
        r = await client.post(
            "/api/v1/transactions",
            json={
                "dt_lcto": "2026-12-10T12:00:00Z",
                "description": desc,
                "value": val,
                "owner_id": owner_id,
                "card_id": cid,
                "type_id": cat_id,
                "invoice_month": "2026-12",
                "is_paid": False,
            },
        )
        assert r.status_code == 201

    # Quitar todas do Cartão A
    res = await client.post(
        "/api/v1/transactions/settle-by-card",
        json={"card_id": c1, "month": "2026-12", "include_forecasts": False},
    )
    assert res.status_code == 200
    data = res.json()
    assert data["settled_count"] == 2
    assert data["settled_amount"] == 125.50

    # Verificar que Cartão A está 100% pago e Cartão B continua pendente
    db_session.expire_all()
    txs_a = (await db_session.execute(select(Transaction).where(Transaction.card_id == c1))).scalars().all()
    assert all(t.is_paid is True for t in txs_a)

    txs_b = (await db_session.execute(select(Transaction).where(Transaction.card_id == c2))).scalars().all()
    assert all(t.is_paid is False for t in txs_b)
