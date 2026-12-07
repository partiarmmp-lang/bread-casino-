import asyncio
import random
import os
import uuid
import time
import requests
from flask import Flask, request, jsonify
from flask_cors import CORS

from database import (
    init_db,
    get_balance,
    get_bonus_balance,
    update_balance,
    try_deduct_balance,
    log_tx,
)

app = Flask(__name__)
CORS(app)

try:
    asyncio.get_running_loop()
except RuntimeError:
    asyncio.set_event_loop(asyncio.new_event_loop())

def run_async(coro):
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()

# ===================== XROCKET =====================
XROCKET_TOKEN = os.getenv("XROCKET_TOKEN") or "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJhcHBJZCI6IjMwNzM2MiIsImp0aSI6ImFwcDozMDczNjI6MDMxZTFiN2ItMjhiOC00ZDAyLTg4NDQtMGQ3ZWIzZGFkYWRmIiwiaWF0IjoxNzk1NjMzNzM5fQ.HSvP8dN1YgG1CBphht2w1f7co0J-PlEvvxn2nQ_MLWA"

# Хранилище счетов (в памяти; после рестарта Render пропадёт — это нормально для старта)
INVOICES = {}

def _extract_pay_url(obj):
    if not isinstance(obj, dict):
        return None
    for key in ("link", "url", "payUrl", "paymentUrl", "shareUrl", "invoiceUrl", "botInvoiceUrl"):
        val = obj.get(key)
        if isinstance(val, str) and val.startswith("http"):
            return val
    for v in obj.values():
        if isinstance(v, dict):
            found = _extract_pay_url(v)
            if found:
                return found
        if isinstance(v, list):
            for item in v:
                if isinstance(item, dict):
                    found = _extract_pay_url(item)
                    if found:
                        return found
    return None

def create_xrocket_invoice(user_id, amount):
    amount = round(float(amount), 6)
    client_id = f"bread_{user_id}_{uuid.uuid4().hex[:10]}"
    errors = []

    # --- Попытка 1: Legacy API (часто работает с токенами из бота) ---
    try:
        r = requests.post(
            "https://pay.xrocket.tg/tg-invoices",
            headers={
                "Rocket-Pay-Key": XROCKET_TOKEN,
                "Content-Type": "application/json",
                "Accept": "application/json",
            },
            json={
                "amount": amount,
                "currency": "USDT",
                "description": f"Bread Casino #{user_id}",
                "numPayments": 1,
                "expiredIn": 3600,
            },
            timeout=25,
        )
        data = r.json() if r.content else {}
        if r.status_code < 400:
            inv = data.get("data") or data
            invoice_id = str(inv.get("id") or inv.get("invoiceId") or client_id)
            pay_url = _extract_pay_url(inv) or _extract_pay_url(data)
            if pay_url:
                return invoice_id, pay_url
            errors.append(f"legacy no url: {data}")
        else:
            errors.append(f"legacy {r.status_code}: {data}")
    except Exception as e:
        errors.append(f"legacy exception: {e}")

    # --- Попытка 2: New Pay API ---
    try:
        r = requests.post(
            "https://pay.api.xrocket.exchange/api/v1/invoices",
            headers={
                "Authorization": f"Bearer {XROCKET_TOKEN}",
                "Content-Type": "application/json",
                "Accept": "application/json",
            },
            json={
                "priceAmount": str(amount),
                "priceCurrency": "USDT",
                "payoutCurrency": "USDT",
                "numPayments": 1,
                "clientInvoiceId": client_id,
                "description": f"Bread Casino #{user_id}",
                "expiresIn": 3600000,
            },
            timeout=25,
        )
        data = r.json() if r.content else {}
        if r.status_code < 400:
            inv = data.get("data") or data
            invoice_id = str(inv.get("id") or inv.get("invoiceId") or client_id)
            pay_url = _extract_pay_url(inv) or _extract_pay_url(data)
            if pay_url:
                return invoice_id, pay_url
            errors.append(f"new no url: {data}")
        else:
            errors.append(f"new {r.status_code}: {data}")
    except Exception as e:
        errors.append(f"new exception: {e}")

    raise Exception(" | ".join(errors)[:500])

def is_invoice_paid(invoice_id):
    # Legacy
    try:
        r = requests.get(
            f"https://pay.xrocket.tg/tg-invoices/{invoice_id}",
            headers={
                "Rocket-Pay-Key": XROCKET_TOKEN,
                "Accept": "application/json",
            },
            timeout=15,
        )
        if r.status_code < 400:
            data = r.json() if r.content else {}
            inv = data.get("data") or data
            status = str(inv.get("status") or inv.get("state") or "").lower()
            if inv.get("paid") is True:
                return True
            if status in ("paid", "completed", "success", "done"):
                return True
            payments = inv.get("payments") or []
            if isinstance(payments, list) and len(payments) > 0:
                return True
            # иногда paidAmount / totalPaid
            if float(inv.get("paidAmount") or inv.get("totalPaid") or 0) > 0:
                return True
    except Exception:
        pass

    # New
    try:
        r = requests.get(
            f"https://pay.api.xrocket.exchange/api/v1/invoices/{invoice_id}",
            headers={
                "Authorization": f"Bearer {XROCKET_TOKEN}",
                "Accept": "application/json",
            },
            timeout=15,
        )
        if r.status_code < 400:
            data = r.json() if r.content else {}
            inv = data.get("data") or data
            status = str(inv.get("status") or inv.get("state") or "").lower()
            if inv.get("paid") is True:
                return True
            if status in ("paid", "completed", "success", "done"):
                return True
            payments = inv.get("payments") or []
            if isinstance(payments, list) and len(payments) > 0:
                return True
    except Exception:
        pass

    return False

# ===================== ROUTES =====================

@app.route("/")
def root():
    return "BREAD CASINO API OK"

@app.route("/api/balance", methods=["GET", "POST", "OPTIONS"])
def api_balance():
    if request.method == "OPTIONS":
        return ("", 200)
    if request.method == "GET":
        user_id = request.args.get("user_id")
    else:
        data = request.json or {}
        user_id = data.get("user_id") or request.args.get("user_id")
    if not user_id:
        return jsonify({"error": "No user ID"}), 400
    try:
        run_async(init_db())
        bal = run_async(get_balance(user_id))
        try:
            bonus = run_async(get_bonus_balance(user_id))
        except Exception:
            bonus = 0.0
        return jsonify({"balance": bal, "real": bal, "bonus": bonus})
    except Exception as e:
        return jsonify({"error": str(e), "balance": 0, "real": 0, "bonus": 0}), 500

@app.route("/api/register", methods=["GET", "POST", "OPTIONS"])
def api_register():
    if request.method == "OPTIONS":
        return ("", 200)
    user_id = request.args.get("user_id")
    if request.is_json:
        user_id = (request.json or {}).get("user_id") or user_id
    if not user_id:
        return jsonify({"error": "No user ID"}), 400
    try:
        run_async(init_db())
        run_async(get_balance(user_id))  # создаст юзера если нет
        return jsonify({"success": True})
    except Exception as e:
        return jsonify({"success": False, "error": str(e)})

@app.route("/api/topup", methods=["GET", "POST", "OPTIONS"])
@app.route("/api/deposit", methods=["GET", "POST", "OPTIONS"])
def api_topup():
    if request.method == "OPTIONS":
        return ("", 200)

    if request.method == "GET":
        user_id = request.args.get("user_id")
        amount = float(request.args.get("amount", 1) or 1)
    else:
        data = request.json or {}
        user_id = data.get("user_id") or request.args.get("user_id")
        amount = float(data.get("amount", 1) or 1)

    if not user_id:
        return jsonify({"error": "No user ID"}), 400
    if amount < 0.05:
        return jsonify({"error": "Минимум 0.05 USDT"}), 400

    try:
        invoice_id, pay_url = create_xrocket_invoice(user_id, amount)
        INVOICES[str(invoice_id)] = {
            "user_id": str(user_id),
            "amount": float(amount),
            "paid": False,
            "created": time.time(),
        }
        return jsonify({
            "success": True,
            "pay_url": pay_url,
            "invoice_id": str(invoice_id),
            "amount": amount,
        })
    except Exception as e:
        return jsonify({"error": f"XRocket: {e}"}), 500

@app.route("/api/check_payment/<invoice_id>", methods=["GET", "POST", "OPTIONS"])
def api_check_payment(invoice_id):
    if request.method == "OPTIONS":
        return ("", 200)

    inv = INVOICES.get(str(invoice_id))
    if inv and inv.get("paid"):
        return jsonify({"paid": True, "amount": inv.get("amount")})

    paid = is_invoice_paid(invoice_id)
    if paid:
        if inv and not inv.get("paid"):
            inv["paid"] = True
            try:
                run_async(update_balance(inv["user_id"], float(inv["amount"])))
                try:
                    run_async(log_tx(inv["user_id"], "deposit", float(inv["amount"]), "xrocket"))
                except Exception:
                    pass
            except Exception as e:
                return jsonify({"paid": True, "error_credit": str(e)}), 500
            return jsonify({"paid": True, "amount": inv["amount"]})
        return jsonify({"paid": True, "note": "paid but local invoice missing"})
    return jsonify({"paid": False})

@app.route("/api/withdraw", methods=["POST", "OPTIONS"])
def api_withdraw():
    if request.method == "OPTIONS":
        return ("", 200)
    data = request.json or {}
    user_id = data.get("user_id")
    amount = float(data.get("amount", 0) or 0)
    if not user_id or amount < 3:
        return jsonify({"error": "Минимум 3 USDT"}), 400
    if not run_async(try_deduct_balance(user_id, amount)):
        return jsonify({"error": "Недостаточно средств"}), 400
    try:
        run_async(log_tx(user_id, "withdraw", -amount, "web"))
    except Exception:
        pass
    return jsonify({"success": True, "balance": run_async(get_balance(user_id))})

@app.route("/api/wheel/spin", methods=["POST", "OPTIONS"])
def api_wheel():
    if request.method == "OPTIONS":
        return ("", 200)
    data = request.json or {}
    user_id = data.get("user_id") or request.args.get("user_id")
    if not user_id:
        return jsonify({"error": "No user ID"}), 400

    weights = [30, 25, 20, 15, 5, 3, 1, 1]
    win_index = random.choices(list(range(8)), weights=weights, k=1)[0]
    payouts = [0.0, 0.01, 0.05, 0.10, 0.0, 0.50, 0.0, 1.00]
    win_amount = payouts[win_index]

    if win_amount > 0:
        run_async(update_balance(user_id, win_amount))
        try:
            run_async(log_tx(user_id, "win", win_amount, "web_wheel"))
        except Exception:
            pass

    return jsonify({
        "success": True,
        "win_segment": win_index,
        "win_amount": win_amount,
        "balance": run_async(get_balance(user_id)),
    })

@app.route("/api/play", methods=["POST", "OPTIONS"])
def api_plinko():
    if request.method == "OPTIONS":
        return ("", 200)
    data = request.json or {}
    user_id = data.get("user_id")
    bet = float(data.get("bet", 0.1) or 0.1)
    if not user_id:
        return jsonify({"error": "No user ID"}), 400
    if not run_async(try_deduct_balance(user_id, bet)):
        return jsonify({"error": "Недостаточно средств"}), 400
    r = random.random()
    if r < 0.60:
        mult = random.choice([0.2, 0.5])
    elif r < 0.85:
        mult = random.choice([1, 1.5])
    elif r < 0.95:
        mult = 3
    else:
        mult = 10
    win = bet * mult
    if win > 0:
        run_async(update_balance(user_id, win))
    return jsonify({"success": True, "mult": mult, "win": win, "balance": run_async(get_balance(user_id))})

@app.route("/api/crash/start", methods=["POST", "OPTIONS"])
def api_crash_start():
    if request.method == "OPTIONS":
        return ("", 200)
    data = request.json or {}
    user_id = data.get("user_id")
    bet = float(data.get("bet", 0.1) or 0.1)
    if not run_async(try_deduct_balance(user_id, bet)):
        return jsonify({"error": "Недостаточно средств"}), 400
    r = random.random() * 100
    if r < 50:
        cp = round(random.uniform(1.0, 1.5), 2)
    elif r < 80:
        cp = round(random.uniform(1.5, 2.5), 2)
    elif r < 95:
        cp = round(random.uniform(2.5, 5.0), 2)
    else:
        cp = round(random.uniform(5.0, 10.0), 2)
    return jsonify({"success": True, "crash_point": cp})

@app.route("/api/crash/cashout", methods=["POST", "OPTIONS"])
def api_crash_cashout():
    if request.method == "OPTIONS":
        return ("", 200)
    data = request.json or {}
    user_id = data.get("user_id")
    bet = float(data.get("bet", 0.1) or 0.1)
    mult = float(data.get("multiplier", 1) or 1)
    win = bet * mult
    run_async(update_balance(user_id, win))
    return jsonify({"success": True, "balance": run_async(get_balance(user_id))})

@app.route("/api/slots", methods=["POST", "OPTIONS"])
def api_slots():
    if request.method == "OPTIONS":
        return ("", 200)
    data = request.json or {}
    user_id = data.get("user_id")
    bet_total = float(data.get("bet", 0.01) or 0.01)
    bet_line = float(data.get("bet_line", 0.01) or 0.01)
    lines_count = int(data.get("lines", 1) or 1)
    is_freespin = data.get("is_freespin", False)
    if not user_id:
        return jsonify({"error": "No user ID"}), 400
    if not is_freespin:
        if not run_async(try_deduct_balance(user_id, bet_total)):
            return jsonify({"error": "Недостаточно средств"}), 400
    symbols = ["🍒", "🍋", "🍇", "🔔", "⭐", "💎", "7️⃣"]
    weights = [30, 25, 20, 12, 8, 4, 1]
    grid = []
    scatter = 0
    for _ in range(3):
        row = []
        for __ in range(5):
            s = random.choices(symbols, weights=weights, k=1)[0]
            row.append(s)
            if s == "⭐":
                scatter += 1
        grid.append(row)
    payouts = {
        "🍒": {3: 2, 4: 5, 5: 10},
        "🍋": {3: 3, 4: 8, 5: 15},
        "🍇": {3: 5, 4: 12, 5: 25},
        "🔔": {3: 10, 4: 25, 5: 50},
        "💎": {3: 20, 4: 50, 5: 100},
        "7️⃣": {3: 50, 4: 150, 5: 500},
    }
    total = 0.0
    for r in range(min(lines_count, 3)):
        first = grid[r][0]
        if first == "⭐":
            continue
        cnt = 1
        for c in range(1, 5):
            if grid[r][c] == first:
                cnt += 1
            else:
                break
        if cnt >= 3:
            total += bet_line * payouts.get(first, {}).get(cnt, 0)
    freespins = 10 if scatter >= 3 else 0
    if is_freespin and total > 0:
        total *= 2
    if total > 0:
        run_async(update_balance(user_id, total))
    return jsonify({
        "success": True,
        "grid": grid,
        "win": total,
        "freespins_won": freespins,
        "balance": run_async(get_balance(user_id)),
    })

if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    app.run(host="0.0.0.0", port=port)