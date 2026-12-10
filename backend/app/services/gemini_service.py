import calendar
import logging
import re
import unicodedata
from datetime import datetime, timezone
from typing import Dict, List, Optional, Tuple

from fastapi import HTTPException, status
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.gemini import call_gemini_structured_extraction
from app.models.card import Card
from app.models.category import Category
from app.models.owner import Owner
from app.models.transaction import Transaction
from app.schemas.invoice import (
    ExtractedInvoiceItem,
    ExtractedInvoiceResponse,
    InvoiceConfirmRequest,
    InvoiceConfirmResponse,
)
from app.schemas.transaction import TransactionResponse
from app.services.audit_service import record_audit_log, serialize_data

logger = logging.getLogger(__name__)


def normalize_text(text: str) -> str:
    """Removes accents, strips, and converts text to uppercase for normalized matching."""
    if not text:
        return ""
    nfkd = unicodedata.normalize("NFKD", text)
    ascii_bytes = nfkd.encode("ascii", "ignore")
    return ascii_bytes.decode("utf-8").strip().upper()


def strip_installment_tags(text: str) -> str:
    """
    Removes installment markers like 'PARC 02/03', 'PARC02/03', 'Parcela 2/3', '02/03', '2 de 3'
    to extract the core merchant/purchase description for cross-month uniqueness comparison.
    """
    norm = normalize_text(text)
    if not norm:
        return ""
    norm = re.sub(
        r"[\-\(\[]?\s*(?:PARCELA|PARC\.?)\s*0?\d{1,2}\s*(?:DE|/)\s*0?\d{1,2}\s*[\)\]]?",
        " ",
        norm,
    )
    norm = re.sub(r"[\-\(\[]?\s*\b0?\d{1,2}\s*/\s*0?\d{1,2}\b\s*[\)\]]?", " ", norm)
    norm = re.sub(r"[^A-Z0-9\s]", " ", norm)
    norm = re.sub(r"\s+", " ", norm).strip()
    return norm


def descriptions_match(desc_a: str, desc_b: str) -> bool:
    """Compares two purchase descriptions ignoring installment counters and punctuation."""
    norm_a = normalize_text(desc_a)
    norm_b = normalize_text(desc_b)
    if norm_a and norm_a == norm_b:
        return True
    base_a = strip_installment_tags(desc_a)
    base_b = strip_installment_tags(desc_b)
    if not base_a or not base_b:
        return False
    if base_a == base_b:
        return True
    shorter = min(len(base_a), len(base_b))
    if shorter >= 5 and (base_a in base_b or base_b in base_a):
        return True
    return False


def decompose_installments(description: str, cur_parcs: int = 1, total_parcs: int = 1) -> Tuple[int, int]:
    """
    Decomposes installment patterns from the purchase description.
    Handles '01/03', '2/10', 'Parcela 04 de 06', 'PARC 02/05'.
    Falls back to existing values if no pattern is found.
    """
    if total_parcs > 1 and 1 <= cur_parcs <= total_parcs:
        return cur_parcs, total_parcs

    desc = description.strip()

    # Pattern: Parcela 04 de 06 / PARC. 02/10
    match_named = re.search(
        r"(?:parcela|parc\.?)\s*(\d{1,2})\s*(?:de|/)\s*(\d{1,2})",
        desc,
        re.IGNORECASE,
    )
    if match_named:
        c, t = int(match_named.group(1)), int(match_named.group(2))
        if 1 <= c <= t and 1 < t <= 60:
            return c, t

    # Pattern: 01/03 or 2/10 (isolated tokens, not year-month or full date)
    match_tokens = re.finditer(r"\b(\d{1,2})/(\d{1,2})\b", desc)
    for m in match_tokens:
        c, t = int(m.group(1)), int(m.group(2))
        if 1 <= c <= t and 1 < t <= 60:
            return c, t

    # Pattern: 02 de 10
    match_de = re.search(r"\b(\d{1,2})\s+de\s+(\d{1,2})\b", desc, re.IGNORECASE)
    if match_de:
        c, t = int(match_de.group(1)), int(match_de.group(2))
        if 1 <= c <= t and 1 < t <= 60:
            return c, t

    effective_cur = max(1, cur_parcs)
    effective_total = max(effective_cur, total_parcs)
    return effective_cur, effective_total


def assign_heuristic_owner(
    suggested_owner: Optional[str],
    description: str,
    owners_by_norm_name: Dict[str, Owner],
) -> Tuple[str, Optional[int]]:
    """
    Assigns the owner according to priority rules:
    1. Cardholder name printed on additional cards (`suggested_owner`).
    2. Lexical keyword rules on `description`:
       - DROGARIA / FARMACIA -> Mãe
       - ZARA / SHEIN -> Irmã
       - STEAM / IFOOD -> Rafael
    3. Fallback: Rafael (primary titular).
    """
    # 1. Suggested owner from additional card
    if suggested_owner:
        norm_sugg = normalize_text(suggested_owner)
        for norm_name, owner_obj in owners_by_norm_name.items():
            if norm_name in norm_sugg or norm_sugg in norm_name:
                return owner_obj.name, owner_obj.id

    # 2. Match owner name token directly inside description (e.g. 'RENATABORGESPEREI' -> 'Tia Renata')
    norm_desc = normalize_text(description)
    for norm_name, owner_obj in owners_by_norm_name.items():
        if norm_name == "RAFAEL":
            continue
        tokens = [t for t in re.split(r"\s+", norm_name) if len(t) >= 4]
        if any(tok in norm_desc for tok in tokens):
            return owner_obj.name, owner_obj.id

    # 3. Lexical keyword rules on description
    target_name = None

    if "DROGARIA" in norm_desc or "FARMACIA" in norm_desc:
        target_name = "Mãe"
    elif "ZARA" in norm_desc or "SHEIN" in norm_desc:
        target_name = "Irmã"
    elif "STEAM" in norm_desc or "IFOOD" in norm_desc:
        target_name = "Rafael"
    else:
        target_name = "Rafael"

    # Match target_name to owner id in database
    norm_target = normalize_text(target_name)
    matched_owner = owners_by_norm_name.get(norm_target)
    if matched_owner:
        return matched_owner.name, matched_owner.id

    # Fallback to first owner found or None
    fallback_owner = next(iter(owners_by_norm_name.values()), None)
    return target_name, (fallback_owner.id if fallback_owner else None)


CATEGORY_SYNONYMS = {
    # Transporte
    "UBER": "Transporte",
    "99": "Transporte",
    "TAXI": "Transporte",
    "TRANSPORTE": "Transporte",
    "COMBUSTIVEL": "Transporte",
    "POSTO": "Transporte",
    "GASOLINA": "Transporte",
    "PEDAGIO": "Transporte",
    "ESTACIONAMENTO": "Transporte",
    # Farmácia / Saúde
    "FARMACIA": "Farmácia",
    "DROGARIA": "Farmácia",
    "MEDICAMENTO": "Farmácia",
    "REMEDIO": "Farmácia",
    "SAUDE": "Farmácia",
    # Alimentação / Restaurante
    "RESTAURANTE": "Restaurante",
    "ALIMENTACAO": "Restaurante",
    "COMIDA": "Restaurante",
    "IFOOD": "Restaurante",
    "LANCHE": "Restaurante",
    "PADARIA": "Restaurante",
    "PIZZA": "Restaurante",
    "BURGER": "Restaurante",
    # Mercado
    "MERCADO": "Mercado",
    "SUPERMERCADO": "Mercado",
    "ATACADAO": "Mercado",
    "CARREFOUR": "Mercado",
    "PAO DE ACUCAR": "Mercado",
    "COMPRAS": "Mercado",
    # Roupas / Vestuário
    "ROUPAS": "Roupas",
    "MODA": "Roupas",
    "VESTUARIO": "Roupas",
    "ZARA": "Roupas",
    "SHEIN": "Roupas",
    "RENNER": "Roupas",
    "RIACHUELO": "Roupas",
    # Assinaturas / Streaming
    "ASSINATURAS": "Assinaturas",
    "STREAMING": "Assinaturas",
    "NETFLIX": "Assinaturas",
    "SPOTIFY": "Assinaturas",
    "PRIME": "Assinaturas",
    "CLOUD": "Assinaturas",
    "ANUIDADE": "Assinaturas",
    # Lazer
    "LAZER": "Lazer",
    "CINEMA": "Lazer",
    "JOGOS": "Lazer",
    "STEAM": "Lazer",
    "PLAYSTATION": "Lazer",
    "ENTRETENIMENTO": "Lazer",
    # Outros
    "OUTROS": "Outros",
}


def match_category(
    suggested_category: str,
    description: str,
    categories_by_norm_name: Dict[str, Category],
) -> Tuple[str, Optional[int]]:
    """
    Matches the category suggested by Gemini or lexical keywords to database Category entities.
    Falls back to 'Outros'.
    """
    norm_sugg = normalize_text(suggested_category)
    norm_desc = normalize_text(description)

    # 1. Direct match on suggested category
    if norm_sugg in categories_by_norm_name:
        cat = categories_by_norm_name[norm_sugg]
        return cat.description, cat.id

    # 2. Synonym match on suggested category
    if norm_sugg in CATEGORY_SYNONYMS:
        target_name = CATEGORY_SYNONYMS[norm_sugg]
        norm_target = normalize_text(target_name)
        if norm_target in categories_by_norm_name:
            cat = categories_by_norm_name[norm_target]
            return cat.description, cat.id

    # 3. Keyword scan in description
    for keyword, standard_name in CATEGORY_SYNONYMS.items():
        if keyword in norm_desc:
            norm_target = normalize_text(standard_name)
            if norm_target in categories_by_norm_name:
                cat = categories_by_norm_name[norm_target]
                return cat.description, cat.id

    # 4. Fallback to 'Outros'
    norm_outros = normalize_text("Outros")
    if norm_outros in categories_by_norm_name:
        cat = categories_by_norm_name[norm_outros]
        return cat.description, cat.id

    fallback_cat = next(iter(categories_by_norm_name.values()), None)
    return "Outros", (fallback_cat.id if fallback_cat else None)


def _match_split_group(
    candidates: List[Transaction],
    target_value: float,
    description: str,
) -> List[Transaction]:
    """
    Detects when an invoice line (e.g., R$ 140,00) is already represented in the DB
    as a split/rateio across 2+ transactions (e.g., Irmã R$ 70,00 + Rafael R$ 70,00).
    Returns the matching slice list if their sum equals `target_value` within R$ 0.05.
    """
    desc_matches = [t for t in candidates if descriptions_match(t.description, description)]
    if len(desc_matches) < 2:
        return []

    # First check forecast-only group (preferred for promoting projected splits)
    forecast_matches = [t for t in desc_matches if t.is_forecast]
    if len(forecast_matches) >= 2:
        fc_sum = round(sum(float(t.value) for t in forecast_matches), 2)
        if abs(fc_sum - target_value) <= 0.05:
            return forecast_matches

    # Then check effective-only group (already split and effective)
    eff_matches = [t for t in desc_matches if not t.is_forecast]
    if len(eff_matches) >= 2:
        eff_sum = round(sum(float(t.value) for t in eff_matches), 2)
        if abs(eff_sum - target_value) <= 0.05:
            return eff_matches

    # Finally check combined group (e.g., partially promoted split)
    all_sum = round(sum(float(t.value) for t in desc_matches), 2)
    if abs(all_sum - target_value) <= 0.05:
        return desc_matches

    return []


async def find_matching_existing_transactions(
    db: AsyncSession,
    purchase_date: str,
    amount: float,
    description: str,
    card_id: Optional[int] = None,
    target_month: Optional[str] = None,
    cur_parcs: int = 1,
    total_parcs: int = 1,
) -> Tuple[List[Transaction], Optional[str], Optional[str]]:
    """
    Smart Uniqueness & Duplicate Check (RN02 Enhanced + Split/Rateio Aware):
    Detects:
      1. Single projected/forecast installments already created for `target_month` (even if the PDF
         prints the original purchase date or has R$ 0.01-0.05 rounding differences, or 'PARC02/03').
      2. Split/rateado groups in `target_month` (e.g., Irmã R$ 70 + Rafael R$ 70 == Fatura R$ 140).
      3. Already-effective transactions in the same billing month or exact purchase date.

    Returns (matched_txs, match_type, reason_message) where match_type is 'forecast', 'exact', or None.
    """
    target_value = round(abs(float(amount)), 2)

    parsed_date: Optional[Tuple[int, int, int]] = None
    try:
        clean_date = (purchase_date or "").strip()
        if len(clean_date) >= 10:
            parsed_date = (int(clean_date[:4]), int(clean_date[5:7]), int(clean_date[8:10]))
    except Exception:
        parsed_date = None

    eff_target_month = None
    if target_month and re.match(r"^\d{4}-(0[1-9]|1[0-2])$", target_month.strip()):
        eff_target_month = target_month.strip()

    # Strategy A: Match inside the target billing cycle (`invoice_month`), essential for projected & split installments!
    if eff_target_month:
        month_query = select(Transaction).where(Transaction.invoice_month == eff_target_month)
        if card_id is not None:
            month_query = month_query.where(Transaction.card_id == card_id)
        month_res = await db.execute(month_query)
        month_txs = month_res.scalars().all()

        # Pass A1: Installment match (single row first, then split/rateio group!)
        if total_parcs > 1:
            same_parc_txs = [
                tx for tx in month_txs
                if tx.total_parcs == total_parcs and tx.cur_parcs == cur_parcs
            ]
            # Prefer forecast match first if both exist, else exact
            for tx in sorted(same_parc_txs, key=lambda t: (not t.is_forecast, t.id)):
                if abs(round(tx.value, 2) - target_value) <= 0.05 and descriptions_match(tx.description, description):
                    owner_label = tx.owner.name if tx.owner else "Sem responsável"
                    if tx.is_forecast:
                        return (
                            [tx],
                            "forecast",
                            f"Parcela {cur_parcs}/{total_parcs} já prevista neste mês (ID #{tx.id} • {owner_label} • R$ {tx.value:.2f}). É o mesmo lançamento?",
                        )
                    return (
                        [tx],
                        "exact",
                        f"Parcela {cur_parcs}/{total_parcs} já lançada neste mês (ID #{tx.id} • {owner_label} • R$ {tx.value:.2f}).",
                    )

            # Check Split/Rateio Group (e.g. Irmã R$ 70 + Rafael R$ 70 = R$ 140)
            split_group = _match_split_group(same_parc_txs, target_value, description)
            if split_group:
                breakdown = " + ".join(
                    f"{t.owner.name if t.owner else 'Sem dono'} R$ {t.value:.2f}"
                    for t in split_group
                )
                group_sum = round(sum(float(t.value) for t in split_group), 2)
                if any(t.is_forecast for t in split_group):
                    return (
                        split_group,
                        "forecast",
                        f"Rateio da parcela {cur_parcs}/{total_parcs} já previsto ({breakdown} = R$ {group_sum:.2f}). Confirme para efetivar todas as fatias sem duplicar!",
                    )
                return (
                    split_group,
                    "exact",
                    f"Rateio da parcela {cur_parcs}/{total_parcs} já lançado neste mês ({breakdown} = R$ {group_sum:.2f}).",
                )

        # Pass A2: Single-payment match in same month + same purchase day (single row or split group)
        if parsed_date and total_parcs == 1:
            y, m, d = parsed_date
            same_day_single = [
                tx for tx in month_txs
                if tx.total_parcs == 1
                and tx.dt_lcto
                and (tx.dt_lcto.year, tx.dt_lcto.month, tx.dt_lcto.day) == (y, m, d)
            ]
            for tx in same_day_single:
                if abs(round(tx.value, 2) - target_value) < 0.01 and descriptions_match(tx.description, description):
                    owner_label = tx.owner.name if tx.owner else "Sem responsável"
                    dt_str = tx.dt_lcto.strftime("%d/%m/%Y")
                    mtype = "forecast" if tx.is_forecast else "exact"
                    return (
                        [tx],
                        mtype,
                        f"Já cadastrado no sistema (ID #{tx.id} em {dt_str} • {owner_label} • R$ {tx.value:.2f})",
                    )

            split_group = _match_split_group(same_day_single, target_value, description)
            if split_group:
                breakdown = " + ".join(
                    f"{t.owner.name if t.owner else 'Sem dono'} R$ {t.value:.2f}"
                    for t in split_group
                )
                group_sum = round(sum(float(t.value) for t in split_group), 2)
                mtype = "forecast" if any(t.is_forecast for t in split_group) else "exact"
                return (
                    split_group,
                    mtype,
                    f"Lançamento rateado já cadastrado ({breakdown} = R$ {group_sum:.2f}).",
                )

    # Strategy B: Exact purchase date match (RN02 baseline fallback)
    if parsed_date:
        year, month, day = parsed_date
        start_dt = datetime(year, month, day, 0, 0, 0, tzinfo=timezone.utc)
        end_dt = datetime(year, month, day, 23, 59, 59, 999999, tzinfo=timezone.utc)

        query = select(Transaction).where(
            Transaction.dt_lcto >= start_dt,
            Transaction.dt_lcto <= end_dt,
        )
        if card_id is not None:
            query = query.where(Transaction.card_id == card_id)

        result = await db.execute(query)
        existing_transactions = result.scalars().all()

        filtered_txs = [
            tx for tx in existing_transactions
            if not (total_parcs > 1 and tx.total_parcs == total_parcs and tx.cur_parcs != cur_parcs)
        ]

        for tx in filtered_txs:
            if abs(round(tx.value, 2) - target_value) < 0.01 and descriptions_match(tx.description, description):
                dt_str = tx.dt_lcto.strftime("%d/%m/%Y") if tx.dt_lcto else (tx.invoice_month or "")
                mtype = "forecast" if tx.is_forecast else "exact"
                return (
                    [tx],
                    mtype,
                    f"Já cadastrado no sistema (ID #{tx.id} em {dt_str} - R$ {tx.value:.2f})",
                )

        split_group = _match_split_group(filtered_txs, target_value, description)
        if split_group:
            breakdown = " + ".join(
                f"{t.owner.name if t.owner else 'Sem dono'} R$ {t.value:.2f}"
                for t in split_group
            )
            group_sum = round(sum(float(t.value) for t in split_group), 2)
            mtype = "forecast" if any(t.is_forecast for t in split_group) else "exact"
            return (
                split_group,
                mtype,
                f"Lançamento rateado já cadastrado ({breakdown} = R$ {group_sum:.2f}).",
            )

    return [], None, None


async def find_matching_existing_transaction(
    db: AsyncSession,
    purchase_date: str,
    amount: float,
    description: str,
    card_id: Optional[int] = None,
    target_month: Optional[str] = None,
    cur_parcs: int = 1,
    total_parcs: int = 1,
) -> Tuple[Optional[Transaction], Optional[str], Optional[str]]:
    """Backwards-compatible single-transaction wrapper over `find_matching_existing_transactions`."""
    matched_txs, mtype, reason = await find_matching_existing_transactions(
        db=db,
        purchase_date=purchase_date,
        amount=amount,
        description=description,
        card_id=card_id,
        target_month=target_month,
        cur_parcs=cur_parcs,
        total_parcs=total_parcs,
    )
    return (matched_txs[0] if matched_txs else None), mtype, reason


async def check_duplicate_transaction(
    db: AsyncSession,
    purchase_date: str,
    amount: float,
    description: str,
    card_id: Optional[int] = None,
    target_month: Optional[str] = None,
    cur_parcs: int = 1,
    total_parcs: int = 1,
) -> tuple[bool, Optional[str]]:
    """
    Implements Business Rule RN02 (Invoice Duplicate Prevention).
    Backwards-compatible wrapper over `find_matching_existing_transaction`.
    """
    matched_tx, _, reason = await find_matching_existing_transaction(
        db=db,
        purchase_date=purchase_date,
        amount=amount,
        description=description,
        card_id=card_id,
        target_month=target_month,
        cur_parcs=cur_parcs,
        total_parcs=total_parcs,
    )
    return (matched_tx is not None), reason


def add_months(dt: datetime, n: int) -> datetime:
    """Safely adds n months to a datetime, respecting month boundaries."""
    new_month = dt.month - 1 + n
    year = dt.year + new_month // 12
    month = new_month % 12 + 1
    max_days = calendar.monthrange(year, month)[1]
    day = min(dt.day, max_days)
    return dt.replace(year=year, month=month, day=day)


def add_months_to_str(month_str: str, n: int) -> str:
    """Safely adds n months to a YYYY-MM string."""
    try:
        y, m = int(month_str[:4]), int(month_str[5:7])
        total_m = m - 1 + n
        new_y = y + total_m // 12
        new_m = total_m % 12 + 1
        return f"{new_y:04d}-{new_m:02d}"
    except Exception:
        return month_str


def update_installment_description(desc: str, cur_p: int, total_p: int, new_p: int) -> str:
    """
    Updates the installment tag in description if present.
    Examples:
    - PARC01/04 -> PARC02/04
    - Parcela 1/10 -> Parcela 2/10
    - Parc. 01/03 -> Parc. 02/03
    """
    m = re.search(r"PARC\s*0?(\d+)\s*/\s*0?(\d+)", desc, re.IGNORECASE)
    if m:
        digits_p = len(m.group(1))
        digits_tot = len(m.group(2))
        pad = max(digits_p, digits_tot, 2)
        new_tag = f"PARC{new_p:0{pad}d}/{total_p:0{pad}d}"
        return desc[: m.start()] + new_tag + desc[m.end() :]
    m2 = re.search(r"Parcela\s*(\d+)\s*/\s*(\d+)", desc, re.IGNORECASE)
    if m2:
        new_tag = f"Parcela {new_p}/{total_p}"
        return desc[: m2.start()] + new_tag + desc[m2.end() :]
    m3 = re.search(r"Parc\.?\s*(\d+)\s*/\s*(\d+)", desc, re.IGNORECASE)
    if m3:
        new_tag = f"Parc. {new_p}/{total_p}"
        return desc[: m3.start()] + new_tag + desc[m3.end() :]
    return desc


async def extract_invoice_from_pdf(
    db: AsyncSession,
    pdf_bytes: bytes,
    card_id: Optional[int] = None,
    mime_type: str = "application/pdf",
    filename: str = "",
    all_records: Optional[List[Tuple[str, bytes, str]]] = None,
) -> ExtractedInvoiceResponse:
    """
    Core AI ingestion pipeline:
    1. Detects file format(s) (PDF, Images pasted via Ctrl+V, Excel .xlsx, CSV).
    2. Sends data to Gemini API for structured multimodal extraction (supports multiple images/prints).
    3. Validates and resolves card ID (from parameter or bank/issuer matching).
    4. Loads active owners and categories from SQLite.
    5. Enriches items with installment parsing, heuristic owner assignment, category normalization,
       duplicate detection (RN02), and entry_type (expense vs income).
    6. Calculates invoice consolidated total if missing.
    """
    records_to_process = all_records if all_records else [(filename or "arquivo", pdf_bytes, mime_type)]

    text_parts: List[str] = []
    visual_files: List[Tuple[str, bytes, str]] = []

    for fn, b_data, m_type in records_to_process:
        lower_fn = fn.lower()
        if lower_fn.endswith(".xlsx") or lower_fn.endswith(".xls") or "spreadsheet" in m_type:
            try:
                import openpyxl
                from io import BytesIO
                wb = openpyxl.load_workbook(BytesIO(b_data), data_only=True)
                for sheet in wb.worksheets:
                    text_parts.append(f"Aba: {sheet.title} (do arquivo {fn})")
                    for row in sheet.iter_rows(values_only=True):
                        if any(cell is not None for cell in row):
                            row_str = " | ".join(str(cell).strip() if cell is not None else "" for cell in row)
                            text_parts.append(row_str)
            except Exception as e:
                logger.warning(f"Falha ao ler Excel com openpyxl ({fn}): {e}. Tentando como texto...")
                text_parts.append(b_data.decode("utf-8", errors="ignore"))
        elif lower_fn.endswith(".csv") or "csv" in m_type:
            try:
                text_parts.append(b_data.decode("utf-8"))
            except UnicodeDecodeError:
                text_parts.append(b_data.decode("latin-1", errors="replace"))
        else:
            visual_files.append((fn, b_data, m_type))

    combined_text = "\n".join(text_parts) if text_parts else None

    # Structured extraction via Gemini
    if visual_files and len(visual_files) > 1:
        extracted = await call_gemini_structured_extraction(
            pdf_bytes=None,
            mime_type="image/png",
            text_content=combined_text,
            all_files=visual_files,
        )
    elif visual_files and len(visual_files) == 1:
        single_fn, single_bytes, single_mime = visual_files[0]
        extracted = await call_gemini_structured_extraction(
            pdf_bytes=single_bytes,
            mime_type=single_mime,
            text_content=combined_text,
        )
    elif combined_text:
        extracted = await call_gemini_structured_extraction(
            pdf_bytes=None,
            mime_type="text/plain",
            text_content=combined_text,
        )
    else:
        extracted = await call_gemini_structured_extraction(
            pdf_bytes=pdf_bytes,
            mime_type=mime_type,
        )

    # 2. Resolve Card ID
    resolved_card_id = card_id
    if resolved_card_id is not None:
        card = await db.get(Card, resolved_card_id)
        if not card:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Cartão com ID {resolved_card_id} não existe no sistema.",
            )
    elif extracted.bank_or_issuer:
        # Try matching bank_or_issuer against cards in database
        cards_res = await db.execute(select(Card))
        cards = cards_res.scalars().all()
        norm_bank = normalize_text(extracted.bank_or_issuer)
        for c in cards:
            if normalize_text(c.card_name) in norm_bank or norm_bank in normalize_text(c.card_name):
                resolved_card_id = c.id
                break

    extracted.card_id = resolved_card_id

    # 3. Load DB entities for enrichment
    owners_res = await db.execute(select(Owner))
    owners = owners_res.scalars().all()
    owners_by_norm = {normalize_text(o.name): o for o in owners}

    categories_res = await db.execute(select(Category))
    categories = categories_res.scalars().all()
    categories_by_norm = {normalize_text(c.description): c for c in categories}

    # 4. Enrich each item
    seen_batch_items: set[str] = set()
    for item in extracted.items:
        # Installment decomposition
        cur, tot = decompose_installments(
            description=item.description,
            cur_parcs=item.current_installment,
            total_parcs=item.total_installments,
        )
        item.current_installment = cur
        item.total_installments = tot

        # Heuristic owner assignment
        owner_name, owner_id = assign_heuristic_owner(
            suggested_owner=item.suggested_owner,
            description=item.description,
            owners_by_norm_name=owners_by_norm,
        )
        item.suggested_owner = owner_name
        item.owner_id = owner_id

        # Category normalization
        cat_name, cat_id = match_category(
            suggested_category=item.suggested_category,
            description=item.description,
            categories_by_norm_name=categories_by_norm,
        )
        item.suggested_category = cat_name
        item.category_id = cat_id

        # Card association
        item.card_id = resolved_card_id

        # Duplicate & projected-installment check (RN02 Enhanced + Split/Rateio Aware)
        matched_txs, match_type, dup_reason = await find_matching_existing_transactions(
            db=db,
            purchase_date=item.purchase_date,
            amount=item.amount,
            description=item.description,
            card_id=resolved_card_id,
            target_month=extracted.invoice_month_year,
            cur_parcs=item.current_installment,
            total_parcs=item.total_installments,
        )
        matched_tx = matched_txs[0] if matched_txs else None
        is_dup = matched_tx is not None

        # Preserve owner & category from an existing projected/matched installment so manual owner assignments are never lost!
        if matched_tx is not None:
            if len(matched_txs) == 1 and matched_tx.owner_id is not None:
                item.owner_id = matched_tx.owner_id
                if matched_tx.owner:
                    item.suggested_owner = matched_tx.owner.name
            if matched_tx.type_id is not None:
                item.category_id = matched_tx.type_id
                if matched_tx.category:
                    item.suggested_category = matched_tx.category.description

        # Checagem de duplicidade intra-lote (se enviou 2 fotos com o mesmo lançamento repetido)
        item_date_str = (item.purchase_date or "").strip()
        item_key = f"{item_date_str}_{normalize_text(item.description)}_{round(abs(float(item.amount)), 2)}"
        if not is_dup and item_key in seen_batch_items:
            is_dup = True
            match_type = "batch"
            dup_reason = "Título duplicado detectado entre as imagens/prints enviados no mesmo lote"
        seen_batch_items.add(item_key)

        item.is_duplicate = is_dup
        item.is_duplicate_suspect = is_dup
        item.duplicate_reason = dup_reason
        item.matched_transaction_id = matched_tx.id if matched_tx else None
        item.matched_transaction_ids = [t.id for t in matched_txs]
        item.duplicate_match_type = match_type

    # 5. Consolidate total invoice amount
    if extracted.total_invoice_amount <= 0.0 and extracted.items:
        extracted.total_invoice_amount = round(sum(i.amount for i in extracted.items), 2)

    return extracted


async def confirm_invoice_transactions(
    db: AsyncSession,
    request: InvoiceConfirmRequest,
) -> InvoiceConfirmResponse:
    """
    Batch confirms extracted invoice transactions and persists them to SQLite (`transactions_fapp`).
    Validates foreign key integrity (Owner, Card, Category).
    Supports optional automatic installment projection (RN01) with `is_forecast=True`.
    """
    if not request.items:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="A lista de transações para confirmação não pode estar vazia.",
        )

    # Validate default card if specified
    if request.card_id is not None:
        card = await db.get(Card, request.card_id)
        if not card:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Cartão padrão com ID {request.card_id} não existe no sistema.",
            )

    # Pre-validate unique foreign keys in the request batch
    checked_owners: Dict[int, bool] = {}
    checked_cards: Dict[int, bool] = {}
    checked_categories: Dict[int, bool] = {}

    transactions_to_create: List[Transaction] = []
    updated_transactions: List[Transaction] = []
    skipped_count = 0

    for idx, item in enumerate(request.items):
        resolution = (getattr(item, "duplicate_resolution", None) or "").strip().lower()
        if resolution == "skip":
            skipped_count += 1
            continue

        eff_card_id = item.card_id if item.card_id is not None else request.card_id

        # Validate owner
        if item.owner_id is not None:
            if item.owner_id not in checked_owners:
                owner = await db.get(Owner, item.owner_id)
                if not owner:
                    raise HTTPException(
                        status_code=status.HTTP_400_BAD_REQUEST,
                        detail=f"Item {idx + 1}: Proprietário com ID {item.owner_id} não existe.",
                    )
                checked_owners[item.owner_id] = True

        # Validate card
        if eff_card_id is not None:
            if eff_card_id not in checked_cards:
                card = await db.get(Card, eff_card_id)
                if not card:
                    raise HTTPException(
                        status_code=status.HTTP_400_BAD_REQUEST,
                        detail=f"Item {idx + 1}: Cartão com ID {eff_card_id} não existe.",
                    )
                checked_cards[eff_card_id] = True

        # Validate category
        eff_type_id = item.type_id
        if eff_type_id is not None:
            if eff_type_id not in checked_categories:
                category = await db.get(Category, eff_type_id)
                if not category:
                    raise HTTPException(
                        status_code=status.HTTP_400_BAD_REQUEST,
                        detail=f"Item {idx + 1}: Categoria com ID {eff_type_id} não existe.",
                    )
                checked_categories[eff_type_id] = True

        # Resolve target invoice month for billing cycle
        eff_invoice_month = None
        if request.target_month and re.match(r"^\d{4}-(0[1-9]|1[0-2])$", request.target_month.strip()):
            eff_invoice_month = request.target_month.strip()
        elif item.invoice_month and re.match(r"^\d{4}-(0[1-9]|1[0-2])$", item.invoice_month.strip()):
            eff_invoice_month = item.invoice_month.strip()
        elif item.dt_lcto:
            eff_invoice_month = item.dt_lcto.strftime("%Y-%m")

        tx_dt = item.dt_lcto
        tx_comment = item.comment

        # Anti-duplication / Forecast Promotion Check (Single OR Split/Rateio Group!):
        # If an existing projected forecast (or split group summing to item.value) matches this installment
        # in the target month (unless user explicitly chose 'create_new'), promote/update the forecast row(s)
        # (`is_forecast = False`) instead of inserting a duplicate!
        promoted_txs: List[Transaction] = []
        if resolution != "create_new":
            matched_ids = list(getattr(item, "matched_transaction_ids", None) or [])
            matched_id = getattr(item, "matched_transaction_id", None)
            if not matched_ids and matched_id:
                matched_ids = [matched_id]

            if resolution == "confirm_forecast" and matched_ids:
                for mid in matched_ids:
                    candidate = await db.get(Transaction, mid)
                    if candidate is not None and candidate not in updated_transactions:
                        promoted_txs.append(candidate)
            elif item.total_parcs > 1 and eff_invoice_month:
                cand_query = select(Transaction).where(
                    Transaction.invoice_month == eff_invoice_month,
                    Transaction.is_forecast == True,
                    Transaction.cur_parcs == item.cur_parcs,
                    Transaction.total_parcs == item.total_parcs,
                )
                if eff_card_id is not None:
                    cand_query = cand_query.where(Transaction.card_id == eff_card_id)
                all_fc_cands = [
                    c for c in (await db.execute(cand_query)).scalars().all()
                    if c not in updated_transactions
                ]
                # 1) Single-row match
                for cand in all_fc_cands:
                    if abs(round(cand.value, 2) - item.value) <= 0.05 and descriptions_match(cand.description, item.description):
                        promoted_txs = [cand]
                        break
                # 2) Split/Rateio group match (e.g. Irmã R$ 70 + Rafael R$ 70 == R$ 140)
                if not promoted_txs:
                    promoted_txs = _match_split_group(all_fc_cands, item.value, item.description)

        if promoted_txs:
            is_split_group = len(promoted_txs) >= 2
            for p_tx in promoted_txs:
                old_snapshot = serialize_data(p_tx)
                p_tx.dt_lcto = tx_dt
                p_tx.description = item.description
                # For a split group, PRESERVE each slice's individual value and owner_id!
                if not is_split_group:
                    p_tx.value = item.value
                    if item.owner_id is not None:
                        p_tx.owner_id = item.owner_id
                if eff_card_id is not None:
                    p_tx.card_id = eff_card_id
                if eff_type_id is not None and not is_split_group:
                    p_tx.type_id = eff_type_id
                p_tx.is_forecast = False
                p_tx.entry_type = getattr(item, "entry_type", "expense") or "expense"
                p_tx.invoice_month = eff_invoice_month or p_tx.invoice_month
                tag = f"Rateio previsto #{p_tx.id} efetivado sem duplicidade" if is_split_group else f"Previsão #{p_tx.id} efetivada sem duplicidade"
                p_tx.comment = (
                    f"{tx_comment} [{tag}]".strip()
                    if tx_comment
                    else tag
                )
                await record_audit_log(
                    db=db,
                    action="UPDATE",
                    entity_type="TRANSACTION",
                    entity_id=p_tx.id,
                    description=f"{'Fatia rateada prevista' if is_split_group else 'Parcela prevista'} #{p_tx.id} ('{p_tx.description}') efetivada via fatura sem duplicidade",
                    old_values=old_snapshot,
                    new_values=p_tx,
                )
                updated_transactions.append(p_tx)
        else:
            # Create primary transaction for this installment
            primary_tx = Transaction(
                dt_lcto=tx_dt,
                description=item.description,
                value=item.value,
                owner_id=item.owner_id,
                card_id=eff_card_id,
                type_id=eff_type_id,
                total_parcs=item.total_parcs,
                cur_parcs=item.cur_parcs,
                is_paid=item.is_paid,
                is_forecast=item.is_forecast,
                entry_type=getattr(item, "entry_type", "expense") or "expense",
                invoice_month=eff_invoice_month,
                comment=tx_comment,
            )
            transactions_to_create.append(primary_tx)

        # Projections for installments (RN01) - Generates previous and/or future missing installments with the SAME owner
        project_all = request.project_all_installments is True and getattr(item, "project_installments", True)
        project_future_only = request.project_future_installments and (request.project_all_installments is not True)

        if (project_all or project_future_only) and item.total_parcs > 1:
            ref_month = eff_invoice_month or request.target_month or datetime.now(timezone.utc).strftime("%Y-%m")
            p_range = range(1, item.total_parcs + 1) if project_all else range(item.cur_parcs + 1, item.total_parcs + 1)
            for p in p_range:
                if p == item.cur_parcs:
                    continue
                diff = p - item.cur_parcs
                target_dt = add_months(tx_dt, diff)
                target_inv_month = (
                    add_months_to_str(eff_invoice_month, diff)
                    if eff_invoice_month
                    else target_dt.strftime("%Y-%m")
                )

                # Check if this installment already exists in DB (single row OR split/rateio group summing to item.value!)
                existing_query = select(Transaction).where(
                    Transaction.cur_parcs == p,
                    Transaction.total_parcs == item.total_parcs,
                    Transaction.invoice_month == target_inv_month,
                )
                if eff_card_id is not None:
                    existing_query = existing_query.where(Transaction.card_id == eff_card_id)
                existing_candidates = (await db.execute(existing_query)).scalars().all()
                has_single_match = any(
                    abs(c.value - item.value) <= 0.05
                    and (descriptions_match(c.description, item.description) or (c.owner_id == item.owner_id and abs(c.value - item.value) < 0.01))
                    for c in existing_candidates
                )
                has_split_match = bool(_match_split_group(existing_candidates, item.value, item.description))
                if has_single_match or has_split_match:
                    continue

                # Check if already generated in current batch
                already_in_batch = any(
                    t.cur_parcs == p
                    and t.total_parcs == item.total_parcs
                    and t.invoice_month == target_inv_month
                    and abs(t.value - item.value) <= 0.05
                    and (descriptions_match(t.description, item.description) or t.owner_id == item.owner_id)
                    for t in transactions_to_create
                )
                if already_in_batch:
                    continue

                proj_desc = update_installment_description(item.description, item.cur_parcs, item.total_parcs, p)
                is_future = target_inv_month > ref_month
                proj_comment = (
                    f"{tx_comment} (Parcela {p}/{item.total_parcs})"
                    if tx_comment
                    else f"Parcela projetada automaticamente ({p}/{item.total_parcs})"
                )
                proj_tx = Transaction(
                    dt_lcto=target_dt,
                    description=proj_desc,
                    value=item.value,
                    owner_id=item.owner_id,
                    card_id=eff_card_id,
                    type_id=eff_type_id,
                    total_parcs=item.total_parcs,
                    cur_parcs=p,
                    is_paid=False if is_future else True,
                    is_forecast=is_future,
                    entry_type=getattr(item, "entry_type", "expense") or "expense",
                    invoice_month=target_inv_month,
                    comment=proj_comment,
                )
                transactions_to_create.append(proj_tx)

    # Persist batch in SQLite
    if transactions_to_create:
        db.add_all(transactions_to_create)
    await db.commit()

    all_persisted = updated_transactions + transactions_to_create
    for tx in all_persisted:
        await db.refresh(tx)

    total_confirmed_amount = round(sum(tx.value for tx in all_persisted), 2)
    pydantic_responses = [TransactionResponse.model_validate(tx) for tx in all_persisted]

    if updated_transactions:
        msg = (
            f"{len(transactions_to_create)} transação(ões) criada(s) e "
            f"{len(updated_transactions)} parcela(s) prevista(s) efetivada(s) sem duplicidade."
        )
    else:
        msg = f"{len(all_persisted)} transações confirmadas e salvas com sucesso."

    return InvoiceConfirmResponse(
        confirmed_count=len(all_persisted),
        total_amount=total_confirmed_amount,
        created_transactions=pydantic_responses,
        message=msg,
    )


async def project_missing_installments_service(db: AsyncSession) -> dict:
    """
    Scans all existing transactions with total_parcs > 1,
    identifies missing installments (both past and future),
    and creates them in the database without duplicates.
    """
    res = await db.execute(
        select(Transaction).where(Transaction.total_parcs > 1).order_by(Transaction.id.asc())
    )
    all_parcs = res.scalars().all()

    existing_rows = await db.execute(
        select(
            Transaction.owner_id,
            Transaction.cur_parcs,
            Transaction.total_parcs,
            Transaction.invoice_month,
            Transaction.value,
        )
    )
    existing_keys = {
        (r[0], r[1], r[2], r[3], round(float(r[4]), 2))
        for r in existing_rows.all()
    }

    created: List[Transaction] = []
    current_ref_month = datetime.now().strftime("%Y-%m")

    for tx in all_parcs:
        if not tx.invoice_month or tx.total_parcs <= 1:
            continue

        base_dt = tx.dt_lcto or datetime.now()

        for p in range(1, tx.total_parcs + 1):
            if p == tx.cur_parcs:
                continue
            diff = p - tx.cur_parcs
            target_inv_month = add_months_to_str(tx.invoice_month, diff)
            target_dt = add_months(base_dt, diff)

            check_key = (tx.owner_id, p, tx.total_parcs, target_inv_month, round(float(tx.value), 2))
            if check_key in existing_keys:
                continue

            existing_keys.add(check_key)
            new_desc = update_installment_description(tx.description, tx.cur_parcs, tx.total_parcs, p)
            is_future = target_inv_month >= current_ref_month

            new_tx = Transaction(
                dt_lcto=target_dt,
                description=new_desc,
                value=tx.value,
                owner_id=tx.owner_id,
                card_id=tx.card_id,
                type_id=tx.type_id,
                total_parcs=tx.total_parcs,
                cur_parcs=p,
                is_paid=False if is_future else True,
                is_forecast=is_future,
                entry_type=tx.entry_type or "expense",
                invoice_month=target_inv_month,
                comment=f"Parcela gerada automaticamente ({p}/{tx.total_parcs})",
            )
            created.append(new_tx)

    if created:
        db.add_all(created)
        await db.commit()
        for t in created:
            await db.refresh(t)

    return {
        "status": "success",
        "created_count": len(created),
        "message": f"{len(created)} parcelas anteriores e futuras geradas com sucesso.",
    }
