from __future__ import annotations

import base64
import json
import os
import re
import threading
import time
import uuid
from datetime import datetime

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


def resolve_user_by_telegram(chat_id) -> dict | None:
    get_users = _storage.get("get_users")
    if not get_users or not chat_id:
        return None
    chat_str = str(chat_id).strip()
    users = get_users()
    return next((u for u in users if str(u.get("telegramChatId", "")).strip() == chat_str), None)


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


def link_telegram_account(chat_id, username: str, first_name: str, link_code: str) -> tuple[bool, dict | str]:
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
    # Unlink previous user on this chat_id if switching accounts
    for u in users:
        if str(u.get("telegramChatId", "")).strip() == chat_str and u.get("id") != user.get("id"):
            u.pop("telegramChatId", None)
            u.pop("telegramUsername", None)

    user["telegramChatId"] = chat_str
    if username:
        user["telegramUsername"] = username.lstrip("@")
    user["telegramFirstName"] = first_name or user.get("name", "")
    user["telegramConnectedAt"] = datetime.now().isoformat()
    # Rotate link code after consumption for security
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
    # Boletos bancários (47 dígitos) ou convênios (48 dígitos) trazem valor nos últimos 10 dígitos
    if len(digits) in (47, 48):
        try:
            cents = int(digits[-10:])
            if 0 < cents < 100000000:
                return round(cents / 100.0, 2)
        except Exception:
            pass
    return 0.0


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
                "Você é o Zeca, assistente financeiro brasileiro do app Organize Aí. "
                "Analise esta imagem (pode ser cupom fiscal, nota fiscal, comprovante de Pix, "
                "comprovante de cartão de débito/crédito ou boleto bancário). "
                "Extraia os dados para lançamento financeiro e responda APENAS em JSON válido com os campos:\n"
                "{\n"
                '  "isFinancial": true/false,\n'
                '  "description": "Nome curto e claro do local/conta/beneficiário (ex: Supermercado Angeloni, Energia Celesc, Pix João)",\n'
                '  "amount": 0.00,\n'
                '  "type": "pix" | "debit" | "card" | "fixed",\n'
                '  "category": "Alimentação" | "Transporte" | "Saúde & Bem-Estar" | "Habitação" | "Lazer" | "Dízimo / Doações" | "Educação" | "Variável",\n'
                f'  "dueDate": "DD/MM (use {today_br} se não houver vencimento futuro explícito)",\n'
                '  "isBoleto": true/false,\n'
                '  "notes": "Resumo curto de itens ou observação"\n'
                "}\n"
                "Regras:\n"
                "- Se for boleto / conta de água, luz, internet, condomínio: use type='fixed' e isBoleto=true.\n"
                "- Se for comprovante de Pix: use type='pix'.\n"
                "- Se for compra no crédito/parcelado: use type='card'.\n"
                "- Se for débito ou cupom fiscal sem menção a crédito/Pix: use type='debit'.\n"
                "- Se houver texto adicional do usuário (legenda), leve em conta: "
                f"'{caption or ''}'."
            )

            url = f"https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash:generateContent?key={gemini_key}"
            payload = {
                "contents": [
                    {
                        "parts": [
                            {"text": prompt},
                            {
                                "inlineData": {
                                    "mimeType": mime_type or "image/jpeg",
                                    "data": b64_img,
                                }
                            },
                        ]
                    }
                ],
                "generationConfig": {
                    "temperature": 0.1,
                    "responseMimeType": "application/json",
                },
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
                    # Remove possible markdown fences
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
                    if caption:
                        bot = WhatsAppFinancialBot()
                        cap_parsed = bot.parse_message(
                            caption,
                            default_person=person,
                            available_cadernos=available_cadernos,
                        )
                        if cap_parsed.get("person"):
                            person = cap_parsed["person"]

                    parsed = {
                        "valid": amt > 0,
                        "description": desc,
                        "amount": round(amt, 2),
                        "category": cat,
                        "type": pay_type,
                        "person": person,
                        "status": "paid" if pay_type in ("pix", "debit") and not is_boleto else "pending",
                        "dueDate": due,
                        "isBoleto": is_boleto,
                        "notes": str(extracted.get("notes") or "")[:140],
                        "totalInstallments": 1,
                        "currentInstallment": 1,
                        "installments": "À vista",
                        "source": "gemini_vision",
                    }
                    return {
                        "success": True,
                        "visionUsed": True,
                        "needsGeminiKey": False,
                        "parsed": parsed,
                    }
        except Exception as e:
            print(f"⚠️ [Zeca Vision] Erro ao chamar Gemini Vision: {e}", flush=True)

    # Fallback gratuito: verifica legenda ou linha digitável de boleto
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
        return "📊 Ainda não encontrei nenhum mês ativo no seu painel."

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
        f"📊 *Resumo de {month.get('name', month.get('id'))}*",
        "",
        f"💵 *Entradas Previstas:* R$ {fmt_brl(total_income_expected)} (Recebido: R$ {fmt_brl(total_income_received)})",
        f"💸 *Total de Saídas:* R$ {fmt_brl(total_expenses)}",
        f"  • ⚡ Pix / Débito: R$ {fmt_brl(total_pix_debit)}",
        f"  • 💳 Cartões de Crédito: R$ {fmt_brl(total_cards)}",
        f"  • 📌 Fixas / Boletos / Parcelas: R$ {fmt_brl(total_fixed_others)}",
        "",
        f"✅ *Já Pago:* R$ {fmt_brl(total_paid)}  |  ⏳ *A Vencer:* R$ {fmt_brl(total_pending)}",
        f"📈 *Saldo Projetado do Mês:* R$ {fmt_brl(projected_balance)}",
    ]
    if acc_bal is not None:
        lines.append(f"🏦 *Saldo Atual em Conta:* R$ {fmt_brl(acc_bal)}")
    return "\n".join(lines)


def build_cards_summary_text(data: dict, month_id: str | None = None) -> str:
    month = _get_target_month(data, month_id)
    if not month:
        return "💳 Nenhum mês encontrado para consultar cartões."

    cards = [e for e in month.get("expenses", []) if e.get("type") == "card"]
    if not cards:
        return f"💳 Você ainda não tem nenhuma fatura de cartão registrada em *{month.get('name', month.get('id'))}*."

    total_all = 0.0
    lines = [f"💳 *Faturas de Cartão — {month.get('name', month.get('id'))}*", ""]
    for c in cards:
        subs = c.get("subItems", [])
        amt = sum(float(s.get("amount", 0) or 0) for s in subs) if subs else float(c.get("amount", 0) or 0)
        total_all += amt
        status_emoji = "✅" if c.get("status") == "paid" else "⏳"
        lines.append(
            f"{status_emoji} *{c.get('description', 'Cartão')}* ({c.get('person', 'Geral')}): *R$ {fmt_brl(amt)}* ({len(subs)} lançamentos)"
        )
    lines.append("")
    lines.append(f"🧮 *Total nos Cartões:* R$ {fmt_brl(total_all)}")
    return "\n".join(lines)


def commit_parsed_expense(data: dict, user_id: str, parsed: dict, month_id: str | None = None) -> tuple[bool, dict]:
    ensure_cadernos = _storage.get("ensure_cadernos")
    save_data = _storage.get("save_data")

    if ensure_cadernos:
        ensure_cadernos(data, parsed.get("person") or "Usuário")

    target_m_id = parsed.get("target_month_id") or month_id or data.get("activeMonth")
    target_month = _get_target_month(data, target_m_id)
    if not target_month:
        return False, {"error": "Nenhum mês ativo disponível."}

    cadernos = data.get("cadernos", [])
    target_cad_id = parsed.get("cadernoId") or ""
    p_name = str(parsed.get("person") or "Casa").strip()
    p_lower = p_name.lower()

    if not target_cad_id:
        for c in cadernos:
            c_name_lower = c.get("name", "").lower()
            if p_lower and (p_lower in c_name_lower or c_name_lower in p_lower):
                target_cad_id = c.get("id")
                p_name = c.get("name", p_name)
                break
        if not target_cad_id and cadernos:
            target_cad_id = cadernos[0].get("id")
            if p_lower in ("casa", "usuario", "usuário", ""):
                p_name = cadernos[0].get("name", p_name)

    parsed["person"] = p_name
    pay_type = parsed.get("type", "debit")
    amount = round(float(parsed.get("amount", 0.0)), 2)

    if pay_type == "card":
        existing_card = next(
            (
                e
                for e in target_month.get("expenses", [])
                if e.get("type") == "card"
                and (e.get("cadernoId") == target_cad_id or str(e.get("person", "")).lower() == p_lower)
            ),
            None,
        )
        if not existing_card:
            existing_card = next((e for e in target_month.get("expenses", []) if e.get("type") == "card"), None)

        total_inst = int(parsed.get("totalInstallments", 1) or 1)
        curr_inst = int(parsed.get("currentInstallment", 1) or 1)
        inst_label = parsed.get("installments") or ("À vista" if total_inst == 1 else f"{curr_inst}/{total_inst}")
        sub_id = f"sub-{int(datetime.now().timestamp() * 1000)}"
        new_sub = {
            "id": sub_id,
            "description": parsed.get("description", "Compra no Cartão"),
            "amount": amount,
            "category": parsed.get("category", "Variável"),
            "dueDate": parsed.get("dueDate", "10"),
            "type": "variable",
            "totalInstallments": total_inst,
            "currentInstallment": curr_inst,
            "installments": inst_label,
        }

        if existing_card:
            existing_card.setdefault("subItems", []).append(new_sub)
            existing_card["amount"] = round(
                sum(float(s.get("amount", 0.0) or 0.0) for s in existing_card["subItems"]), 2
            )
            card_id = existing_card.get("id")
        else:
            card_id = f"card-{int(datetime.now().timestamp() * 1000)}"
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
            target_month.setdefault("expenses", []).append(existing_card)

        action_meta = {
            "monthId": target_month["id"],
            "expenseId": card_id,
            "subItemId": sub_id,
            "amount": amount,
            "type": "card",
            "description": new_sub["description"],
            "deductedBalance": False,
            "createdAt": datetime.now().isoformat(),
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
            "expense": existing_card,
            "action": action_meta,
            "monthId": target_month["id"],
            "accountBalance": target_month.get("accountBalance"),
        }

    # Regular expense: pix, debit, fixed, variable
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
        "createdAt": datetime.now().isoformat(),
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

    target_m_id = month_id or (last.get("monthId") if last else None)
    target_e_id = exp_id or (last.get("expenseId") if last else None)
    target_s_id = sub_id if sub_id is not None else (last.get("subItemId") if last else "")

    if not target_m_id or not target_e_id:
        return False, "🤔 Não encontrei nenhum lançamento recente do Zeca para desfazer."

    month = next((m for m in data.get("months", []) if m.get("id") == target_m_id), None)
    if not month:
        return False, "⚠️ O mês desse lançamento não foi encontrado."

    removed_desc = None
    removed_amt = 0.0
    removed_type = ""

    if target_s_id:
        card = next((e for e in month.get("expenses", []) if e.get("id") == target_e_id), None)
        if card:
            subs = card.get("subItems", [])
            sub = next((s for s in subs if s.get("id") == target_s_id), None)
            if sub:
                removed_desc = sub.get("description", "Item")
                removed_amt = float(sub.get("amount", 0.0) or 0.0)
                removed_type = "card"
                card["subItems"] = [s for s in subs if s.get("id") != target_s_id]
                card["amount"] = round(sum(float(s.get("amount", 0.0) or 0.0) for s in card["subItems"]), 2)
    else:
        exp = next((e for e in month.get("expenses", []) if e.get("id") == target_e_id), None)
        if exp:
            removed_desc = exp.get("description", "Despesa")
            removed_amt = float(exp.get("amount", 0.0) or 0.0)
            removed_type = exp.get("type", "")
            month["expenses"] = [e for e in month.get("expenses", []) if e.get("id") != target_e_id]
            if exp.get("status") == "paid" and removed_type in ("debit", "pix", "variable"):
                if month.get("accountBalance") is not None:
                    month["accountBalance"] = round(float(month["accountBalance"]) + removed_amt, 2)

    if not removed_desc:
        return False, "⚠️ Esse lançamento já foi removido anteriormente."

    data.pop("lastZecaAction", None)
    if save_data:
        save_data(data, user_id)

    return (
        True,
        f"🗑️ *Lançamento desfeito!*\n\nRemovi *\"{removed_desc}\"* (R$ {fmt_brl(removed_amt)}) do seu caderno.",
    )


def build_help_reply() -> str:
    return (
        "👋 *Fala aí! Aqui é o Zeca do Organize Aí!* 🤖\n\n"
        "Você pode falar comigo por *texto, áudio ou foto de comprovante/boleto*:\n\n"
        "💸 *Para lançar gastos:*\n"
        "• _\"Almoço 35 no Pix\"_\n"
        "• _\"Farmácia 68,90 no crédito\"_\n"
        "• _\"Mercado 240 em 3x no cartão\"_\n"
        "• Ou mande uma **foto** do cupom fiscal, comprovante de Pix ou boleto!\n\n"
        "📊 *Para consultar na hora:*\n"
        "• _/resumo_ ou _\"quanto gastei?\"_\n"
        "• _/fatura_ ou _\"total do cartão\"_\n"
        "• _/desfazer_ ou _\"apagar último\"_"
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
    """Processa consultas, desfazer e lançamentos de forma unificada para Telegram, Web e WhatsApp."""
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
    first_name = display_name.split()[0] if display_name else "Casa"

    if ensure_cadernos:
        ensure_cadernos(data, display_name)

    cadernos = data.get("cadernos", [])
    default_person = cadernos[0].get("name", first_name) if cadernos else first_name
    active_m_id = month_id or data.get("activeMonth") or datetime.now().strftime("%Y-%m")

    # 1. Commit direto quando o usuário já revisou/editou o preview ou foto
    if parsed_override and isinstance(parsed_override, dict):
        ok, res = commit_parsed_expense(data, user_id, parsed_override, month_id=active_m_id)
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

    clean_text = (text or "").strip()
    t_lower = clean_text.lower()

    # 2. Intents de comando / consulta
    if t_lower in ("/desfazer", "desfazer", "apagar ultimo", "apagar último", "desfaz", "errei", "cancelar ultimo"):
        ok, msg = undo_last_zeca_action(data, user_id)
        return {
            "success": ok,
            "intent": "undo",
            "reply": msg,
            "data": data,
        }

    if (
        t_lower in ("/resumo", "resumo", "saldo", "extrato")
        or any(k in t_lower for k in ["quanto gastei", "quanto já gastei", "quanto ja gastei", "resumo do mes", "resumo do mês", "como estou", "quanto sobra"])
    ):
        msg = build_month_summary_text(data, active_m_id)
        return {
            "success": True,
            "intent": "query_summary",
            "reply": msg,
        }

    if (
        t_lower in ("/fatura", "fatura", "faturas")
        or any(k in t_lower for k in ["total do cartao", "total do cartão", "quanto deu o cartao", "quanto deu o cartão", "quanto ta a fatura", "quanto tá a fatura"])
    ):
        msg = build_cards_summary_text(data, active_m_id)
        return {
            "success": True,
            "intent": "query_cards",
            "reply": msg,
        }

    if t_lower in ("/ajuda", "/help", "ajuda", "help", "oi", "olá", "ola", "bom dia", "boa tarde", "boa noite", "fala zeca", "zeca", "teste"):
        return {
            "success": True,
            "intent": "help",
            "reply": build_help_reply(),
        }

    # 3. Boleto digitável puro
    boleto_amt = extract_boleto_amount_from_text(clean_text)
    if boleto_amt > 0:
        parsed = {
            "valid": True,
            "description": "Boleto Bancário",
            "amount": boleto_amt,
            "category": "Habitação",
            "type": "fixed",
            "person": default_person,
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
                "🤔 Não identifiquei nenhum valor nessa mensagem.\n\n"
                "Tente mandar assim: _\"Mercado 85 no Pix\"_ ou _\"Resumo do mês\"_."
            ),
        }

    if preview_only:
        return {
            "success": True,
            "intent": "expense_preview",
            "parsed": parsed,
            "cadernos": cadernos,
        }

    ok, res = commit_parsed_expense(data, user_id, parsed, month_id=active_m_id)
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
        "text": text,
        "parse_mode": "Markdown",
    }
    if reply_markup:
        payload["reply_markup"] = reply_markup
    res = telegram_api_call("sendMessage", payload)
    # Fallback sem Markdown caso algum caractere especial cause erro de parse do Telegram
    if res is None:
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
                {"text": "🗑️ Desfazer", "callback_data": f"undo|{m_id}|{e_id}|{s_id}"},
                {"text": "📊 Resumo do Mês", "callback_data": "summary"},
            ]
        ]
    }


def handle_telegram_update(update: dict):
    """Processa qualquer atualização recebida do Telegram (Webhook ou Long Polling)."""
    if not isinstance(update, dict):
        return

    # 1. Botões inline clicados pelo usuário
    cb = update.get("callback_query")
    if cb:
        cb_id = cb.get("id")
        cb_data = cb.get("data", "")
        msg_obj = cb.get("message", {})
        chat_id = msg_obj.get("chat", {}).get("id")
        user = resolve_user_by_telegram(chat_id)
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
            telegram_api_call("answerCallbackQuery", {"callback_query_id": cb_id, "text": "Desfeito!" if ok else "Aviso"})
            telegram_send_message(chat_id, msg_txt)
            return

        if cb_data == "summary":
            res = process_zeca_message(user["id"], "/resumo", channel="telegram")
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

    from_user = msg.get("from", {})
    username = from_user.get("username", "")
    first_name = from_user.get("first_name", "") or "Amigo"
    text = (msg.get("text") or msg.get("caption") or "").strip()

    # Comando de vínculo: /start <codigo>
    if text.startswith("/start"):
        parts = text.split(maxsplit=1)
        if len(parts) == 2 and parts[1].strip():
            ok, result = link_telegram_account(chat_id, username, first_name, parts[1].strip())
            if ok:
                linked_name = result.get("name", first_name)
                telegram_send_message(
                    chat_id,
                    f"🎉 *Conta vinculada com sucesso, {linked_name.split()[0]}!*\n\n"
                    f"Agora tudo o que você mandar por aqui — *texto, áudio ou foto de comprovante/boleto* — vai direto pro seu painel no *Organize Aí*! 🚀\n\n"
                    f"{build_help_reply()}",
                )
            else:
                telegram_send_message(chat_id, f"⚠️ {result}")
            return

        existing_user = resolve_user_by_telegram(chat_id)
        if existing_user:
            telegram_send_message(chat_id, build_help_reply())
        else:
            telegram_send_message(
                chat_id,
                f"👋 *Olá, {first_name}! Eu sou o Zeca do Organize Aí!* 🤖\n\n"
                "Para eu saber em qual caderno lançar suas contas, clique em *\"🤖 Fale com o Zeca → Conectar Telegram\"* dentro do site `apporganizeai.com.br` e use o link exclusivo de lá!",
            )
        return

    # Resolve usuário dono do chat
    user = resolve_user_by_telegram(chat_id)
    if not user:
        telegram_send_message(
            chat_id,
            "🔒 *Sua conta do Organize Aí ainda não está vinculada a este Telegram.*\n\n"
            "Acesse `apporganizeai.com.br`, clique em *\"🤖 Fale com o Zeca\"* e clique no botão *\"Conectar Telegram\"* para vincular em 2 segundos!",
        )
        return

    if text.lower().strip() == "/desvincular":
        unlink_telegram_account(user["id"])
        telegram_send_message(chat_id, "✅ Telegram desvinculado com sucesso. Quando quiser voltar, gere um novo link no painel!")
        return

    # 2A. Áudio / Nota de Voz
    voice_obj = msg.get("voice") or msg.get("audio")
    if voice_obj:
        file_id = voice_obj.get("file_id")
        telegram_api_call("sendChatAction", {"chat_id": chat_id, "action": "typing"})
        audio_bytes = telegram_download_file(file_id)
        if not audio_bytes:
            telegram_send_message(chat_id, "⚠️ Não consegui baixar o seu áudio. Tente enviar novamente!")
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
            telegram_send_message(chat_id, "🎤 Não consegui entender o áudio com clareza. Pode falar um pouco mais perto ou mandar em texto?")
            return

        res = process_zeca_message(user["id"], transcribed, channel="telegram", sender_name=user.get("name"))
        reply_txt = f"🎤 _\"{transcribed}\"_\n\n" + (res.get("reply") or "")
        kb = _build_expense_inline_keyboard(res.get("action")) if res.get("intent") == "expense_committed" else None
        telegram_send_message(chat_id, reply_txt, reply_markup=kb)
        return

    # 2B. Foto de cupom fiscal, comprovante Pix ou boleto
    photos = msg.get("photo")
    if photos and isinstance(photos, list):
        best_photo = photos[-1]
        file_id = best_photo.get("file_id")
        telegram_api_call("sendChatAction", {"chat_id": chat_id, "action": "typing"})
        img_bytes = telegram_download_file(file_id)
        if not img_bytes:
            telegram_send_message(chat_id, "⚠️ Não consegui baixar a foto. Pode reenviar?")
            return

        data = _storage["load_data"](user["id"])
        cadernos = data.get("cadernos", [])
        default_person = cadernos[0].get("name", user.get("name", "Casa").split()[0]) if cadernos else "Casa"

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
                sender_name=user.get("name"),
                parsed_override=parsed,
            )
            kb = _build_expense_inline_keyboard(res.get("action")) if res.get("intent") == "expense_committed" else None
            telegram_send_message(chat_id, res.get("reply", "✅ Lançado pela foto!"), reply_markup=kb)
        else:
            if vision_res.get("needsGeminiKey"):
                telegram_send_message(
                    chat_id,
                    "📸 *Recebi sua foto!* Para leitura automática sem legenda, o servidor precisa da `GEMINI_API_KEY` gratuita ativa.\n\n"
                    "💡 *Dica imediata:* Mande a foto com uma legenda curta como _\"68,90 farmácia no crédito\"_ que eu lanço na hora!",
                )
            else:
                telegram_send_message(
                    chat_id,
                    "📸 Não consegui ler o valor com clareza nessa imagem. Mande novamente com uma legenda rápida, tipo: _\"45,90 mercado no pix\"_.",
                )
        return

    # 2C. Texto normal
    if text:
        res = process_zeca_message(user["id"], text, channel="telegram", sender_name=user.get("name"))
        kb = _build_expense_inline_keyboard(res.get("action")) if res.get("intent") == "expense_committed" else None
        telegram_send_message(chat_id, res.get("reply") or build_help_reply(), reply_markup=kb)


def _telegram_polling_loop():
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    if not token:
        return
    uname = get_telegram_bot_username(force_refresh=True)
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
