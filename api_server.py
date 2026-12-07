import asyncio
import random
import os
import uuid
import requests
from flask import Flask, request, jsonify
from flask_cors import CORS
from database import init_db, get_balance, get_bonus_balance, update_balance, try_deduct_balance, log_tx

app = Flask(__name__)
CORS(app)

# --- ФИКС ДЛЯ PYTHON ---
try:
    loop = asyncio.get_running_loop()
except RuntimeError:
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)

def run_async(coro):
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()

# ===================== XROCKET =====================
# Твой токен (только в этом серверном файле)
XROCKET_TOKEN = os.getenv("XROCKET_TOKEN") or "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJhcHBJZCI6IjMwNzM2MiIsImp0aSI6ImFwcDozMDczNjI6MDMxZTFiN2ItMjhiOC00ZDAyLTg4NDQtMGQ3ZWIzZGFkYWRmIiwiaWF0IjoxNzk1NjMzNzM5fQ.HSvP8dN1YgG1CBphht2w1f7co0J-PlEvvxn2nQ_MLWA"
XROCKET_BASE = "https://pay.api.xrocket.exchange/api/v1"

# Запасной (legacy) вариант, если новый API не примет токен
XROCKET_LEGACY_BASE = "https://pay.xrocket.tg"

INVOICES = {}  # invoice_id -> {user_id, amount, paid}

def xrocket_headers_new():
    return {
        "Authorization": f"Bearer {XROCKET_TOKEN}",
        "Content-Type": "application/json",
        "Accept": "application/json",
    }

def xrocket_headers_legacy():
    return {
        "Rocket-Pay-Key": XROCKET_TOKEN,
        "Content-Type": "application/json",
        "Accept": "application/json",
    }

def create_xrocket_invoice(user_id, amount):
    client_id = f"bread_{user_id}_{uuid.uuid4().hex[:10]}"
    payload_new = {
        "priceAmount": str(round(float(amount), 6)),
        "priceCurrency": "USDT",
        "payoutCurrency": "USDT",
        "numPayments": 1,
        "clientInvoiceId": client_id,
        "description": f"Bread Casino deposit {user_id}",
        "expiresIn": 3600000,
    }

    # 1) Пробуем новый API
    try:
        r = requests.post(
            f"{XROCKET_BASE}/invoices",
            headers=xrocket_headers_new(),
            json=payload_new,
            timeout=20,
        )
        data = r.json()
        if r.status_code < 400:
            inv = data.get("data") or data
            invoice_id = str(inv.get("id") or inv.get("invoiceId") or client_id)
            pay_url = (
                inv.get("link")
                or inv.get("url")
                or inv.get("payUrl")
                or inv.get("paymentUrl")
                or inv.get("shareUrl")
                or inv.get("invoiceUrl")
            )
            if pay_url:
                return invoice_id, pay_url, data
    except Exception:
        pass

    # 2) Пробуем Legacy API
    payload_legacy = {
        "amount": float(amount),
        "currency": "USDT",
        "description": f"Bread Casino deposit {user_id}",
        "numPayments": 1,
        "expiredIn": 3600,
    }
    r = requests.post(
        f"{XROCKET_LEGACY_BASE}/tg-invoices",
        headers=xrocket_headers_legacy(),
        json=payload_legacy,
        timeout=20,
    )
    data = r.json()
    if r.status_code >= 400:
        raise Exception(data.get("message") or data.get("error") or str(data))

    inv = data.get("data") or data
    invoice_id = str(inv.get("id") or inv.get("invoiceId") or client_id)
    pay_url = (
        inv.get("link")
        or inv.get("url")
        or inv.get("payUrl")
        or inv.get("botInvoiceUrl")
        or inv.get("shareUrl")
    )
    if not pay_url:
        raise Exception(f"No pay_url in response: {data}")
    return invoice_id, pay_url, data

def check_xrocket_paid(invoice_id):
    # Новый API
    try:
        r = requests.get(
            f"{XROCKET_BASE}/invoices/{invoice_id}",
            headers=xrocket_headers_new(),
            timeout=15,
        )
        if r.status_code < 400:
            data = r.json()
            inv = data.get("data") or data
            status = str(inv.get("status") or inv.get("state") or "").lower()
            if status in ("paid", "completed", "success", "done"):
                return True
            if inv.get("paid") is True:
                return True
            payments = inv.get("payments") or []
            if isinstance(payments, list) and len(payments) > 0:
                return True
    except Exception:
        pass

    # Legacy
    try:
        r = requests.get(
            f"{XROCKET_LEGACY_BASE}/tg-invoices/{invoice_id}",
            headers=xrocket_headers_legacy(),
            timeout=15,
        )
        if r.status_code < 400:
            data = r.json()
            inv = data.get("data") or data
            status = str(inv.get("status") or inv.get("state") or "").lower()
            if status in ("paid", "completed", "success", "done", "active") and inv.get("payments"):
                return True
            if inv.get("paid") is True:
                return True
            payments = inv.get("payments") or []
            if isinstance(payments, list) and len(payments) > 0:
                return True
    except Exception:
        pass

    return False

# ===================== ROUTES =====================

@app.route("/")
def index():
    return "BREAD CASINO API is running!"

@app.route("/api/balance", methods=["GET", "POST"])
def get_user_balance():
    if request.method == "GET":
        user_id = request.args.get("user_id")
    else:
        data = request.json or {}
        user_id = data.get("user_id") or request.args.get("user_id")

    if not user_id:
        return jsonify({"error": "No user ID"}), 400

    run_async(init_db())
    balance = run_async(get_balance(user_id))
    try:
        bonus = run_async(get_bonus_balance(user_id))
    except Exception:
        bonus = 0.0

    return jsonify({
        "balance": balance,
        "real": balance,
        "bonus": bonus,
    })

@app.route("/api/topup", methods=["GET", "POST"])
@app.route("/api/deposit", methods=["GET", "POST"])
def create_deposit():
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
        invoice_id, pay_url, raw = create_xrocket_invoice(user_id, amount)
        INVOICES[str(invoice_id)] = {
            "user_id": str(user_id),
            "amount": float(amount),
            "paid": False,
        }
        return jsonify({
            "success": True,
            "pay_url": pay_url,
            "invoice_id": str(invoice_id),
            "amount": amount,
        })
    except Exception as e:
        return jsonify({"error": str(e)}), 500

@app.route("/api/check_payment/<invoice_id>", methods=["GET", "POST"])
def check_payment(invoice_id):
    inv = INVOICES.get(str(invoice_id))
    if not inv:
        # всё равно проверим в XRocket, но без user_id зачислить не сможем
        paid = check_xrocket_paid(invoice_id)
        return jsonify({"paid": paid, "note": "invoice not in memory"})

    if inv.get("paid"):
        return jsonify({"paid": True})

    paid = check_xrocket_paid(invoice_id)
    if paid:
        user_id = inv["user_id"]
        amount = float(inv["amount"])
        inv["paid"] = True
        try:
            run_async(update_balance(user_id, amount))
            try:
                run_async(log_tx(user_id, "deposit", amount, "xrocket"))
            except Exception:
                pass
        except Exception as e:
            return jsonify({"paid": True, "error_credit": str(e)}), 500
        return jsonify({"paid": True, "amount": amount})

    return jsonify({"paid": False})

@app.route("/api/withdraw", methods=["POST"])
def withdraw_funds():
    data = request.json or {}
    user_id = data.get("user_id")
    amount = float(data.get("amount", 0) or 0)

    if not user_id or amount < 3.0:
        return jsonify({"error": "Минимум для вывода 3 USDT"}), 400

    if not run_async(try_deduct_balance(user_id, amount)):
        return jsonify({"error": "Недостаточно средств"}), 400

    # Вывод через XRocket пока оставляем как заявку (деньги уже списаны).
    # Если нужен авто-вывод — добавим отдельно payout API.
    try:
        run_async(log_tx(user_id, "withdraw", -amount, "web_xrocket"))
    except Exception:
        pass

    return jsonify({
        "success": True,
        "balance": run_async(get_balance(user_id)),
        "note": "Заявка на вывод принята",
    })

@app.route("/api/play", methods=["POST"])
def play_plinko():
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

    win_amount = bet * mult
    if win_amount > 0:
        run_async(update_balance(user_id, win_amount))
        try:
            run_async(log_tx(user_id, "win", win_amount, "web_plinko"))
        except Exception:
            pass

    return jsonify({
        "success": True,
        "mult": mult,
        "win": win_amount,
        "balance": run_async(get_balance(user_id)),
    })

@app.route("/api/crash/start", methods=["POST"])
def crash_start():
    data = request.json or {}
    user_id = data.get("user_id")
    bet = float(data.get("bet", 0.1) or 0.1)

    if not run_async(try_deduct_balance(user_id, bet)):
        return jsonify({"error": "Недостаточно средств"}), 400

    r = random.random() * 100
    if r < 50:
        crash_point = round(random.uniform(1.0, 1.5), 2)
    elif r < 80:
        crash_point = round(random.uniform(1.5, 2.5), 2)
    elif r < 95:
        crash_point = round(random.uniform(2.5, 5.0), 2)
    else:
        crash_point = round(random.uniform(5.0, 10.0), 2)

    return jsonify({"success": True, "crash_point": crash_point})

@app.route("/api/crash/cashout", methods=["POST"])
def crash_cashout():
    data = request.json or {}
    user_id = data.get("user_id")
    bet = float(data.get("bet", 0.1) or 0.1)
    multiplier = float(data.get("multiplier", 1.0) or 1.0)

    win_amount = bet * multiplier
    run_async(update_balance(user_id, win_amount))
    try:
        run_async(log_tx(user_id, "win", win_amount, "web_crash"))
    except Exception:
        pass

    return jsonify({"success": True, "balance": run_async(get_balance(user_id))})

@app.route("/api/slots", methods=["POST"])
def play_slots():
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
    scatter_count = 0

    for _ in range(3):
        row = []
        for _c in range(5):
            sym = random.choices(symbols, weights=weights, k=1)[0]
            row.append(sym)
            if sym == "⭐":
                scatter_count += 1
        grid.append(row)

    payouts = {
        "🍒": {3: 2, 4: 5, 5: 10},
        "🍋": {3: 3, 4: 8, 5: 15},
        "🍇": {3: 5, 4: 12, 5: 25},
        "🔔": {3: 10, 4: 25, 5: 50},
        "💎": {3: 20, 4: 50, 5: 100},
        "7️⃣": {3: 50, 4: 150, 5: 500},
    }

    total_win = 0.0
    freespins_won = 0

    for r in range(min(lines_count, 3)):
        first_sym = grid[r][0]
        if first_sym == "⭐":
            continue
        count = 1
        for c in range(1, 5):
            if grid[r][c] == first_sym:
                count += 1
            else:
                break
        if count >= 3:
            mult = payouts.get(first_sym, {}).get(count, 0)
            if mult > 0:
                total_win += bet_line * mult

    if scatter_count >= 3:
        freespins_won = 10
    if is_freespin and total_win > 0:
        total_win *= 2

    if total_win > 0:
        run_async(update_balance(user_id, total_win))
        try:
            run_async(log_tx(user_id, "win", total_win, "web_slots"))
        except Exception:
            pass

    return jsonify({
        "success": True,
        "grid": grid,
        "win": total_win,
        "freespins_won": freespins_won,
        "balance": run_async(get_balance(user_id)),
    })

@app.route("/api/wheel/spin", methods=["POST"])
def wheel_spin():
    data = request.json or {}
    user_id = data.get("user_id") or request.args.get("user_id")

    if not user_id:
        return jsonify({"error": "No user ID"}), 400

    segments_indices = [0, 1, 2, 3, 4, 5, 6, 7]
    weights = [30, 25, 20, 15, 5, 3, 1, 1]
    win_index = random.choices(segments_indices, weights=weights, k=1)[0]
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

if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    app.run(host="0.0.0.0", port=port)