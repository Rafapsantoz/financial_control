from unittest.mock import AsyncMock, patch
import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.transaction import Transaction
from app.schemas.invoice import ExtractedInvoiceItem, ExtractedInvoiceResponse


@pytest.mark.asyncio
async def test_manual_transaction_prolongs_installments_with_same_owner(
    client: AsyncClient, db_session: AsyncSession
):
    """
    Validação 1: Ao lançar manualmente uma compra parcelada (ex: 2/3 em outubro para a Mãe)
    com replicate_installments=True, prolonga a parcela 3/3 para novembro com o MESMO dono.
    """
    owners_res = await client.get("/api/v1/owners")
    owners_map = {o["name"]: o["id"] for o in owners_res.json()}
    mae_id = owners_map["Mãe"]

    cards_res = await client.get("/api/v1/cards")
    card_id = cards_res.json()[0]["id"]

    cats_res = await client.get("/api/v1/categories")
    cat_id = cats_res.json()[0]["id"]

    payload = {
        "dt_lcto": "2026-10-15T12:00:00Z",
        "description": "LOJA EXEMPLO PARC02/03",
        "value": 150.00,
        "owner_id": mae_id,
        "card_id": card_id,
        "type_id": cat_id,
        "cur_parcs": 2,
        "total_parcs": 3,
        "invoice_month": "2026-10",
        "is_paid": False,
        "is_forecast": False,
        "replicate_installments": True,
    }
    res = await client.post("/api/v1/transactions", json=payload)
    assert res.status_code == 201

    # Verificar que a parcela 3/3 foi projetada em 2026-11 para a MESMA dona (Mãe)
    nov_txs = (
        await db_session.execute(
            select(Transaction).where(
                Transaction.invoice_month == "2026-11",
                Transaction.cur_parcs == 3,
                Transaction.total_parcs == 3,
            )
        )
    ).scalars().all()

    assert len(nov_txs) == 1
    projected = nov_txs[0]
    assert projected.owner_id == mae_id
    assert projected.card_id == card_id
    assert projected.value == 150.00
    assert projected.is_forecast is True
    assert "PARC03/03" in projected.description


@pytest.mark.asyncio
async def test_uniqueness_detects_projected_forecast_and_promotes_without_duplication(
    client: AsyncClient, db_session: AsyncSession
):
    """
    Validação 2:
    1) Fatura de outubro lança parcela 1/3 da Mãe e prolonga 2/3 (nov) e 3/3 (dez) como previsão.
    2) Quando a fatura real de novembro chega com a parcela 2/3 (data original de outubro,
       descrição PARC02/03 e diferença de R$ 0,02 de arredondamento), o extrator:
       - Detecta match com a previsão existente (`duplicate_match_type == 'forecast'`)
       - Preserva o dono original (`Mãe`)
       - Retorna `matched_transaction_id`
    3) Ao confirmar a fatura de novembro (`confirm_forecast`), a previsão existente é
       efetivada (`is_forecast=False`) SEM duplicar linhas no banco!
    4) Se tentar extrair a mesma fatura novamente, detecta como `duplicate_match_type == 'exact'`.
    """
    owners_res = await client.get("/api/v1/owners")
    owners_map = {o["name"]: o["id"] for o in owners_res.json()}
    mae_id = owners_map["Mãe"]

    cards_res = await client.get("/api/v1/cards")
    card_id = cards_res.json()[0]["id"]

    cats_res = await client.get("/api/v1/categories")
    cat_id = cats_res.json()[0]["id"]

    # Passo 1: Confirmar fatura de outubro com parcela 1/3 da Mãe (prolongando para nov e dez)
    oct_payload = {
        "card_id": card_id,
        "target_month": "2026-10",
        "project_all_installments": True,
        "project_future_installments": True,
        "items": [
            {
                "purchase_date": "2026-10-05",
                "description": "LOJAS UNIAO 1APARC01/03",
                "amount": 100.00,
                "owner_id": mae_id,
                "type_id": cat_id,
                "cur_parcs": 1,
                "total_parcs": 3,
                "project_installments": True,
            }
        ],
    }
    res_oct = await client.post("/api/v1/invoices/confirm", json=oct_payload)
    assert res_oct.status_code == 201
    assert res_oct.json()["confirmed_count"] == 3  # 1/3 (out), 2/3 (nov), 3/3 (dez)

    # Conferir que a parcela 2/3 de novembro existe como forecast e pertence à Mãe
    nov_before = (
        await db_session.execute(
            select(Transaction).where(
                Transaction.invoice_month == "2026-11",
                Transaction.cur_parcs == 2,
                Transaction.total_parcs == 3,
            )
        )
    ).scalars().all()
    assert len(nov_before) == 1
    forecast_id = nov_before[0].id
    assert nov_before[0].is_forecast is True
    assert nov_before[0].owner_id == mae_id

    # Passo 2: Simular extração da fatura REAL de novembro com data original de outubro e R$ 99,98 (arredondamento)
    mock_nov_response = ExtractedInvoiceResponse(
        bank_or_issuer="Nubank",
        invoice_month_year="2026-11",
        total_invoice_amount=99.98,
        items=[
            ExtractedInvoiceItem(
                purchase_date="2026-10-05",  # Data original da compra (outubro!)
                description="LOJAS UNIAO 1APARC02/03",
                amount=99.98,  # Diferença de 2 centavos
                current_installment=2,
                total_installments=3,
                suggested_category="Outros",
                suggested_owner=None,  # Sem heurística — deve herdar Mãe da previsão!
            )
        ],
    )

    with patch(
        "app.services.gemini_service.call_gemini_structured_extraction",
        new_callable=AsyncMock,
        return_value=mock_nov_response,
    ):
        ext_res = await client.post(
            f"/api/v1/invoices/extract?card_id={card_id}",
            files={"file": ("fatura_nov.pdf", b"%PDF-1.4 fake pdf content", "application/pdf")},
        )
        assert ext_res.status_code == 200
        ext_data = ext_res.json()
        assert len(ext_data["items"]) == 1
        item = ext_data["items"][0]
        assert item["is_duplicate"] is True
        assert item["duplicate_match_type"] == "forecast"
        assert item["matched_transaction_id"] == forecast_id
        assert item["owner_id"] == mae_id  # Preservou o responsável original!
        assert "já prevista" in (item["duplicate_reason"] or "")

    # Passo 3: Confirmar a fatura de novembro com duplicate_resolution='confirm_forecast'
    nov_confirm_payload = {
        "card_id": card_id,
        "target_month": "2026-11",
        "project_all_installments": True,
        "project_future_installments": True,
        "items": [
            {
                "purchase_date": "2026-10-05",
                "description": "LOJAS UNIAO 1APARC02/03",
                "amount": 99.98,
                "owner_id": mae_id,
                "type_id": cat_id,
                "cur_parcs": 2,
                "total_parcs": 3,
                "project_installments": True,
                "matched_transaction_id": forecast_id,
                "duplicate_resolution": "confirm_forecast",
            }
        ],
    }
    res_nov = await client.post("/api/v1/invoices/confirm", json=nov_confirm_payload)
    assert res_nov.status_code == 201
    assert "efetivada" in res_nov.json()["message"]

    # Garantir que NÃO houve duplicidade em novembro nem em dezembro!
    db_session.expire_all()
    nov_after = (
        await db_session.execute(
            select(Transaction).where(
                Transaction.invoice_month == "2026-11",
                Transaction.cur_parcs == 2,
                Transaction.total_parcs == 3,
            )
        )
    ).scalars().all()
    assert len(nov_after) == 1
    assert nov_after[0].id == forecast_id
    assert nov_after[0].is_forecast is False  # Efetivada!
    assert nov_after[0].value == 99.98
    assert nov_after[0].owner_id == mae_id

    dec_after = (
        await db_session.execute(
            select(Transaction).where(
                Transaction.invoice_month == "2026-12",
                Transaction.cur_parcs == 3,
                Transaction.total_parcs == 3,
            )
        )
    ).scalars().all()
    assert len(dec_after) == 1  # Zero duplicidade em dezembro!

    # Passo 4: Se re-extrair a mesma fatura de novembro, agora detecta como 'exact' (já efetivada)
    with patch(
        "app.services.gemini_service.call_gemini_structured_extraction",
        new_callable=AsyncMock,
        return_value=mock_nov_response,
    ):
        ext_res2 = await client.post(
            f"/api/v1/invoices/extract?card_id={card_id}",
            files={"file": ("fatura_nov_2.pdf", b"%PDF-1.4 fake pdf content 2", "application/pdf")},
        )
        assert ext_res2.status_code == 200
        item2 = ext_res2.json()["items"][0]
        assert item2["is_duplicate"] is True
        assert item2["duplicate_match_type"] == "exact"
        assert item2["matched_transaction_id"] == forecast_id


@pytest.mark.asyncio
async def test_bank_account_audit_logs_recorded(client: AsyncClient):
    """Verifica que criar, atualizar, alterar saldos e excluir conta bancária gera logs em audit_logs."""
    owners_res = await client.get("/api/v1/owners")
    rafael_id = owners_res.json()[0]["id"]

    create_res = await client.post(
        "/api/v1/bank-accounts",
        json={
            "name": "Banco Auditoria Teste",
            "account_type": "Conta Pagamento / CDI",
            "cdi_rate": 100.0,
            "cdi_monthly_rate": 0.85,
            "initial_balances": [{"owner_id": rafael_id, "balance": 1000.0}],
        },
    )
    assert create_res.status_code == 201
    acc_id = create_res.json()["id"]

    upd_res = await client.put(f"/api/v1/bank-accounts/{acc_id}", json={"cdi_rate": 105.0})
    assert upd_res.status_code == 200

    bal_res = await client.put(
        f"/api/v1/bank-accounts/{acc_id}/balances",
        json={"balances": [{"owner_id": rafael_id, "balance": 2500.0}]},
    )
    assert bal_res.status_code == 200

    del_res = await client.delete(f"/api/v1/bank-accounts/{acc_id}")
    assert del_res.status_code == 200

    logs_res = await client.get(f"/api/v1/audit-logs?entity_type=BANK_ACCOUNT&entity_id={acc_id}")
    assert logs_res.status_code == 200
    actions = [item["action"] for item in logs_res.json()["items"]]
    assert "CREATE" in actions
    assert actions.count("UPDATE") >= 2
    assert "DELETE" in actions
