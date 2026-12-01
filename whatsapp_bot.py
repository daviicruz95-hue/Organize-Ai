import json
import re
import os
from datetime import datetime

TEXT_NUMBERS = {
    "um": 1, "uma": 1, "dois": 2, "duas": 2, "tres": 3, "três": 3, "quatro": 4,
    "cinco": 5, "seis": 6, "sete": 7, "oito": 8, "nove": 9, "dez": 10,
    "quinze": 15, "vinte": 20, "trinta": 30, "quarenta": 40, "cinquenta": 50,
    "sessenta": 60, "setenta": 70, "oitenta": 80, "noventa": 90, "cem": 100
}

MONTHS_PT = {
    "janeiro": 1, "jan": 1,
    "fevereiro": 2, "fev": 2,
    "marco": 3, "março": 3, "mar": 3,
    "abril": 4, "abr": 4,
    "maio": 5, "mai": 5,
    "junho": 6, "jun": 6,
    "julho": 7, "jul": 7,
    "agosto": 8, "ago": 8,
    "setembro": 9, "set": 9,
    "outubro": 10, "out": 10,
    "novembro": 11, "nov": 11,
    "dezembro": 12, "dez": 12
}

MONTH_NAMES_PT = [
    "", "Janeiro", "Fevereiro", "Março", "Abril", "Maio", "Junho",
    "Julho", "Agosto", "Setembro", "Outubro", "Novembro", "Dezembro"
]

class WhatsAppFinancialBot:
    def __init__(self, api_key=None):
        self.api_key = api_key or os.environ.get("GEMINI_API_KEY")

    def parse_message(self, text, sender_phone="", sender_name="", ref_month_id="2026-11", default_person="Casa", available_cadernos=None):
        text_lower = text.lower()

        # Parse reference year and month (default to active month)
        try:
            ref_parts = (ref_month_id or datetime.now().strftime("%Y-%m")).split("-")
            ref_year = int(ref_parts[0])
            ref_month = int(ref_parts[1])
        except Exception:
            ref_year = datetime.now().year
            ref_month = datetime.now().month

        # 1. Detect person / target caderno dynamically
        person = default_person or "Casa"
        matched_caderno_id = None
        explicit_caderno = False

        if available_cadernos and isinstance(available_cadernos, list):
            for cad in available_cadernos:
                c_name = (cad.get("name") or "").strip()
                c_short = re.sub(r'\b(caderno|de|do|da)\b', '', c_name, flags=re.IGNORECASE).strip()
                if c_name and len(c_name) >= 2 and re.search(rf'\b{re.escape(c_name.lower())}\b', text_lower):
                    person = c_name
                    matched_caderno_id = cad.get("id")
                    explicit_caderno = True
                    break
                if c_short and len(c_short) >= 2 and re.search(rf'\b{re.escape(c_short.lower())}\b', text_lower):
                    person = c_name
                    matched_caderno_id = cad.get("id")
                    explicit_caderno = True
                    break

        if not matched_caderno_id:
            if re.search(r'\b(nat|nati|nath|nathalie|esposa|mulher)\b', text_lower):
                person = "Nathalie"
                explicit_caderno = True
            elif re.search(r'\b(davi|marido)\b', text_lower):
                person = "Davi"
                explicit_caderno = True
            elif sender_name:
                if "nat" in sender_name.lower():
                    person = default_person if (default_person and "nat" in default_person.lower()) else "Nathalie"
                elif "davi" in sender_name.lower():
                    person = default_person if (default_person and "davi" in default_person.lower()) else "Davi"
                else:
                    person = default_person or sender_name.split()[0]

        # 2. Extract numeric amount
        amount = 0.0

        # Spoken format like "16 e 40", "16 reais e 50 centavos"
        spoken_match = re.search(r'\b(\d+)\s*(?:reais)?\s+e\s+(\d{1,2})\b', text_lower)
        if spoken_match:
            try:
                r = int(spoken_match.group(1))
                c_str = spoken_match.group(2)
                c = int(c_str) if len(c_str) == 2 else int(c_str) * 10
                amount = float(f"{r}.{c:02d}")
            except Exception:
                pass

        # Installment format like "3x de 50", "3x de 50,00", "2 vezes de 45"
        if amount == 0.0:
            inst_amount_match = re.search(r'\b\d{1,2}\s*(?:x|vezes)\s+de\s+(?:r\$\s*)?(\d+(?:[.,]\d{1,2})?)', text_lower)
            if inst_amount_match:
                try:
                    candidate = float(inst_amount_match.group(1).replace(',', '.'))
                    if candidate > 0:
                        amount = candidate
                except ValueError:
                    pass

        if amount == 0.0:
            # Check text numbers (e.g. "quatro reais")
            for word, val in TEXT_NUMBERS.items():
                if re.search(rf'\b{word}\s*(?:reais|real)?\b', text_lower):
                    amount = float(val)
                    break

        if amount == 0.0:
            # Check numeric digits (e.g. "4 reais", "R$ 4,50", "68,79", "45.00")
            amount_match = re.search(r'(?:r\$\s*|reais\s*|\b)?(\d+(?:[.,]\d{1,2})?)\s*(?:reais|real|\b)?', text_lower)
            if amount_match:
                try:
                    candidate = float(amount_match.group(1).replace(',', '.'))
                    if candidate > 0:
                        amount = candidate
                except ValueError:
                    pass

        # 3. Detect payment method (Pix, Débito, Crédito, Fixa/Boleto)
        is_pix = bool(re.search(r'\b(pix|chave|qr|qrcode)\b', text_lower))
        is_debit = bool(re.search(r'\b(debito|débito|devido|deb|maquininha)\b', text_lower))
        is_card = bool(re.search(r'\b(credito|crédito|cartao|cartão|fatura|parcela|parcelado)\b', text_lower))
        is_fixed = bool(re.search(r'\b(boleto|fixa|fixo|recorrente|mensal|aluguel|condominio|condomínio|internet|copasa|enel|cemig|celesc|conta\s+de\s+luz|conta\s+de\s+agua|plano)\b', text_lower))

        if is_pix:
            pay_type = "pix"
        elif is_debit:
            pay_type = "debit"
        elif is_card:
            pay_type = "card"
        elif is_fixed:
            pay_type = "fixed"
        else:
            pay_type = "debit"

        # 4. Detect Installments (e.g. "em 3x", "3 parcelas", "2x")
        total_installments = 1
        is_explicit_per_inst = bool(re.search(r'\b\d{1,2}\s*(?:x|vezes|parcelas?)\s+de\s+|\bparcelas?\s+de\s+', text_lower))
        inst_match = re.search(r'\b(?:em\s+)?(\d{1,2})\s*x\b|\b(?:em\s+)?(\d{1,2})\s+parcelas?\b|\b(?:em\s+)?(\d{1,2})\s+vezes\b', text_lower)
        if inst_match:
            try:
                g = inst_match.group(1) or inst_match.group(2) or inst_match.group(3)
                if g and int(g) > 1:
                    total_installments = min(48, int(g))
                    pay_type = "card" # Installments imply credit card
            except Exception:
                pass

        # Se informou valor total (ex: "notebook 4000 em 4x") em vez de "4x de 100", divide pela qtd de parcelas
        total_purchase_amount = amount
        if total_installments > 1 and not is_explicit_per_inst and amount > 0:
            total_purchase_amount = round(amount, 2)
            amount = round(amount / total_installments, 2)
        elif total_installments > 1 and amount > 0:
            total_purchase_amount = round(amount * total_installments, 2)

        # 5. Detect Target Month / Invoice Month
        # If user specifies: "para a fatura de dezembro", "fatura de dezembro", "para dezembro", "mês que vem", etc.
        target_month_id = None
        target_month_name = None
        target_year = ref_year

        is_next_month = bool(re.search(r'\b(?:fatura\s+(?:do\s+)?m[eê]s\s+que\s+vem|m[eê]s\s+que\s+vem|pr[oó]ximo\s+m[eê]s|pr[oó]xima\s+fatura)\b', text_lower))
        if is_next_month:
            if ref_month == 12:
                t_m = 1
                t_y = ref_year + 1
            else:
                t_m = ref_month + 1
                t_y = ref_year
            target_month_id = f"{t_y}-{t_m:02d}"
            target_month_name = MONTH_NAMES_PT[t_m]
            target_year = t_y
        else:
            # Check explicit month names
            for m_key, m_num in MONTHS_PT.items():
                pattern = rf'\b(?:para\s+(?:a\s+)?fatura\s+(?:de\s+)?|pra\s+fatura\s+(?:de\s+)?|fatura\s+(?:de\s+)?|pro\s+m[eê]s\s+(?:de\s+)?|no\s+m[eê]s\s+(?:de\s+)?|para\s+|pra\s+|em\s+)?{m_key}\b'
                if re.search(pattern, text_lower):
                    # Make sure it is tied to financial context or invoice
                    if any(k in text_lower for k in ['fatura', 'para', 'pra', 'mês', 'mes', 'em', 'crédito', 'credito', 'cartão', 'cartao', 'fatura']):
                        y_match = re.search(rf'\b{m_key}\s+(?:de\s+)?(\d{{4}})\b', text_lower)
                        if y_match:
                            t_y = int(y_match.group(1))
                        else:
                            t_y = ref_year + 1 if m_num < ref_month else ref_year
                        target_month_id = f"{t_y}-{m_num:02d}"
                        target_month_name = MONTH_NAMES_PT[m_num]
                        target_year = t_y
                        break

        # 6. Detect Category
        if any(w in text_lower for w in ["igreja", "churrasco da igreja", "dizimo", "dízimo", "oferta", "doacao", "doação"]):
            category = "Dízimo / Doações"
        elif any(w in text_lower for w in ["uber", "99", "corrida", "gasolina", "combustivel", "combustível", "estacionamento", "estapar", "moto", "posto", "pedagio", "pedágio"]):
            category = "Transporte"
        elif any(w in text_lower for w in ["agua", "água", "almoco", "almoço", "jantar", "comida", "mercado", "lanche", "padaria", "cafe", "café", "cerveja", "ifood", "pizza", "restaurante", "chocolate", "doce", "bombom", "sorvete", "açai", "açaí", "sushi", "hamburguer", "hambúrguer", "supermercado", "hortifruti", "açougue", "acougue"]):
            category = "Alimentação"
        elif any(w in text_lower for w in ["farmacia", "farmácia", "remedio", "remédio", "dentista", "medico", "médico", "academia", "psicologo", "psicólogo", "exame", "consulta", "hospital", "otica", "ótica"]):
            category = "Saúde & Bem-Estar"
        elif any(w in text_lower for w in ["luz", "agua copasa", "copasa", "condominio", "condomínio", "aluguel", "internet", "claro", "vivo", "tim", "iptu", "lixo"]):
            category = "Habitação"
        elif any(w in text_lower for w in ["cinema", "praia", "passeio", "futebol", "jogo", "show", "viagem", "hotel", "lazer"]):
            category = "Lazer"
        else:
            category = "Variável"

        # 7. Clean description (Extract exact item/place without fillers)
        cleaned = text
        patterns = [
            r'\b(?:fala\s+)?(?:z[eé]ca|zeck|zac|jack)\b',
            r'\b(?:caderno\s+(?:do\s+|da\s+)?(?:davi|nati|nathalie)|caderno)\b',
            r'\b(?:comprei|paguei|gastei|mandei|peguei|compra|compras|despesa|gasto|lan[cç]a|registra|anota|coloca|botei|bota|anote)\s*(?:um|uma|o|a|os|as)?\b',
            r'\b(?:para\s+(?:a\s+)?fatura\s+(?:de\s+)?|pra\s+fatura\s+(?:de\s+)?|fatura\s+(?:de\s+)?|fatura\s+(?:do\s+)?m[eê]s\s+que\s+vem|m[eê]s\s+que\s+vem|pr[oó]ximo\s+m[eê]s|pr[oó]xima\s+fatura|fatura)\b',
            r'\b(?:pro\s+m[eê]s\s+(?:de\s+)?|no\s+m[eê]s\s+(?:de\s+)?)\b',
            r'\b(?:janeiro|fevereiro|mar[cç]o|abril|maio|junho|julho|agosto|setembro|outubro|novembro|dezembro)(?:\s+(?:de\s+)?\d{4})?\b',
            r'\b(?:foi\s+)?(?:no|na|de|em|pelo|pela|via)\s+(?:d[eé]bito|devido|pix|cr[eé]dito|cart[aã]o)\b',
            r'\b(?:no\s+)?(?:d[eé]bito|devido|pix|cr[eé]dito|cart[aã]o)\b',
            r'\b(?:à\s+vista|a\s+vista|parcelado|parcela|parcelas)\b',
            r'\b(?:em\s+\d+x|\d+x)\b',
            r'\b(?:foi|deu|custou|por)\b',
            r'\b(?:aqui|a[ií]|tamb[eé]m|por\s+favor|pra\s+mim)\b',
            r'\b(?:reais|real|r\$)\b',
            r'\b\d+(?:[.,]\d+)?\b',
            r'\b\d+\s+e\s+\d+\b'
        ]
        for p in patterns:
            cleaned = re.sub(p, ' ', cleaned, flags=re.IGNORECASE)

        cleaned = re.sub(r'[,.\-–—:;!?]+', ' ', cleaned).strip()
        for _ in range(3):
            cleaned = re.sub(r'^\s*(?:um|uma|o|a|os|as|de|do|da|dos|das|e|na|no|em|pra|para)\s+', '', cleaned, flags=re.IGNORECASE)
            cleaned = re.sub(r'\s+(?:um|uma|o|a|os|as|de|do|da|dos|das|e|na|no|em|pra|para)\s*$', '', cleaned, flags=re.IGNORECASE)
        cleaned = re.sub(r'\s+', ' ', cleaned).strip()

        # Format and capitalize nicely
        if cleaned and len(cleaned) >= 2:
            words = cleaned.split()
            cap_words = []
            for i, w in enumerate(words):
                if i > 0 and w.lower() in ['de', 'do', 'da', 'dos', 'das', 'e', 'em', 'no', 'na', 'nos', 'nas']:
                    cap_words.append(w.lower())
                else:
                    cap_words.append(w.capitalize())
            cleaned = ' '.join(cap_words)
        else:
            cleaned = f"Gasto {category}"

        return {
            "valid": amount > 0.0,
            "description": cleaned,
            "amount": round(amount, 2),
            "totalPurchaseAmount": round(total_purchase_amount, 2),
            "category": category,
            "type": pay_type,
            "person": person,
            "cadernoId": matched_caderno_id,
            "explicitCaderno": explicit_caderno,
            "status": "paid" if pay_type in ["pix", "debit", "variable"] else "pending",
            "dueDate": datetime.now().strftime("%d/%m"),
            "target_month_id": target_month_id,
            "target_month_name": target_month_name,
            "target_year": target_year,
            "totalInstallments": total_installments,
            "currentInstallment": 1,
            "installments": f"1/{total_installments}" if total_installments > 1 else "À vista"
        }

    def generate_reply(self, parsed, active_month_name="Novembro", current_balance=None):
        if not parsed or parsed.get("amount", 0) <= 0 or not parsed.get("valid", True):
            return None

        raw_person = str(parsed.get('person') or 'Casa')
        person_name = "Nati" if "nat" in raw_person.lower() else raw_person

        def fmt_brl(val):
            if val is None:
                return "0,00"
            try:
                return f"{float(val):,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")
            except Exception:
                return str(val)

        amt_str = fmt_brl(parsed['amount'])
        due_txt = parsed.get("dueDate") or datetime.now().strftime("%d/%m")

        if parsed["type"] == "pix":
            lines = [
                "*Lançado no Organize Aí*",
                "",
                f"• *Caderno:* {person_name}",
                f"• *Item:* {parsed['description']}",
                f"• *Valor:* R$ {amt_str}",
                f"• *Forma:* PIX (Pago em {due_txt})",
                f"• *Categoria:* {parsed['category']}",
            ]
            if current_balance is not None:
                lines.append(f"• *Saldo em conta:* R$ {fmt_brl(current_balance)}")
            return "\n".join(lines)
        elif parsed["type"] == "debit":
            lines = [
                "*Lançado no Organize Aí*",
                "",
                f"• *Caderno:* {person_name}",
                f"• *Item:* {parsed['description']}",
                f"• *Valor:* R$ {amt_str}",
                f"• *Forma:* Débito (Pago em {due_txt})",
                f"• *Categoria:* {parsed['category']}",
            ]
            if current_balance is not None:
                lines.append(f"• *Saldo em conta:* R$ {fmt_brl(current_balance)}")
            return "\n".join(lines)
        elif parsed["type"] == "fixed":
            lines = [
                "*Lançado no Organize Aí*",
                "",
                f"• *Caderno:* {person_name}",
                f"• *Item:* {parsed['description']}",
                f"• *Valor:* R$ {amt_str}",
                f"• *Forma:* Conta Fixa / Boleto (Venc. {due_txt})",
                f"• *Categoria:* {parsed['category']}",
            ]
            if current_balance is not None:
                lines.append(f"• *Saldo em conta:* R$ {fmt_brl(current_balance)}")
            return "\n".join(lines)
        else:
            inv_name = parsed.get("target_month_name") or active_month_name
            inv_year = parsed.get("target_year") or datetime.now().year
            inv_label = f"{inv_name}/{inv_year}"
            total_inst = int(parsed.get("totalInstallments", 1) or 1)
            inst_label = parsed.get("installments", "À vista")

            lines = [
                "*Lançado no Organize Aí*",
                "",
                f"• *Caderno:* {person_name}",
                f"• *Item:* {parsed['description']}",
            ]
            if total_inst > 1:
                tot_buy = fmt_brl(parsed.get("totalPurchaseAmount") or (float(parsed["amount"]) * total_inst))
                lines.append(f"• *Valor da parcela:* R$ {amt_str} ({total_inst}x — total R$ {tot_buy})")
                lines.append(f"• *Fatura inicial:* {inv_label} (parcelas futuras lançadas automaticamente)")
            else:
                lines.append(f"• *Valor:* R$ {amt_str}")
                lines.append(f"• *Fatura:* {inv_label}")
            lines.append("• *Forma:* Cartão de Crédito")
            lines.append(f"• *Categoria:* {parsed['category']}")
            lines.append(f"• *Parcelamento:* {inst_label}")
            return "\n".join(lines)

if __name__ == "__main__":
    bot = WhatsAppFinancialBot()
    test_cases = [
        "Zeca, quatro reais na água no Pix",
        "Mandei 50 no Pix pro churrasco da igreja",
        "Almoço na rua 45 no débito",
        "Farmácia 38.90 no cartão",
        "compra no crédito para a fatura de dezembro 68,79 na farmácia",
        "farmácia 68,79 no crédito para dezembro",
        "compra no crédito em 3x de 50 no mercado para a fatura de janeiro"
    ]
    print("--- TESTES DE PROCESSAMENTO DO ROBÔ ---")
    for tc in test_cases:
        res = bot.parse_message(tc, sender_name="Davi")
        print("\nInput:", tc)
        print("Reply:\n" + bot.generate_reply(res))
