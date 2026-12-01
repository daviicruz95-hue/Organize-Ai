from __future__ import annotations

import base64
import html
import json
import os
import re
import threading
import time
import uuid
from datetime import datetime, timedelta

import requests

from whatsapp_bot import WhatsAppFinancialBot

# Storage callbacks injected by server.py at startup
_storage = {
    "get_users": None,
    "save_users": None,
    "load_data": None,
    "save_data": None,
    "ensure_month_exists": None,
    "ensure_cadernos": None,
    "master_user_id": "user-davi",
}

_bot_info_cache = {
    "token": None,
    "username": os.environ.get("TELEGRAM_BOT_USERNAME", "").strip().lstrip("@"),
    "checked_at": 0.0,
}

_polling_started = False
_polling_lock = threading.Lock()


def configure_storage(
    get_users,
    save_users,
    load_data,
    save_data,
    ensure_month_exists,
    ensure_cadernos,
    master_user_id="user-davi",
):
    """Vincula funções de persistência e criptografia do servidor principal."""
    _storage["get_users"] = get_users
    _storage["save_users"] = save_users
    _storage["load_data"] = load_data
    _storage["save_data"] = save_data
    _storage["ensure_month_exists"] = ensure_month_exists
    _storage["ensure_cadernos"] = ensure_cadernos
    _storage["master_user_id"] = master_user_id


def fmt_brl(val) -> str:
    try:
        return f"{float(val or 0.0):,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")
    except Exception:
        return "0,00"


def normalize_phone(phone: str) -> str:
    digits = re.sub(r"\D", "", str(phone or ""))
    if digits.startswith("55") and len(digits) >= 12:
        digits = digits[2:]
    return digits


def resolve_user_by_telegram(chat_id, from_user_id=None) -> dict | None:
    get_users = _storage.get("get_users")
    if not get_users:
        return None
    users = get_users()

    candidates = []
    if from_user_id:
        candidates.append(str(from_user_id).strip())
    if chat_id:
        candidates.append(str(chat_id).strip())

    for cid in candidates:
        if not cid:
            continue
        # Check direct telegramChatId or telegramGroupIds
        matched = next(
            (
                u
                for u in users
                if str(u.get("telegramChatId", "")).strip() == cid
                or cid in [str(g).strip() for g in (u.get("telegramGroupIds") or [])]
            ),
            None,
        )
        if matched:
            return matched
    return None


def resolve_user_by_phone(phone: str) -> dict | None:
    get_users = _storage.get("get_users")
    if not get_users or not phone:
        return None
    target = normalize_phone(phone)
    if len(target) < 8:
        return None
    users = get_users()
    for u in users:
        u_phone = normalize_phone(u.get("phone", ""))
        if not u_phone or len(u_phone) < 8:
            continue
        if u_phone == target or u_phone[-8:] == target[-8:]:
            return u
    return None


def get_or_create_telegram_link_code(user_id: str) -> str:
    get_users = _storage.get("get_users")
    save_users = _storage.get("save_users")
    if not get_users or not save_users:
        return ""
    users = get_users()
    target = next((u for u in users if u.get("id") == user_id), None)
    if not target:
        return ""
    code = target.get("telegramLinkCode")
    if not code:
        code = f"ZEC{uuid.uuid4().hex[:6].upper()}"
        target["telegramLinkCode"] = code
        save_users(users)
    return code


def link_telegram_account(
    chat_id, username: str, first_name: str, link_code: str, is_group: bool = False, from_user_id=None
) -> tuple[bool, dict | str]:
    get_users = _storage.get("get_users")
    save_users = _storage.get("save_users")
    if not get_users or not save_users:
        return False, "Armazenamento indisponível."

    clean_code = (link_code or "").strip().upper()
    if not clean_code:
        return False, "Código de vínculo não informado."

    users = get_users()
    user = next((u for u in users if str(u.get("telegramLinkCode", "")).upper() == clean_code), None)
    if not user:
        return False, "Código de vínculo inválido ou expirado. Gere um novo código no painel do Organize Aí."

    chat_str = str(chat_id).strip()
    if is_group:
        groups = [str(g).strip() for g in (user.get("telegramGroupIds") or [])]
        if chat_str not in groups:
            groups.append(chat_str)
        user["telegramGroupIds"] = groups
    else:
        for u in users:
            if str(u.get("telegramChatId", "")).strip() == chat_str and u.get("id") != user.get("id"):
                u.pop("telegramChatId", None)
                u.pop("telegramUsername", None)
        user["telegramChatId"] = chat_str

    if username and not is_group:
        user["telegramUsername"] = username.lstrip("@")
    if not is_group:
        user["telegramFirstName"] = first_name or user.get("name", "")
    user["telegramConnectedAt"] = datetime.now().isoformat()
    user["telegramLinkCode"] = f"ZEC{uuid.uuid4().hex[:6].upper()}"
    save_users(users)
    return True, user


def unlink_telegram_account(user_id: str) -> bool:
    get_users = _storage.get("get_users")
    save_users = _storage.get("save_users")
    if not get_users or not save_users:
        return False
    users = get_users()
    user = next((u for u in users if u.get("id") == user_id), None)
    if not user:
        return False
    user.pop("telegramChatId", None)
    user.pop("telegramUsername", None)
    user.pop("telegramConnectedAt", None)
    user.pop("telegramGroupIds", None)
    save_users(users)
    return True


def get_telegram_bot_username(force_refresh: bool = False) -> str:
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    if not token:
        return _bot_info_cache["username"] or ""
    now = time.time()
    if (
        not force_refresh
        and _bot_info_cache["token"] == token
        and _bot_info_cache["username"]
        and (now - _bot_info_cache["checked_at"] < 3600)
    ):
        return _bot_info_cache["username"]
    try:
        res = requests.get(f"https://api.telegram.org/bot{token}/getMe", timeout=6)
        if res.ok:
            data = res.json()
            uname = data.get("result", {}).get("username", "")
            if uname:
                _bot_info_cache["token"] = token
                _bot_info_cache["username"] = uname
                _bot_info_cache["checked_at"] = now
                return uname
    except Exception:
        pass
    return _bot_info_cache["username"] or ""


def extract_boleto_amount_from_text(text: str) -> float:
    """Extrai valor de linha digitável de boleto bancário brasileiro se presente no texto."""
    digits = re.sub(r"\D", "", text or "")
    if len(digits) in (47, 48):
        try:
            cents = int(digits[-10:])
            if 0 < cents < 100000000:
                return round(cents / 100.0, 2)
        except Exception:
            pass
    return 0.0


def resolve_sender_caderno(cadernos: list, sender_name: str, explicit_caderno: bool = False, requested_person: str = "", requested_cad_id: str = "") -> tuple[str, str]:
    """
    Garante que, em contas vinculadas de casal com 2+ cadernos separados, o lançamento
    seja direcionado automaticamente para o caderno de quem enviou a mensagem,
    a menos que outro caderno tenha sido citado explicitamente.
    """
    if not cadernos:
        return "", (requested_person or sender_name or "Casa")

    if len(cadernos) == 1:
        c = cadernos[0]
        return c.get("id", ""), c.get("name", requested_person or "Casa")

    # 1. Se usuário pediu explicitamente outro caderno no texto ou na edição manual
    if explicit_caderno:
        if requested_cad_id:
            found = next((c for c in cadernos if c.get("id") == requested_cad_id), None)
            if found:
                return found.get("id", ""), found.get("name", "")
        req_low = (requested_person or "").strip().lower()
        if req_low:
            for c in cadernos:
                c_name = (c.get("name") or "").strip().lower()
                c_short = re.sub(r"\b(caderno|de|do|da)\b", "", c_name, flags=re.IGNORECASE).strip()
                if req_low in c_name or c_name in req_low or (c_short and (req_low in c_short or c_short in req_low)):
                    return c.get("id", ""), c.get("name", "")
                if req_low.startswith("nat") and "nat" in c_name:
                    return c.get("id", ""), c.get("name", "")

    # 2. Caso contrário, roteia automaticamente pelo nome de quem enviou a mensagem
    s_low = (sender_name or "").strip().lower()
    s_first = s_low.split()[0] if s_low else ""
    if s_first:
        for c in cadernos:
            c_name = (c.get("name") or "").strip().lower()
            c_short = re.sub(r"\b(caderno|de|do|da)\b", "", c_name, flags=re.IGNORECASE).strip()
            if s_first in c_name or (c_short and s_first in c_short):
                return c.get("id", ""), c.get("name", "")
            if s_first.startswith("nat") and "nat" in c_name:
                return c.get("id", ""), c.get("name", "")

    # 3. Fallback: primeiro caderno
    return cadernos[0].get("id", ""), cadernos[0].get("name", requested_person or "Casa")


def analyze_financial_image(
    image_bytes: bytes,
    mime_type: str = "image/jpeg",
    caption: str = "",
    default_person: str = "Casa",
    available_cadernos: list | None = None,
) -> dict:
    """Analisa imagem de boleto, comprovante Pix ou cupom fiscal usando Gemini Vision ou fallback."""
    gemini_key = os.environ.get("GEMINI_API_KEY", "").strip()
    today_br = datetime.now().strftime("%d/%m")
    caderno_names = [c.get("name", "") for c in (available_cadernos or []) if c.get("name")]

    if gemini_key and image_bytes:
        try:
            b64_img = base64.b64encode(image_bytes).decode("ascii")
            prompt = (
                "Você é o Zeca, assistente financeiro do app Organize Aí. "
                "Analise esta imagem (cupom fiscal, nota fiscal, comprovante de Pix, "
                "comprovante de cartão de débito/crédito ou boleto bancário). "
                "Responda APENAS em JSON válido com os campos:\n"
                "{\n"
                '  "isFinancial": true/false,\n'
                '  "description": "Nome curto e claro do estabelecimento/conta/beneficiário",\n'
                '  "amount": 0.00,\n'
                '  "type": "pix" | "debit" | "card" | "fixed",\n'
                '  "category": "Alimentação" | "Transporte" | "Saúde & Bem-Estar" | "Habitação" | "Lazer" | "Dízimo / Doações" | "Educação" | "Variável",\n'
                f'  "dueDate": "DD/MM (use {today_br} se não houver vencimento futuro)",\n'
                '  "isBoleto": true/false,\n'
                '  "notes": "Resumo curto"\n'
                "}\n"
                "Regras:\n"
                "- Boleto ou conta de água, luz, internet, condomínio: type='fixed' e isBoleto=true.\n"
                "- Comprovante de Pix: type='pix'.\n"
                "- Compra no crédito/parcelada: type='card'.\n"
                "- Débito ou cupom sem crédito/Pix: type='debit'.\n"
                f"- Legenda adicional: '{caption or ''}'."
            )

            url = f"https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash:generateContent?key={gemini_key}"
            payload = {
                "contents": [
                    {
                        "parts": [
                            {"text": prompt},
                            {"inlineData": {"mimeType": mime_type or "image/jpeg", "data": b64_img}},
                        ]
                    }
                ],
                "generationConfig": {"temperature": 0.1, "responseMimeType": "application/json"},
            }
            resp = requests.post(url, json=payload, timeout=25)
            if resp.ok:
                resp_json = resp.json()
                raw_text = (
                    resp_json.get("candidates", [{}])[0]
                    .get("content", {})
                    .get("parts", [{}])[0]
                    .get("text", "")
                    .strip()
                )
                if raw_text:
                    raw_text = re.sub(r"^```json\s*|\s*```$", "", raw_text).strip()
                    extracted = json.loads(raw_text)
                    amt = float(extracted.get("amount") or 0.0)
                    pay_type = str(extracted.get("type") or "debit").lower()
                    if pay_type not in ("pix", "debit", "card", "fixed"):
                        pay_type = "debit"
                    desc = str(extracted.get("description") or "Comprovante Anexado").strip()[:80]
                    cat = str(extracted.get("category") or "Variável").strip()
                    due = str(extracted.get("dueDate") or today_br).strip()[:10]
                    is_boleto = bool(extracted.get("isBoleto"))

                    person = default_person or (caderno_names[0] if caderno_names else "Casa")
                    explicit_cad = False
                    if caption:
                        bot = WhatsAppFinancialBot()
                        cap_parsed = bot.parse_message(
                            caption,
                            default_person=person,
                            available_cadernos=available_cadernos,
                        )
                        if cap_parsed.get("explicitCaderno"):
                            person = cap_parsed["person"]
                            explicit_cad = True

                    parsed = {
                        "valid": amt > 0,
                        "description": desc,
                        "amount": round(amt, 2),
                        "category": cat,
                        "type": pay_type,
                        "person": person,
                        "explicitCaderno": explicit_cad,
                        "status": "paid" if pay_type in ("pix", "debit") and not is_boleto else "pending",
                        "dueDate": due,
                        "isBoleto": is_boleto,
                        "notes": str(extracted.get("notes") or "")[:140],
                        "totalInstallments": 1,
                        "currentInstallment": 1,
                        "installments": "À vista",
                        "source": "gemini_vision",
                    }
                    return {"success": True, "visionUsed": True, "needsGeminiKey": False, "parsed": parsed}
        except Exception as e:
            print(f"⚠️ [Zeca Vision] Erro ao chamar Gemini Vision: {e}", flush=True)

    fallback_parsed = None
    if caption and caption.strip():
        boleto_amt = extract_boleto_amount_from_text(caption)
        if boleto_amt > 0:
            fallback_parsed = {
                "valid": True,
                "description": "Boleto Bancário",
                "amount": boleto_amt,
                "category": "Habitação",
                "type": "fixed",
                "person": default_person or (caderno_names[0] if caderno_names else "Casa"),
                "explicitCaderno": False,
                "status": "pending",
                "dueDate": today_br,
                "isBoleto": True,
                "totalInstallments": 1,
                "currentInstallment": 1,
                "installments": "À vista",
                "source": "boleto_barcode",
            }
        else:
            bot = WhatsAppFinancialBot()
            cand = bot.parse_message(
                caption,
                default_person=default_person or (caderno_names[0] if caderno_names else "Casa"),
                available_cadernos=available_cadernos,
            )
            if cand and cand.get("amount", 0) > 0:
                fallback_parsed = cand
                fallback_parsed["source"] = "caption_parser"

    if not fallback_parsed:
        fallback_parsed = {
            "valid": False,
            "description": "Comprovante / Boleto",
            "amount": 0.0,
            "category": "Variável",
            "type": "pix",
            "person": default_person or (caderno_names[0] if caderno_names else "Casa"),
            "explicitCaderno": False,
            "status": "paid",
            "dueDate": today_br,
            "totalInstallments": 1,
            "currentInstallment": 1,
            "installments": "À vista",
            "source": "manual_fallback",
        }

    return {
        "success": True,
        "visionUsed": False,
        "needsGeminiKey": not bool(gemini_key),
        "parsed": fallback_parsed,
    }


def _advance_month_id(curr_m_id: str, steps: int = 1) -> str:
    try:
        y, m = map(int, curr_m_id.split("-"))
    except Exception:
        now = datetime.now()
        y, m = now.year, now.month
    total_m = (y * 12 + (m - 1)) + steps
    new_y = total_m // 12
    new_m = (total_m % 12) + 1
    return f"{new_y}-{new_m:02d}"


def _get_target_month(data: dict, target_month_id: str | None = None) -> dict | None:
    ensure_month_exists = _storage.get("ensure_month_exists")
    active_m_id = data.get("activeMonth") or datetime.now().strftime("%Y-%m")
    m_id = target_month_id or active_m_id
    month = next((m for m in data.get("months", []) if m.get("id") == m_id), None)
    if not month and ensure_month_exists:
        month = ensure_month_exists(data, m_id)
    if not month and data.get("months"):
        month = next((m for m in data["months"] if m.get("id") == active_m_id), data["months"][0])
    return month


def build_month_summary_text(data: dict, month_id: str | None = None) -> str:
    month = _get_target_month(data, month_id)
    if not month:
        return "Ainda não há nenhum mês ativo no seu painel."

    incomes = month.get("incomes", [])
    total_income_expected = sum(float(i.get("amount", 0) or 0) for i in incomes)
    total_income_received = sum(
        float(i.get("amount", 0) or 0) for i in incomes if i.get("status") == "received"
    )

    expenses = month.get("expenses", [])
    total_cards = 0.0
    total_pix_debit = 0.0
    total_fixed_others = 0.0
    total_paid = 0.0
    total_pending = 0.0

    for exp in expenses:
        etype = exp.get("type", "fixed")
        if etype == "card":
            subs = exp.get("subItems", [])
            amt = sum(float(s.get("amount", 0) or 0) for s in subs) if subs else float(exp.get("amount", 0) or 0)
            total_cards += amt
        elif etype in ("pix", "debit"):
            amt = float(exp.get("amount", 0) or 0)
            total_pix_debit += amt
        else:
            amt = float(exp.get("amount", 0) or 0)
            total_fixed_others += amt

        if exp.get("status") == "paid":
            total_paid += amt
        else:
            total_pending += amt

    total_expenses = total_cards + total_pix_debit + total_fixed_others
    projected_balance = total_income_expected - total_expenses
    acc_bal = month.get("accountBalance")

    lines = [
        f"*Resumo de {month.get('name', month.get('id'))}*",
        "",
        f"• *Entradas Previstas:* R$ {fmt_brl(total_income_expected)} (Recebido: R$ {fmt_brl(total_income_received)})",
        f"• *Total de Saídas:* R$ {fmt_brl(total_expenses)}",
        f"  - Pix / Débito: R$ {fmt_brl(total_pix_debit)}",
        f"  - Cartões de Crédito: R$ {fmt_brl(total_cards)}",
        f"  - Fixas / Boletos / Parcelas: R$ {fmt_brl(total_fixed_others)}",
        "",
        f"• *Já Pago:* R$ {fmt_brl(total_paid)}  |  *A Vencer:* R$ {fmt_brl(total_pending)}",
        f"• *Saldo Projetado do Mês:* R$ {fmt_brl(projected_balance)}",
    ]
    if acc_bal is not None:
        lines.append(f"• *Saldo em Conta:* R$ {fmt_brl(acc_bal)}")
    return "\n".join(lines)


def build_cards_summary_text(data: dict, month_id: str | None = None) -> str:
    month = _get_target_month(data, month_id)
    if not month:
        return "Nenhum mês encontrado para consultar cartões."

    cards = [e for e in month.get("expenses", []) if e.get("type") == "card"]
    if not cards:
        return f"Você ainda não tem nenhuma fatura de cartão registrada em *{month.get('name', month.get('id'))}*."

    total_all = 0.0
    lines = [f"*Faturas de Cartão — {month.get('name', month.get('id'))}*", ""]
    for c in cards:
        subs = c.get("subItems", [])
        amt = sum(float(s.get("amount", 0) or 0) for s in subs) if subs else float(c.get("amount", 0) or 0)
        total_all += amt
        status_label = "Pago" if c.get("status") == "paid" else "Em aberto"
        lines.append(
            f"• *{c.get('description', 'Cartão')}* ({c.get('person', 'Geral')}): R$ {fmt_brl(amt)} ({len(subs)} lançamentos — {status_label})"
        )
    lines.append("")
    lines.append(f"*Total nos Cartões:* R$ {fmt_brl(total_all)}")
    return "\n".join(lines)


def build_saldo_text(data: dict, month_id: str | None = None) -> str:
    month = _get_target_month(data, month_id)
    acc_bal = float((month or {}).get("accountBalance") or 0.0)
    boxes = data.get("savingsBoxes") or []
    total_saved = sum(float(b.get("currentAmount", 0) or 0) for b in boxes)
    total_net = acc_bal + total_saved

    lines = [
        "*Saldo Geral & Reservas*",
        "",
        f"• *Disponível em Conta:* R$ {fmt_brl(acc_bal)}",
        f"• *Total Guardado (Caixinhas):* R$ {fmt_brl(total_saved)}",
    ]

    if boxes:
        lines.append("")
        lines.append("*Detalhamento do que está guardado:*")
        for b in boxes:
            b_name = b.get("name") or "Caixinha"
            b_val = float(b.get("currentAmount", 0) or 0)
            target_val = float(b.get("targetAmount", 0) or 0)
            if target_val > 0:
                pct = min(100, int(round((b_val / target_val) * 100)))
                lines.append(f"  - {b_name}: R$ {fmt_brl(b_val)} ({pct}% da meta de R$ {fmt_brl(target_val)})")
            else:
                lines.append(f"  - {b_name}: R$ {fmt_brl(b_val)}")
    else:
        lines.append("  - Nenhuma caixinha criada ainda.")

    lines.append("")
    lines.append(f"*Total Disponível + Guardado:* R$ {fmt_brl(total_net)}")
    return "\n".join(lines)


def _parse_entry_date(entry: dict, month_id: str) -> datetime | None:
    created_at = entry.get("createdAt")
    if created_at:
        try:
            return datetime.fromisoformat(str(created_at).replace("Z", "+00:00")).replace(tzinfo=None)
        except Exception:
            pass

    due = str(entry.get("dueDate") or "").strip()
    try:
        m_year, m_mon = map(int, month_id.split("-"))
    except Exception:
        now = datetime.now()
        m_year, m_mon = now.year, now.month

    if re.match(r"^\d{1,2}/\d{1,2}(?:/\d{2,4})?$", due):
        parts = due.split("/")
        d_day = int(parts[0])
        d_mon = int(parts[1])
        d_year = int(parts[2]) if len(parts) == 3 else m_year
        if d_year < 100:
            d_year += 2000
        try:
            return datetime(d_year, d_mon, min(28, max(1, d_day)))
        except Exception:
            pass
    elif due.isdigit():
        d_day = min(28, max(1, int(due)))
        try:
            return datetime(m_year, m_mon, d_day)
        except Exception:
            pass

    return datetime(m_year, m_mon, 15)


def build_statement_text(data: dict, days: int = 30) -> str:
    days = max(1, min(90, int(days or 30)))
    now = datetime.now()
    cutoff = (now - timedelta(days=days)).replace(hour=0, minute=0, second=0, microsecond=0)
    end_dt = now.replace(hour=23, minute=59, second=59)

    entries = []
    seen_keys = set()

    for m in data.get("months", []):
        m_id = m.get("id", "")
        if not m_id:
            continue

        # Incomes
        for inc in m.get("incomes", []):
            amt = float(inc.get("amount", 0) or 0)
            if amt <= 0:
                continue
            dt = _parse_entry_date(inc, m_id)
            if dt and cutoff <= dt <= end_dt:
                key = ("inc", inc.get("id") or inc.get("description"), amt, dt.strftime("%Y-%m-%d"))
                if key in seen_keys:
                    continue
                seen_keys.add(key)
                entries.append({
                    "dt": dt,
                    "sign": "+",
                    "amount": amt,
                    "desc": inc.get("description") or "Entrada",
                    "method": "Receita" if inc.get("status") == "received" else "Receita prev.",
                    "person": inc.get("person") or "",
                })

        # Expenses & Card Subitems
        for exp in m.get("expenses", []):
            etype = exp.get("type", "fixed")
            person = exp.get("person") or ""
            if etype == "card":
                for sub in exp.get("subItems", []):
                    amt = float(sub.get("amount", 0) or 0)
                    if amt <= 0:
                        continue
                    dt = _parse_entry_date(sub, m_id)
                    if dt and cutoff <= dt <= end_dt:
                        key = ("sub", sub.get("id") or sub.get("description"), amt, dt.strftime("%Y-%m-%d"))
                        if key in seen_keys:
                            continue
                        seen_keys.add(key)
                        entries.append({
                            "dt": dt,
                            "sign": "-",
                            "amount": amt,
                            "desc": sub.get("description") or "Compra no Cartão",
                            "method": "Cartão",
                            "person": person,
                        })
            else:
                amt = float(exp.get("amount", 0) or 0)
                if amt <= 0:
                    continue
                dt = _parse_entry_date(exp, m_id)
                if dt and cutoff <= dt <= end_dt:
                    key = ("exp", exp.get("id") or exp.get("description"), amt, dt.strftime("%Y-%m-%d"))
                    if key in seen_keys:
                        continue
                    seen_keys.add(key)
                    method_map = {"pix": "PIX", "debit": "Débito", "fixed": "Fixa/Boleto", "installment": "Parcela", "recurrent": "Recorrente"}
                    entries.append({
                        "dt": dt,
                        "sign": "-",
                        "amount": amt,
                        "desc": exp.get("description") or "Despesa",
                        "method": method_map.get(etype, "Saída"),
                        "person": person,
                    })

    entries.sort(key=lambda x: x["dt"], reverse=True)

    total_in = sum(e["amount"] for e in entries if e["sign"] == "+")
    total_out = sum(e["amount"] for e in entries if e["sign"] == "-")
    net = total_in - total_out

    lines = [
        f"*Extrato dos últimos {days} dias* ({cutoff.strftime('%d/%m')} a {now.strftime('%d/%m')})",
        "",
    ]

    if not entries:
        lines.append(f"Nenhuma movimentação registrada nos últimos {days} dias.")
    else:
        for e in entries[:35]:
            p_suffix = f" ({e['person']})" if e["person"] else ""
            lines.append(
                f"• {e['dt'].strftime('%d/%m')} | {e['sign']} R$ {fmt_brl(e['amount'])} — {e['desc']} [{e['method']}]{p_suffix}"
            )
        if len(entries) > 35:
            lines.append(f"... e mais {len(entries) - 35} movimentações no período.")

    lines.extend([
        "",
        f"• *Total que entrou:* R$ {fmt_brl(total_in)}",
        f"• *Total que saiu:* R$ {fmt_brl(total_out)}",
        f"• *Balanço do período:* {'+' if net >= 0 else '-'} R$ {fmt_brl(abs(net))}",
    ])
    return "\n".join(lines)


def commit_parsed_expense(
    data: dict, user_id: str, parsed: dict, month_id: str | None = None, sender_name: str | None = None
) -> tuple[bool, dict]:
    ensure_cadernos = _storage.get("ensure_cadernos")
    save_data = _storage.get("save_data")

    if ensure_cadernos:
        ensure_cadernos(data, sender_name or parsed.get("person") or "Usuário")

    target_m_id = parsed.get("target_month_id") or month_id or data.get("activeMonth") or datetime.now().strftime("%Y-%m")
    target_month = _get_target_month(data, target_m_id)
    if not target_month:
        return False, {"error": "Nenhum mês ativo disponível."}

    cadernos = data.get("cadernos", [])
    target_cad_id, p_name = resolve_sender_caderno(
        cadernos=cadernos,
        sender_name=sender_name or "",
        explicit_caderno=bool(parsed.get("explicitCaderno", False)),
        requested_person=str(parsed.get("person") or ""),
        requested_cad_id=str(parsed.get("cadernoId") or ""),
    )

    parsed["person"] = p_name
    parsed["cadernoId"] = target_cad_id
    pay_type = parsed.get("type", "debit")
    amount = round(float(parsed.get("amount", 0.0)), 2)
    total_inst = max(1, int(parsed.get("totalInstallments", 1) or 1))
    curr_inst_start = max(1, int(parsed.get("currentInstallment", 1) or 1))
    now_iso = datetime.now().isoformat()

    created_parcels = []

    if pay_type == "card" or total_inst > 1:
        # Lança parcela inicial e todas as futuras automaticamente nos próximos meses
        first_card = None
        remaining_count = max(1, (total_inst - curr_inst_start) + 1)

        for offset in range(remaining_count):
            inst_num = curr_inst_start + offset
            m_id_loop = target_month["id"] if offset == 0 else _advance_month_id(target_month["id"], offset)
            m_obj = _get_target_month(data, m_id_loop)
            if not m_obj:
                continue

            if pay_type == "card":
                p_low = p_name.lower()
                existing_card = next(
                    (
                        e
                        for e in m_obj.get("expenses", [])
                        if e.get("type") == "card"
                        and (e.get("cadernoId") == target_cad_id or str(e.get("person", "")).lower() == p_low)
                    ),
                    None,
                )
                if not existing_card:
                    existing_card = next((e for e in m_obj.get("expenses", []) if e.get("type") == "card"), None)

                inst_label = "À vista" if total_inst == 1 else f"{inst_num}/{total_inst}"
                sub_id = f"sub-{int(datetime.now().timestamp() * 1000)}-{offset}"
                new_sub = {
                    "id": sub_id,
                    "description": parsed.get("description", "Compra no Cartão"),
                    "amount": amount,
                    "category": parsed.get("category", "Variável"),
                    "dueDate": parsed.get("dueDate", datetime.now().strftime("%d/%m")),
                    "type": "variable",
                    "totalInstallments": total_inst,
                    "currentInstallment": inst_num,
                    "installments": inst_label,
                    "createdAt": now_iso,
                }

                if existing_card:
                    existing_card.setdefault("subItems", []).append(new_sub)
                    existing_card["amount"] = round(
                        sum(float(s.get("amount", 0.0) or 0.0) for s in existing_card["subItems"]), 2
                    )
                    card_id = existing_card.get("id")
                else:
                    card_id = f"card-{int(datetime.now().timestamp() * 1000)}-{offset}"
                    existing_card = {
                        "id": card_id,
                        "person": p_name,
                        "cadernoId": target_cad_id,
                        "category": "Cartão de Crédito",
                        "description": f"Cartão {p_name}",
                        "amount": amount,
                        "dueDate": "10",
                        "status": "pending",
                        "type": "card",
                        "totalInstallments": 1,
                        "currentInstallment": 1,
                        "installments": "À vista",
                        "subItems": [new_sub],
                    }
                    m_obj.setdefault("expenses", []).append(existing_card)

                if offset == 0:
                    first_card = existing_card

                created_parcels.append({
                    "monthId": m_obj["id"],
                    "expenseId": card_id,
                    "subItemId": sub_id,
                    "amount": amount,
                    "type": "card",
                })
            else:
                # Parcelamento fora de cartão
                exp_id = f"exp-{int(datetime.now().timestamp() * 1000)}-{offset}"
                inst_label = f"{inst_num}/{total_inst}"
                desc_inst = f"{parsed.get('description', 'Parcela')} ({inst_label})"
                new_exp = {
                    "id": exp_id,
                    "person": p_name,
                    "cadernoId": target_cad_id,
                    "category": parsed.get("category", "Variável"),
                    "description": desc_inst,
                    "amount": amount,
                    "dueDate": parsed.get("dueDate", datetime.now().strftime("%d/%m")),
                    "status": "pending",
                    "type": "installment",
                    "totalInstallments": total_inst,
                    "currentInstallment": inst_num,
                    "installments": inst_label,
                    "subItems": [],
                    "createdAt": now_iso,
                }
                m_obj.setdefault("expenses", []).append(new_exp)
                if offset == 0:
                    first_card = new_exp
                created_parcels.append({
                    "monthId": m_obj["id"],
                    "expenseId": exp_id,
                    "subItemId": "",
                    "amount": amount,
                    "type": "installment",
                })

        inst_tracking_id = None
        if total_inst > 1:
            inst_tracking_id = f"inst-{int(datetime.now().timestamp() * 1000)}"
            data.setdefault("futureInstallments", []).append({
                "id": inst_tracking_id,
                "person": p_name,
                "description": parsed.get("description", "Parcelamento"),
                "card": f"Cartão {p_name}" if pay_type == "card" else f"Parcelamento ({p_name})",
                "installmentAmount": amount,
                "currentInstallment": curr_inst_start,
                "totalInstallments": total_inst,
                "endMonth": f"+{total_inst - curr_inst_start} meses",
                "status": "active",
            })

        primary_ref = created_parcels[0] if created_parcels else {}
        action_meta = {
            "monthId": primary_ref.get("monthId", target_month["id"]),
            "expenseId": primary_ref.get("expenseId", ""),
            "subItemId": primary_ref.get("subItemId", ""),
            "amount": amount,
            "type": pay_type,
            "description": parsed.get("description", "Compra no Cartão"),
            "deductedBalance": False,
            "createdParcels": created_parcels,
            "futureInstId": inst_tracking_id,
            "createdAt": now_iso,
        }
        data["lastZecaAction"] = action_meta
        if save_data:
            save_data(data, user_id)

        bot = WhatsAppFinancialBot()
        reply = bot.generate_reply(
            parsed,
            active_month_name=target_month.get("name", "Mês Atual"),
            current_balance=target_month.get("accountBalance"),
        )
        return True, {
            "reply": reply,
            "expense": first_card,
            "action": action_meta,
            "monthId": target_month["id"],
            "accountBalance": target_month.get("accountBalance"),
        }

    # Despesa regular à vista / fixa / boleto (1x)
    exp_id = f"exp-{int(datetime.now().timestamp() * 1000)}"
    status = parsed.get("status") or ("paid" if pay_type in ("pix", "debit", "variable") else "pending")
    new_exp = {
        "id": exp_id,
        "person": p_name,
        "cadernoId": target_cad_id,
        "category": parsed.get("category", "Variável"),
        "description": parsed.get("description", "Despesa"),
        "amount": amount,
        "dueDate": parsed.get("dueDate", datetime.now().strftime("%d/%m")),
        "status": status,
        "type": pay_type,
        "totalInstallments": 1,
        "currentInstallment": 1,
        "installments": "À vista",
        "subItems": [],
        "createdAt": now_iso,
    }
    target_month.setdefault("expenses", []).append(new_exp)

    deducted = False
    if pay_type in ("debit", "pix", "variable") and status == "paid":
        if target_month.get("accountBalance") is not None:
            target_month["accountBalance"] = max(
                0.0, round(float(target_month["accountBalance"]) - amount, 2)
            )
            deducted = True

    action_meta = {
        "monthId": target_month["id"],
        "expenseId": exp_id,
        "subItemId": "",
        "amount": amount,
        "type": pay_type,
        "description": new_exp["description"],
        "deductedBalance": deducted,
        "createdParcels": [{"monthId": target_month["id"], "expenseId": exp_id, "subItemId": "", "amount": amount, "type": pay_type}],
        "createdAt": now_iso,
    }
    data["lastZecaAction"] = action_meta
    if save_data:
        save_data(data, user_id)

    bot = WhatsAppFinancialBot()
    reply = bot.generate_reply(
        parsed,
        active_month_name=target_month.get("name", "Mês Atual"),
        current_balance=target_month.get("accountBalance"),
    )
    return True, {
        "reply": reply,
        "expense": new_exp,
        "action": action_meta,
        "monthId": target_month["id"],
        "accountBalance": target_month.get("accountBalance"),
    }


def undo_last_zeca_action(
    data: dict, user_id: str, month_id: str | None = None, exp_id: str | None = None, sub_id: str | None = None
) -> tuple[bool, str]:
    save_data = _storage.get("save_data")
    last = data.get("lastZecaAction")

    parcels_to_remove = []
    # Se temos lastZecaAction correspondente (ou chamada direta /desfazer), remove todas as parcelas associadas
    if last and (not exp_id or exp_id == last.get("expenseId")) and last.get("createdParcels"):
        parcels_to_remove = last.get("createdParcels", [])
    elif month_id and exp_id:
        parcels_to_remove = [{"monthId": month_id, "expenseId": exp_id, "subItemId": sub_id or ""}]
    elif last and last.get("monthId") and last.get("expenseId"):
        parcels_to_remove = [{"monthId": last["monthId"], "expenseId": last["expenseId"], "subItemId": last.get("subItemId", "")}]

    if not parcels_to_remove:
        return False, "Não encontrei nenhum lançamento recente do Zeca para desfazer."

    removed_desc = (last or {}).get("description")
    removed_amt = float((last or {}).get("amount") or 0.0)
    removed_count = 0

    for ref in parcels_to_remove:
        m_id = ref.get("monthId")
        e_id = ref.get("expenseId")
        s_id = ref.get("subItemId", "")
        month = next((m for m in data.get("months", []) if m.get("id") == m_id), None)
        if not month:
            continue

        if s_id:
            card = next((e for e in month.get("expenses", []) if e.get("id") == e_id), None)
            if card:
                subs = card.get("subItems", [])
                sub = next((s for s in subs if s.get("id") == s_id), None)
                if sub:
                    removed_desc = removed_desc or sub.get("description", "Item")
                    removed_amt = removed_amt or float(sub.get("amount", 0.0) or 0.0)
                    card["subItems"] = [s for s in subs if s.get("id") != s_id]
                    card["amount"] = round(sum(float(s.get("amount", 0.0) or 0.0) for s in card["subItems"]), 2)
                    removed_count += 1
        else:
            exp = next((e for e in month.get("expenses", []) if e.get("id") == e_id), None)
            if exp:
                removed_desc = removed_desc or exp.get("description", "Despesa")
                removed_amt = removed_amt or float(exp.get("amount", 0.0) or 0.0)
                exp_type = exp.get("type", "")
                month["expenses"] = [e for e in month.get("expenses", []) if e.get("id") != e_id]
                if exp.get("status") == "paid" and exp_type in ("debit", "pix", "variable"):
                    if month.get("accountBalance") is not None:
                        month["accountBalance"] = round(float(month["accountBalance"]) + float(exp.get("amount", 0.0) or 0.0), 2)
                removed_count += 1

    if removed_count == 0:
        return False, "Esse lançamento já foi removido anteriormente."

    # Remove registro futuro de parcelas se existir
    if last and last.get("futureInstId"):
        fid = last.get("futureInstId")
        data["futureInstallments"] = [f for f in data.get("futureInstallments", []) if f.get("id") != fid]

    data.pop("lastZecaAction", None)
    if save_data:
        save_data(data, user_id)

    parcel_note = f" ({removed_count} parcelas removidas)" if removed_count > 1 else ""
    return (
        True,
        f"*Lançamento desfeito*{parcel_note}\n\nRemovi *\"{removed_desc or 'Item'}\"* (R$ {fmt_brl(removed_amt)}) do seu caderno.",
    )


def build_welcome_intro(name: str = "amigo", linked: bool = True, is_group: bool = False) -> str:
    first = (name or "amigo").strip().split()[0]
    if is_group:
        return (
            "Fala pessoal, tudo bom?\n"
            "Eu sou o Zeca, assistente financeiro do Organize Aí.\n\n"
            "Minha função aqui é tornar a vida financeira de vocês mais fácil.\n"
            "Sei que planilhas, anotações e bloco de notas, pro dia a dia, não funcionam. "
            "Para as coisas grandes até pode funcionar, mas aquelas compras pós-almoço, um docinho, aquele refri ou cafezinho sempre caem no esquecimento. E é para isso que eu tô aqui, para ajudar vocês nisso.\n\n"
            "Basta mandar um áudio, uma foto ou um texto que eu atualizo tudo no caderno de quem enviou.\n\n"
            "O grupo já está conectado e pronto para uso.\n"
            "Toquem em *Começar* que eu vou mostrar melhor como fazer cada coisa."
        )
    if linked:
        return (
            f"Fala {first}, tudo bom?\n"
            "Eu sou o Zeca, seu assistente financeiro do Organize Aí.\n\n"
            "Minha função aqui é tornar sua vida financeira mais fácil.\n"
            "Sei que planilhas, anotações e bloco de notas, pro dia a dia, não funcionam.\n"
            "Para as coisas grandes até pode funcionar, mas para aquelas compras pós-almoço, um docinho, aquele refri ou cafezinho sempre cai no esquecimento. E é para isso que eu tô aqui, para te ajudar nisso.\n\n"
            "Basta mandar um áudio, uma foto ou um texto que eu atualizo tudo pra você.\n\n"
            "Sua conta já está conectada e pronta para uso.\n"
            "Toque em *Começar* que eu vou te mostrar melhor como fazer cada coisa."
        )
    return (
        f"Fala {first}, tudo bom?\n"
        "Eu sou o Zeca, seu assistente financeiro do Organize Aí.\n\n"
        "Minha função aqui é tornar sua vida financeira mais fácil.\n"
        "Sei que planilhas, anotações e bloco de notas, pro dia a dia, não funcionam, especialmente para aquelas compras pós-almoço, um docinho, um refri ou cafezinho que sempre caem no esquecimento. Basta mandar um áudio, uma foto ou um texto que eu atualizo tudo pra você.\n\n"
        "Para conectar sua conta antes de usar, acesse apporganizeai.com.br, toque em \"Fale com o Zeca\" e clique em \"Conectar Telegram\"."
    )


def build_help_reply() -> str:
    return (
        "*Como usar o Zeca — Organize Aí*\n\n"
        "Envie qualquer lançamento por *texto, áudio ou foto* de comprovante/boleto:\n\n"
        "*Exemplos de lançamento:*\n"
        "• \"Almoço 35 no Pix\"\n"
        "• \"Farmácia 68,90 no crédito\"\n"
        "• \"Tênis 400 em 4x no cartão\" (lança as próximas parcelas automaticamente)\n\n"
        "*Atalhos disponíveis:*\n"
        "• /resumo — Resumo do mês e projeção de saldo\n"
        "• /fatura — Total detalhado das faturas de cartão\n"
        "• /extrato — Entradas e saídas por período (7, 15, 20 ou 30 dias)\n"
        "• #saldo (ou /saldo) — Disponível em conta + caixinhas guardadas\n"
        "• /desfazer — Apagar o último lançamento\n"
        "• /desconectar — Remover o vínculo desta conta"
    )


def process_zeca_message(
    user_id: str,
    text: str = "",
    channel: str = "web",
    sender_name: str | None = None,
    month_id: str | None = None,
    preview_only: bool = False,
    parsed_override: dict | None = None,
) -> dict:
    """Processa consultas, extrato, saldo, desfazer e lançamentos de forma unificada."""
    load_data = _storage.get("load_data")
    get_users = _storage.get("get_users")
    ensure_cadernos = _storage.get("ensure_cadernos")
    if not load_data:
        return {"success": False, "error": "Armazenamento não inicializado."}

    data = load_data(user_id)
    user_obj = None
    if get_users:
        user_obj = next((u for u in get_users() if u.get("id") == user_id), None)

    display_name = sender_name or (user_obj.get("name") if user_obj else None) or "Usuário"
    if ensure_cadernos:
        ensure_cadernos(data, display_name)

    cadernos = data.get("cadernos", [])
    _, default_person = resolve_sender_caderno(cadernos, display_name, explicit_caderno=False)
    active_m_id = month_id or data.get("activeMonth") or datetime.now().strftime("%Y-%m")

    # 1. Commit direto após conferência na tela ou visão
    if parsed_override and isinstance(parsed_override, dict):
        parsed_override.setdefault("explicitCaderno", True)
        ok, res = commit_parsed_expense(
            data, user_id, parsed_override, month_id=active_m_id, sender_name=display_name
        )
        if not ok:
            return {"success": False, "error": res.get("error", "Erro ao salvar.")}
        return {
            "success": True,
            "intent": "expense_committed",
            "reply": res["reply"],
            "expense": res["expense"],
            "action": res["action"],
            "data": data,
        }

    # Remove @BotUsername em grupos para comandos tipo /resumo@Zeca_OrganizeAi_bot
    clean_text = re.sub(r"^(/\w+)@\S+", r"\1", (text or "").strip())
    t_lower = clean_text.lower()

    # 2. Comando Desfazer
    if t_lower in ("/desfazer", "desfazer", "apagar ultimo", "apagar último", "desfaz", "errei", "cancelar ultimo"):
        ok, msg = undo_last_zeca_action(data, user_id)
        return {"success": ok, "intent": "undo", "reply": msg, "data": data}

    # 3. Comando #saldo / /saldo (Conta + Caixinhas Guardadas)
    if (
        t_lower in ("#saldo", "/saldo", "saldo", "meu saldo", "saldo em conta", "caixinhas")
        or any(k in t_lower for k in ["#saldo", "/saldo", "quanto tenho guardado", "quanto tem na conta", "saldo e caixinha"])
    ):
        msg = build_saldo_text(data, active_m_id)
        return {"success": True, "intent": "query_saldo", "reply": msg}

    # 4. Comando /extrato (7, 15, 20 ou 30 dias)
    ext_match = re.match(r"^(?:/extrato|#extrato|extrato)(?:\s+(?:de\s+|dos\s+[uú]ltimos\s+)?(\d{1,2})\s*(?:d|dias?)?)?$", t_lower)
    if ext_match or "extrato bancario" in t_lower or "extrato bancário" in t_lower or "extrato do mes" in t_lower or "extrato do mês" in t_lower:
        days_arg = None
        if ext_match and ext_match.group(1):
            days_arg = int(ext_match.group(1))
        else:
            d_search = re.search(r"(\d{1,2})\s*dias?", t_lower)
            if d_search:
                days_arg = int(d_search.group(1))

        if days_arg is None and channel == "telegram":
            return {
                "success": True,
                "intent": "ask_extrato_period",
                "reply": "*Extrato Bancário*\n\nSelecione o período desejado abaixo:",
            }

        msg = build_statement_text(data, days=days_arg or 30)
        return {"success": True, "intent": "query_extrato", "reply": msg}

    # 5. Comando /resumo
    if (
        t_lower in ("/resumo", "resumo", "como estou")
        or any(k in t_lower for k in ["quanto gastei", "quanto já gastei", "quanto ja gastei", "resumo do mes", "resumo do mês", "quanto sobra"])
    ):
        msg = build_month_summary_text(data, active_m_id)
        return {"success": True, "intent": "query_summary", "reply": msg}

    # 6. Comando /fatura
    if (
        t_lower in ("/fatura", "fatura", "faturas")
        or any(k in t_lower for k in ["total do cartao", "total do cartão", "quanto deu o cartao", "quanto deu o cartão", "quanto ta a fatura", "quanto tá a fatura"])
    ):
        msg = build_cards_summary_text(data, active_m_id)
        return {"success": True, "intent": "query_cards", "reply": msg}

    # 7. Ajuda / Saudações
    if t_lower in ("/ajuda", "/help", "ajuda", "help", "oi", "olá", "ola", "bom dia", "boa tarde", "boa noite", "fala zeca", "zeca", "teste"):
        return {"success": True, "intent": "help", "reply": build_help_reply()}

    # 8. Boleto digitável puro
    boleto_amt = extract_boleto_amount_from_text(clean_text)
    if boleto_amt > 0:
        parsed = {
            "valid": True,
            "description": "Boleto Bancário",
            "amount": boleto_amt,
            "category": "Habitação",
            "type": "fixed",
            "person": default_person,
            "explicitCaderno": False,
            "status": "pending",
            "dueDate": datetime.now().strftime("%d/%m"),
            "totalInstallments": 1,
            "currentInstallment": 1,
            "installments": "À vista",
        }
    else:
        bot = WhatsAppFinancialBot()
        parsed = bot.parse_message(
            clean_text,
            sender_name=display_name,
            ref_month_id=active_m_id,
            default_person=default_person,
            available_cadernos=cadernos,
        )

    if not parsed or float(parsed.get("amount", 0) or 0) <= 0:
        return {
            "success": True,
            "intent": "not_understood",
            "reply": (
                "Não identifiquei um valor nessa mensagem.\n\n"
                "Exemplos: \"Mercado 85 no Pix\", \"#saldo\" ou \"/extrato\"."
            ),
        }

    if preview_only:
        return {"success": True, "intent": "expense_preview", "parsed": parsed, "cadernos": cadernos}

    ok, res = commit_parsed_expense(data, user_id, parsed, month_id=active_m_id, sender_name=display_name)
    if not ok:
        return {"success": False, "error": res.get("error", "Erro ao lançar.")}

    return {
        "success": True,
        "intent": "expense_committed",
        "reply": res["reply"],
        "parsed": parsed,
        "expense": res["expense"],
        "action": res["action"],
        "data": data,
    }


# -------------------------------------------------------------
# INTEGRAÇÃO OFICIAL TELEGRAM BOT API (POLLING + WEBHOOK)
# -------------------------------------------------------------
def _to_telegram_html(text: str) -> str:
    """Converte *negrito* e _itálico_ simples para HTML seguro do Telegram sem quebrar com '_'."""
    escaped = html.escape(text or "", quote=False)
    escaped = re.sub(r"\*([^*\n]+)\*", r"<b>\1</b>", escaped)
    escaped = re.sub(r"(?<!\w)_([^_\n]+)_(?!\w)", r"<i>\1</i>", escaped)
    return escaped


def telegram_api_call(method: str, payload: dict | None = None, timeout: int = 15) -> dict | None:
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    if not token:
        return None
    try:
        res = requests.post(
            f"https://api.telegram.org/bot{token}/{method}",
            json=payload or {},
            timeout=timeout,
        )
        if res.ok:
            return res.json()
        print(f"⚠️ [Telegram {method}] HTTP {res.status_code}: {res.text[:200]}", flush=True)
    except Exception as e:
        print(f"⚠️ [Telegram {method}] Erro: {e}", flush=True)
    return None


def telegram_send_message(chat_id, text: str, reply_markup: dict | None = None):
    payload = {
        "chat_id": chat_id,
        "text": _to_telegram_html(text),
        "parse_mode": "HTML",
    }
    if reply_markup:
        payload["reply_markup"] = reply_markup
    res = telegram_api_call("sendMessage", payload)
    if res is None:
        payload["text"] = text
        payload.pop("parse_mode", None)
        telegram_api_call("sendMessage", payload)


def telegram_download_file(file_id: str) -> bytes | None:
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    if not token or not file_id:
        return None
    info = telegram_api_call("getFile", {"file_id": file_id})
    if not info or not info.get("ok"):
        return None
    file_path = info.get("result", {}).get("file_path")
    if not file_path:
        return None
    try:
        r = requests.get(f"https://api.telegram.org/file/bot{token}/{file_path}", timeout=20)
        if r.ok:
            return r.content
    except Exception as e:
        print(f"⚠️ [Telegram Download] Erro: {e}", flush=True)
    return None


def _build_expense_inline_keyboard(action: dict | None) -> dict | None:
    if not action:
        return None
    m_id = action.get("monthId", "")
    e_id = action.get("expenseId", "")
    s_id = action.get("subItemId", "")
    return {
        "inline_keyboard": [
            [
                {"text": "Desfazer", "callback_data": f"undo|{m_id}|{e_id}|{s_id}"},
                {"text": "Resumo do Mês", "callback_data": "summary"},
            ]
        ]
    }


def _build_extrato_period_keyboard() -> dict:
    return {
        "inline_keyboard": [
            [
                {"text": "7 dias", "callback_data": "extrato|7"},
                {"text": "15 dias", "callback_data": "extrato|15"},
            ],
            [
                {"text": "20 dias", "callback_data": "extrato|20"},
                {"text": "30 dias", "callback_data": "extrato|30"},
            ],
        ]
    }


def _build_welcome_keyboard() -> dict:
    return {
        "inline_keyboard": [
            [{"text": "Começar", "callback_data": "welcome_guide"}]
        ]
    }


def _inline_keyboard_for_result(res: dict) -> dict | None:
    intent = res.get("intent")
    if intent == "expense_committed":
        return _build_expense_inline_keyboard(res.get("action"))
    if intent == "ask_extrato_period":
        return _build_extrato_period_keyboard()
    return None


def handle_telegram_update(update: dict):
    """Processa atualizações recebidas do Telegram (Webhook ou Long Polling) em privado ou grupos."""
    if not isinstance(update, dict):
        return

    # 1. Botões inline clicados pelo usuário
    cb = update.get("callback_query")
    if cb:
        cb_id = cb.get("id")
        cb_data = cb.get("data", "")
        msg_obj = cb.get("message", {})
        chat_id = msg_obj.get("chat", {}).get("id")
        from_id = cb.get("from", {}).get("id")
        user = resolve_user_by_telegram(chat_id, from_user_id=from_id)

        if cb_data == "welcome_guide":
            telegram_api_call("answerCallbackQuery", {"callback_query_id": cb_id})
            telegram_send_message(chat_id, build_help_reply())
            return

        if not user:
            telegram_api_call("answerCallbackQuery", {"callback_query_id": cb_id, "text": "Conta não vinculada."})
            return

        if cb_data.startswith("undo|"):
            parts = cb_data.split("|")
            m_id = parts[1] if len(parts) > 1 else None
            e_id = parts[2] if len(parts) > 2 else None
            s_id = parts[3] if len(parts) > 3 else ""
            data = _storage["load_data"](user["id"])
            ok, msg_txt = undo_last_zeca_action(data, user["id"], month_id=m_id, exp_id=e_id, sub_id=s_id)
            telegram_api_call("answerCallbackQuery", {"callback_query_id": cb_id, "text": "Desfeito" if ok else "Aviso"})
            telegram_send_message(chat_id, msg_txt)
            return

        if cb_data.startswith("extrato|"):
            try:
                days = int(cb_data.split("|")[1])
            except Exception:
                days = 30
            data = _storage["load_data"](user["id"])
            telegram_api_call("answerCallbackQuery", {"callback_query_id": cb_id})
            telegram_send_message(chat_id, build_statement_text(data, days=days))
            return

        if cb_data == "summary":
            res = process_zeca_message(user["id"], "/resumo", channel="telegram", sender_name=user.get("name"))
            telegram_api_call("answerCallbackQuery", {"callback_query_id": cb_id})
            telegram_send_message(chat_id, res.get("reply", ""))
            return

        telegram_api_call("answerCallbackQuery", {"callback_query_id": cb_id})
        return

    # 2. Mensagens normais (Texto, Voz/Áudio, Foto)
    msg = update.get("message") or update.get("edited_message")
    if not msg:
        return

    chat = msg.get("chat", {})
    chat_id = chat.get("id")
    if not chat_id:
        return

    is_group = chat.get("type") in ("group", "supergroup")
    from_user = msg.get("from", {})
    from_user_id = from_user.get("id")
    username = from_user.get("username", "")
    first_name = from_user.get("first_name", "") or "Usuário"
    text = (msg.get("text") or msg.get("caption") or "").strip()

    # Comando de vínculo / boas-vindas: /start [codigo] ou /boasvindas
    clean_cmd = re.sub(r"^(/\w+)@\S+", r"\1", text)
    if clean_cmd.startswith("/start") or clean_cmd.lower() == "/boasvindas":
        parts = clean_cmd.split(maxsplit=1)
        if clean_cmd.startswith("/start") and len(parts) == 2 and parts[1].strip():
            ok, result = link_telegram_account(
                chat_id, username, first_name, parts[1].strip(), is_group=is_group, from_user_id=from_user_id
            )
            if ok:
                linked_name = result.get("name", first_name)
                intro = build_welcome_intro(linked_name, linked=True, is_group=is_group)
                telegram_send_message(chat_id, intro, reply_markup=_build_welcome_keyboard())
            else:
                telegram_send_message(chat_id, f"{result}")
            return

        existing_user = resolve_user_by_telegram(chat_id, from_user_id=from_user_id)
        if existing_user:
            intro = build_welcome_intro(existing_user.get("name", first_name), linked=True, is_group=is_group)
            telegram_send_message(chat_id, intro, reply_markup=_build_welcome_keyboard())
        else:
            telegram_send_message(chat_id, build_welcome_intro(first_name, linked=False, is_group=is_group))
        return

    # Resolve usuário dono do chat (em grupo, prioriza quem enviou a mensagem para identificar o caderno correto)
    sender_user = resolve_user_by_telegram(None, from_user_id=from_user_id)
    user = sender_user or resolve_user_by_telegram(chat_id, from_user_id=from_user_id)

    if not user:
        if not is_group:
            telegram_send_message(chat_id, build_welcome_intro(first_name, linked=False, is_group=False))
        return

    effective_sender_name = (sender_user.get("name") if sender_user else None) or first_name or user.get("name")

    clean_lower = re.sub(r"@\S+$", "", text.lower().strip())
    if clean_lower in ("/desvincular", "/desconectar", "/sair", "desvincular", "desconectar"):
        unlink_telegram_account(user["id"])
        telegram_send_message(
            chat_id,
            "Telegram desconectado com sucesso.\n\n"
            "Quando quiser reconectar ou testar a entrada novamente, acesse apporganizeai.com.br, abra \"Fale com o Zeca\" e clique em \"Conectar Telegram\".",
        )
        return

    # 2A. Áudio / Nota de Voz
    voice_obj = msg.get("voice") or msg.get("audio")
    if voice_obj:
        file_id = voice_obj.get("file_id")
        telegram_api_call("sendChatAction", {"chat_id": chat_id, "action": "typing"})
        audio_bytes = telegram_download_file(file_id)
        if not audio_bytes:
            telegram_send_message(chat_id, "Não consegui baixar o seu áudio. Tente enviar novamente.")
            return

        temp_ogg = os.path.join("/tmp", f"tg_voice_{chat_id}_{int(time.time()*1000)}.ogg")
        try:
            with open(temp_ogg, "wb") as f:
                f.write(audio_bytes)
            import transcribe_audio

            transcribed = (transcribe_audio.transcribe(temp_ogg) or "").strip()
        except Exception as te:
            print(f"⚠️ [Telegram Transcribe] Erro: {te}", flush=True)
            transcribed = ""
        finally:
            if os.path.exists(temp_ogg):
                try:
                    os.remove(temp_ogg)
                except Exception:
                    pass

        if not transcribed:
            telegram_send_message(chat_id, "Não consegui entender o áudio com clareza. Tente novamente ou envie em texto.")
            return

        res = process_zeca_message(user["id"], transcribed, channel="telegram", sender_name=effective_sender_name)
        reply_txt = f"Áudio: \"{transcribed}\"\n\n" + (res.get("reply") or "")
        telegram_send_message(chat_id, reply_txt, reply_markup=_inline_keyboard_for_result(res))
        return

    # 2B. Foto de cupom fiscal, comprovante Pix ou boleto
    photos = msg.get("photo")
    if photos and isinstance(photos, list):
        best_photo = photos[-1]
        file_id = best_photo.get("file_id")
        telegram_api_call("sendChatAction", {"chat_id": chat_id, "action": "typing"})
        img_bytes = telegram_download_file(file_id)
        if not img_bytes:
            telegram_send_message(chat_id, "Não consegui baixar a foto. Pode reenviar?")
            return

        data = _storage["load_data"](user["id"])
        cadernos = data.get("cadernos", [])
        _, default_person = resolve_sender_caderno(cadernos, effective_sender_name, explicit_caderno=False)

        vision_res = analyze_financial_image(
            img_bytes,
            mime_type="image/jpeg",
            caption=text,
            default_person=default_person,
            available_cadernos=cadernos,
        )
        parsed = vision_res.get("parsed", {})
        if parsed and float(parsed.get("amount", 0) or 0) > 0:
            res = process_zeca_message(
                user["id"],
                text=text,
                channel="telegram",
                sender_name=effective_sender_name,
                parsed_override=parsed,
            )
            telegram_send_message(chat_id, res.get("reply", "Lançado pela foto."), reply_markup=_inline_keyboard_for_result(res))
        else:
            if vision_res.get("needsGeminiKey"):
                telegram_send_message(
                    chat_id,
                    "Recebi sua foto. Para leitura automática sem legenda, é necessário ativar a chave gratuita GEMINI_API_KEY no servidor.\n\n"
                    "Você também pode reenviar a foto com uma legenda curta, como: \"68,90 farmácia no crédito\".",
                )
            else:
                telegram_send_message(
                    chat_id,
                    "Não consegui identificar o valor nessa imagem. Reenvie com uma legenda rápida, por exemplo: \"45,90 mercado no pix\".",
                )
        return

    # 2C. Texto normal
    if text:
        res = process_zeca_message(user["id"], text, channel="telegram", sender_name=effective_sender_name)
        if res.get("intent") == "not_understood" and is_group:
            # Em grupos, ignora conversa aleatória do casal que não tenha valor ou comando financeiro
            return
        telegram_send_message(chat_id, res.get("reply") or build_help_reply(), reply_markup=_inline_keyboard_for_result(res))


def _telegram_polling_loop():
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    if not token:
        return
    uname = get_telegram_bot_username(force_refresh=True)
    # Atualiza descrição inicial (tela pré-Start) e menu de comandos do Telegram
    telegram_api_call("setMyDescription", {
        "description": (
            "Olá, eu sou o Zeca, seu assistente financeiro do Organize Aí.\n\n"
            "Mande gastos por texto, áudio ou foto de comprovante/boleto e consulte resumo, faturas, extrato e saldo em conta na hora."
        )
    })
    telegram_api_call("setMyCommands", {
        "commands": [
            {"command": "resumo", "description": "Ver resumo completo do mês e projeção"},
            {"command": "fatura", "description": "Ver total das faturas de cartão"},
            {"command": "extrato", "description": "Extrato de entradas e saídas (7, 15, 20 ou 30 dias)"},
            {"command": "saldo", "description": "Saldo em conta + valores guardados nas caixinhas"},
            {"command": "desfazer", "description": "Apagar o último lançamento feito"},
            {"command": "desconectar", "description": "Desvincular sua conta do Telegram"},
            {"command": "ajuda", "description": "Ver exemplos de comandos"},
        ]
    })
    print(f"🤖 [Telegram] Long-polling ativo para @{uname or 'bot'}!", flush=True)
    offset = 0
    while True:
        try:
            r = requests.get(
                f"https://api.telegram.org/bot{token}/getUpdates",
                params={"timeout": 25, "offset": offset, "allowed_updates": json.dumps(["message", "callback_query"])},
                timeout=35,
            )
            if r.ok:
                payload = r.json()
                for upd in payload.get("result", []):
                    offset = max(offset, int(upd.get("update_id", 0)) + 1)
                    try:
                        handle_telegram_update(upd)
                    except Exception as ue:
                        print(f"⚠️ [Telegram Update] Erro ao processar: {ue}", flush=True)
            else:
                time.sleep(5)
        except Exception as e:
            print(f"⚠️ [Telegram Polling] Reconectando após erro: {e}", flush=True)
            time.sleep(5)


def start_telegram_polling_if_configured():
    global _polling_started
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    use_webhook = os.environ.get("TELEGRAM_USE_WEBHOOK", "false").lower() == "true"
    if not token or use_webhook:
        return False
    with _polling_lock:
        if _polling_started:
            return True
        _polling_started = True
        t = threading.Thread(target=_telegram_polling_loop, name="TelegramPollingThread", daemon=True)
        t.start()
        return True
