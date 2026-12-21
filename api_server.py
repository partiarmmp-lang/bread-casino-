import asyncio
import random
import os
import uuid
import time
import json
import requests
from flask import Flask, request, jsonify
from flask_cors import CORS

from database import (
    init_db,
    get_balance,
    get_bonus_balance,
    update_balance,
    try_deduct_balance,
    log_tx,get_wheel_info, 
    mark_wheel_spin, 
    get_referral_count, 
    get_referral_earnings, 
    set_referrer_full,
    create_check, 
    claim_check, 
    create_promo, 
    activate_promo,
    try_deduct_balance, 
    add_ref_earning, 
    get_referrers_chain, 
    add_loss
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

# ===================== SETTINGS =====================
XROCKET_TOKEN = os.getenv("XROCKET_TOKEN") or "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJhcHBJZCI6IjMwNzM2MiIsImp0aSI6ImFwcDozMDczNjI6MDMxZTFiN2ItMjhiOC00ZDAyLTg4NDQtMGQ3ZWIzZGFkYWRmIiwiaWF0IjoxNzk1NjMzNzM5fQ.HSvP8dN1YgG1CBphht2w1f7co0J-PlEvvxn2nQ_MLWA"

# Твои адреса
USDT_ADDRESS = "0xe5AaBd63271Eb0C6Ce5ef0Ade81d31459B1Fc307"  # Trust USDT (EVM)
USDT_NETWORK = "ERC20"  # если у тебя BEP20 — поменяй на BEP20
TON_ADDRESS = "UQATeZAQnmfcGoDFTtXJVY_KcVt2rME9ebYV2vU4mxZ8_uYO"  # TON / gram

ADMIN_SECRET = os.getenv("ADMIN_SECRET") or "bread_admin_change_me_123"
BOT_TOKEN = os.getenv("BOT_TOKEN") or ""  # токен бота для уведомлений тебе
ADMIN_CHAT_ID = os.getenv("ADMIN_CHAT_ID") or ""  # твой telegram id для алертов

INVOICE_FILE = "/tmp/bread_invoices.json"
MANUAL_FILE = "/tmp/bread_manual_deposits.json"
CLAIMS_FILE = "/tmp/bread_claims.json"

def load_json(path):
    try:
        if os.path.exists(path):
            with open(path, "r") as f:
                return json.load(f)
    except Exception:
        pass
    return {}

def save_json(path, data):
    try:
        with open(path, "w") as f:
            json.dump(data, f)
    except Exception:
        pass

INVOICES = load_json(INVOICE_FILE)
MANUAL = load_json(MANUAL_FILE)
CLAIMS = load_json(CLAIMS_FILE)

def notify_admin(text):
    if not BOT_TOKEN or not ADMIN_CHAT_ID:
        return
    try:
        requests.post(
            f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage",
            json={"chat_id": ADMIN_CHAT_ID, "text": text[:3500]},
            timeout=10,
        )
    except Exception:
        pass

def get_ton_usdt_rate():
    try:
        r = requests.get(
            "https://api.coingecko.com/api/v3/simple/price?ids=the-open-network&vs_currencies=usd",
            timeout=10,
        )
        return float(r.json()["the-open-network"]["usd"])
    except Exception:
        return 5.0  # запасной курс, если API недоступен

def credit_user(user_id, amount, meta="deposit"):
    run_async(init_db())
    run_async(update_balance(user_id, float(amount)))
    try:
        run_async(log_tx(user_id, "deposit", float(amount), meta))
    except Exception:
        pass

def _extract_pay_url(obj):
    if not isinstance(obj, dict):
        return None
    for key in (
        "link", "url", "payUrl", "paymentUrl", "shareUrl",
        "invoiceUrl", "botInvoiceUrl", "webLink", "miniAppLink",
        "paymentLink", "tgLink",
    ):
        val = obj.get(key)
        if isinstance(val, str) and val.startswith("http"):
            return val
    links = obj.get("links")
    if isinstance(links, dict):
        for val in links.values():
            if isinstance(val, str) and val.startswith("http"):
                return val
            if isinstance(val, dict):
                found = _extract_pay_url(val)
                if found:
                    return found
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
                if isinstance(item, str) and item.startswith("http"):
                    return item
    return None

def create_xrocket_invoice(user_id, amount):
    amount = round(float(amount), 6)
    client_id = f"bread_{user_id}_{uuid.uuid4().hex[:10]}"
    errors = []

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
                "payload": str(user_id),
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
            errors.append(f"legacy no url: {str(data)[:160]}")
        else:
            errors.append(f"legacy {r.status_code}: {str(data)[:160]}")
    except Exception as e:
        errors.append(f"legacy: {e}")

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
            if not pay_url:
                links = inv.get("links") if isinstance(inv, dict) else None
                if isinstance(links, dict):
                    for v in links.values():
                        if isinstance(v, str) and v.startswith("http"):
                            pay_url = v
                            break
            if not pay_url and invoice_id:
                pay_url = "https://t.me/xrocket?start=inv_" + str(invoice_id)
            if pay_url:
                return invoice_id, pay_url
            errors.append("new no url: " + str(data)[:200])
        else:
            errors.append(f"new {r.status_code}: {str(data)[:160]}")
    except Exception as e:
        errors.append(f"new: {e}")

    raise Exception(" | ".join(errors)[:500])

def check_invoice_status(invoice_id):
    try:
        r = requests.get(
            "https://pay.xrocket.tg/tg-invoices/" + str(invoice_id),
            headers={"Rocket-Pay-Key": XROCKET_TOKEN, "Accept": "application/json"},
            timeout=12,
        )
        if r.status_code < 400:
            data = r.json() if r.content else {}
            inv = data.get("data") or data
            status = str(inv.get("status") or inv.get("state") or "").lower()
            payments = inv.get("payments") or []
            paid_amount = float(inv.get("paidAmount") or inv.get("totalPaid") or 0)
            paid = inv.get("paid") is True or status in ("paid", "completed", "success", "done")
            if isinstance(payments, list) and len(payments) > 0:
                paid = True
            if paid_amount > 0:
                paid = True
            return paid, "legacy status=" + status
    except Exception:
        pass
    try:
        r = requests.get(
            "https://pay.api.xrocket.exchange/api/v1/invoices/" + str(invoice_id),
            headers={
                "Authorization": "Bearer " + str(XROCKET_TOKEN),
                "Accept": "application/json",
            },
            timeout=12,
        )
        if r.status_code < 400:
            data = r.json() if r.content else {}
            inv = data.get("data") or data
            status = str(inv.get("status") or inv.get("state") or "").lower()
            payments = inv.get("payments") or []
            paid = inv.get("paid") is True or status in ("paid", "completed", "success", "done")
            if isinstance(payments, list) and len(payments) > 0:
                paid = True
            return paid, "new status=" + status
    except Exception as e:
        return False, str(e)
    return False, "not paid"

# ===================== ROUTES =====================

@app.route("/")
def root():
    return "BREAD CASINO API OK"

@app.route("/api/balance", methods=["GET", "POST", "OPTIONS"])
def api_balance():
    if request.method == "OPTIONS":
        return ("", 200)
    user_id = request.args.get("user_id")
    if request.method == "POST":
        data = request.json or {}
        user_id = data.get("user_id") or user_id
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
        run_async(get_balance(user_id))
        return jsonify({"success": True})
    except Exception as e:
        return jsonify({"success": False, "error": str(e)})

@app.route("/api/deposit_info", methods=["GET", "OPTIONS"])
def deposit_info():
    if request.method == "OPTIONS":
        return ("", 200)
    rate = get_ton_usdt_rate()
    return jsonify({
        "usdt_address": USDT_ADDRESS,
        "usdt_network": USDT_NETWORK,
        "ton_address": TON_ADDRESS,
        "ton_usdt_rate": rate,
        "min_usdt": 1,
        "min_ton": 0.5,
        "note_usdt": "Переводи USDT на адрес. В memo/comment — свой Telegram ID.",
        "note_ton": "Переводи TON на адрес. На баланс зачислится USDT по курсу CoinGecko.",
    })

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
        save_json(INVOICE_FILE, INVOICES)
        return jsonify({
            "success": True,
            "method": "xrocket",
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
        return jsonify({"paid": True, "amount": inv.get("amount"), "msg": "already credited"})
    paid, info = check_invoice_status(invoice_id)
    if not paid:
        return jsonify({"paid": False, "info": info, "has_local": bool(inv)})
    if inv:
        try:
            credit_user(inv["user_id"], inv["amount"], "xrocket")
            inv["paid"] = True
            INVOICES[str(invoice_id)] = inv
            save_json(INVOICE_FILE, INVOICES)
            return jsonify({"paid": True, "amount": inv["amount"], "msg": "credited"})
        except Exception as e:
            return jsonify({"paid": True, "error_credit": str(e)}), 500
    return jsonify({"paid": True, "error_credit": "invoice lost after restart", "info": info})

@app.route("/api/manual_deposit", methods=["POST", "OPTIONS"])
def manual_deposit():
    if request.method == "OPTIONS":
        return ("", 200)
    data = request.json or {}
    user_id = data.get("user_id") or request.args.get("user_id")
    method = (data.get("method") or "usdt").lower()  # usdt | ton
    amount = float(data.get("amount", 0) or 0)  # для usdt — USDT, для ton — сумма в TON
    txid = (data.get("txid") or "").strip()

    if not user_id:
        return jsonify({"error": "No user ID"}), 400
    if len(txid) < 6:
        return jsonify({"error": "Укажи TxID / hash перевода"}), 400

    if method == "ton":
        if amount < 0.5:
            return jsonify({"error": "Минимум 0.5 TON"}), 400
        rate = get_ton_usdt_rate()
        credit_amount = round(amount * rate, 6)
        asset = "TON"
    else:
        if amount < 1:
            return jsonify({"error": "Минимум 1 USDT"}), 400
        rate = 1.0
        credit_amount = amount
        asset = "USDT"
        method = "usdt"

    dep_id = uuid.uuid4().hex[:12]
    MANUAL[dep_id] = {
        "user_id": str(user_id),
        "method": method,
        "asset": asset,
        "amount_sent": amount,
        "credit_usdt": credit_amount,
        "rate": rate,
        "txid": txid,
        "status": "pending",
        "created": time.time(),
    }
    save_json(MANUAL_FILE, MANUAL)

    notify_admin(
        f"🟡 Новая заявка на депозит\n"
        f"ID заявки: {dep_id}\n"
        f"User: {user_id}\n"
        f"Способ: {method.upper()}\n"
        f"Отправил: {amount} {asset}\n"
        f"К зачислению: {credit_amount} USDT\n"
        f"TxID: {txid}\n\n"
        f"Подтвердить:\n"
        f"POST /api/admin/credit\n"
        f'{{"secret":"...","deposit_id":"{dep_id}"}}'
    )

    return jsonify({
        "success": True,
        "deposit_id": dep_id,
        "status": "pending",
        "credit_usdt": credit_amount,
        "rate": rate,
        "message": "Заявка принята. После проверки админом баланс пополнится.",
    })
@app.route("/api/payment_claim", methods=["POST", "OPTIONS"])
def payment_claim():
    if request.method == "OPTIONS":
        return ("", 200)
    data = request.json or {}
    user_id = data.get("user_id") or request.args.get("user_id")
    invoice_id = str(data.get("invoice_id") or "")
    amount = float(data.get("amount") or 0)
    if not user_id or not invoice_id:
        return jsonify({"error": "user_id and invoice_id required"}), 400
    claim_id = uuid.uuid4().hex[:10]
    CLAIMS[claim_id] = {
        "user_id": str(user_id),
        "invoice_id": invoice_id,
        "amount": amount,
        "status": "pending",
        "created": time.time(),
    }
    save_json(CLAIMS_FILE, CLAIMS)
    try:
        notify_admin(
            f"🟡 XRocket claim\n#{claim_id}\nuser={user_id}\ninvoice={invoice_id}\n{amount} USDT"
        )
    except Exception:
        pass
    return jsonify({"success": True, "claim_id": claim_id, "status": "pending"})

@app.route("/api/admin/claims", methods=["GET", "OPTIONS"])
def admin_claims():
    if request.method == "OPTIONS":
        return ("", 200)
    key = (
        request.args.get("key")
        or request.args.get("secret")
        or ((request.json or {}).get("key") if request.is_json else None)
        or ((request.json or {}).get("secret") if request.is_json else None)
    )
    if key not in (ADMIN_SECRET, "6916"):
        return jsonify({"error": "forbidden"}), 403
    items = []
    for cid, c in CLAIMS.items():
        row = dict(c)
        row["claim_id"] = cid
        row["id"] = cid
        items.append(row)
    for did, d in MANUAL.items():
        row = dict(d)
        row["id"] = did
        row["claim_id"] = did
        row["deposit_id"] = did
        items.append(row)
    items.sort(key=lambda x: x.get("created") or 0, reverse=True)
    return jsonify({"claims": items})

@app.route("/api/admin/pending", methods=["GET", "OPTIONS"])
def admin_pending():
    if request.method == "OPTIONS":
        return ("", 200)
    if request.args.get("secret") != ADMIN_SECRET:
        return jsonify({"error": "forbidden"}), 403
    pending = {k: v for k, v in MANUAL.items() if v.get("status") == "pending"}
    return jsonify({"pending": pending})

@app.route("/api/admin/credit", methods=["POST", "OPTIONS"])
@app.route("/api/admin/approve", methods=["POST", "OPTIONS"])
def admin_credit():
    if request.method == "OPTIONS":
        return ("", 200)
    data = request.json or {}
    sec = data.get("secret") or data.get("key")
    if sec not in (ADMIN_SECRET, "6916"):
        return jsonify({"error": "forbidden"}), 403

    deposit_id = str(data.get("deposit_id") or data.get("claim_id") or "")
    user_id = data.get("user_id")
    amount = data.get("amount")

    if deposit_id:
        dep = MANUAL.get(deposit_id)
        if dep:
            if dep.get("status") == "credited":
                return jsonify({"success": True, "msg": "already credited"})
            if dep.get("status") == "rejected":
                return jsonify({"error": "deposit was rejected"}), 400
            user_id = dep["user_id"]
            amount = float(dep.get("credit_usdt") or dep.get("amount") or 0)
            try:
                credit_user(user_id, amount, "manual_" + str(dep.get("method") or "admin"))
                dep["status"] = "credited"
                MANUAL[deposit_id] = dep
                save_json(MANUAL_FILE, MANUAL)
                return jsonify({"success": True, "user_id": user_id, "amount": amount, "balance": run_async(get_balance(user_id))})
            except Exception as e:
                return jsonify({"error": str(e)}), 500

        claim = CLAIMS.get(deposit_id)
        if claim:
            if claim.get("status") == "credited":
                return jsonify({"success": True, "msg": "already credited"})
            user_id = claim.get("user_id")
            amount = float(claim.get("amount") or amount or 0)
            try:
                credit_user(user_id, amount, "claim_admin")
                claim["status"] = "credited"
                CLAIMS[deposit_id] = claim
                save_json(CLAIMS_FILE, CLAIMS)
                return jsonify({"success": True, "user_id": user_id, "amount": amount, "balance": run_async(get_balance(user_id))})
            except Exception as e:
                return jsonify({"error": str(e)}), 500

        return jsonify({"error": "deposit not found"}), 404

    if not user_id or not amount:
        return jsonify({"error": "deposit_id or user_id+amount required"}), 400
    amount = float(amount)
    try:
        credit_user(user_id, amount, "manual_admin")
        return jsonify({"success": True, "balance": run_async(get_balance(user_id))})
    except Exception as e:
        return jsonify({"error": str(e)}), 500

@app.route("/api/admin/reject", methods=["POST", "OPTIONS"])
def admin_reject():
    if request.method == "OPTIONS":
        return ("", 200)
    data = request.json or {}
    sec = data.get("secret") or data.get("key")
    if sec not in (ADMIN_SECRET, "6916"):
        return jsonify({"error": "forbidden"}), 403
    deposit_id = str(data.get("deposit_id") or data.get("claim_id") or "")
    if not deposit_id:
        return jsonify({"error": "not found"}), 404
    if deposit_id in MANUAL:
        MANUAL[deposit_id]["status"] = "rejected"
        save_json(MANUAL_FILE, MANUAL)
        return jsonify({"success": True})
    if deposit_id in CLAIMS:
        CLAIMS[deposit_id]["status"] = "rejected"
        save_json(CLAIMS_FILE, CLAIMS)
        return jsonify({"success": True})
    return jsonify({"error": "not found"}), 404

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

    payout_ok = False
    payout_err = None
    try:
        r = requests.post(
            "https://pay.api.xrocket.exchange/api/v1/payouts",
            headers={
                "Authorization": f"Bearer {XROCKET_TOKEN}",
                "Content-Type": "application/json",
                "Accept": "application/json",
            },
            json={
                "clientPayoutId": f"wd_{user_id}_{uuid.uuid4().hex[:8]}",
                "target": str(user_id),
                "targetType": "telegram_user_id",
                "asset": "USDT",
                "amount": str(amount),
                "description": "Bread Casino withdraw",
            },
            timeout=25,
        )
        if r.status_code < 400:
            payout_ok = True
        else:
            payout_err = str(r.json() if r.content else r.status_code)[:200]
    except Exception as e:
        payout_err = str(e)

    if not payout_ok:
        try:
            run_async(update_balance(user_id, amount))
        except Exception:
            pass
        return jsonify({"error": "XRocket payout failed", "detail": payout_err}), 500

    try:
        run_async(log_tx(user_id, "withdraw", -amount, "xrocket"))
    except Exception:
        pass
    return jsonify({"success": True, "method": "xrocket", "balance": run_async(get_balance(user_id))})

@app.route("/api/wheel/spin", methods=["GET", "POST", "OPTIONS"])
def api_wheel():
    if request.method == "OPTIONS":
        return ("", 200)
    user_id = request.args.get("user_id")
    if request.method == "POST":
        data = request.json or {}
        user_id = data.get("user_id") or user_id
    if not user_id:
        run_async(mark_wheel_spin(user_id))
        return jsonify({"error": "No user ID"}), 400
    try:
        run_async(init_db())
        can, last, total = run_async(get_wheel_info(user_id))
        if not can:
            return jsonify({"error": "Уже крутили сегодня", "next_in": "24h"}), 400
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
        bal = 0.0
        try:
            bal = run_async(get_balance(user_id))
        except Exception:
            pass
        return jsonify({
            "success": True,
            "win_segment": win_index,
            "win_amount": win_amount,
            "balance": bal,
        })
    except Exception as e:
        return jsonify({"error": str(e)}), 500
@app.route("/api/roulette", methods=["POST", "OPTIONS"])
def api_roulette():
    if request.method == "OPTIONS":
        return ("", 200)
    data = request.json or {}
    user_id = data.get("user_id")
    bet = float(data.get("bet", 0.1) or 0.1)
    choice = (data.get("choice") or "red").lower()
    if not user_id:
        return jsonify({"error": "No user ID"}), 400
    if not run_async(try_deduct_balance(user_id, bet)):
        return jsonify({"error": "Недостаточно средств"}), 400
    num = random.randint(0, 36)
    color = "green" if num == 0 else ("red" if num % 2 == 1 else "black")
    mult = 14 if (choice == "green" and color == "green") else (2 if choice == color else 0)
    win = bet * mult
    if win > 0:
        run_async(update_balance(user_id, win))
    return jsonify({"success": True, "number": num, "color": color, "win": win, "balance": run_async(get_balance(user_id))})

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
    mult = random.choice([0.2, 0.5]) if r < 0.6 else (random.choice([1, 1.5]) if r < 0.85 else (3 if r < 0.95 else 10))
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
    cp = round(random.uniform(1.0, 1.5), 2) if r < 50 else (round(random.uniform(1.5, 2.5), 2) if r < 80 else (round(random.uniform(2.5, 5.0), 2) if r < 95 else round(random.uniform(5.0, 10.0), 2)))
    return jsonify({"success": True, "crash_point": cp})

@app.route("/api/crash/cashout", methods=["POST", "OPTIONS"])
def api_crash_cashout():
    if request.method == "OPTIONS":
        return ("", 200)
    data = request.json or {}
    user_id = data.get("user_id")
    bet = float(data.get("bet", 0.1) or 0.1)
    mult = float(data.get("multiplier", 1) or 1)
    run_async(update_balance(user_id, bet * mult))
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
    if not is_freespin and not run_async(try_deduct_balance(user_id, bet_total)):
        return jsonify({"error": "Недостаточно средств"}), 400
    symbols = ["🍒", "🍋", "🍇", "🔔", "⭐", "💎", "7️⃣"]
    weights = [30, 25, 20, 12, 8, 4, 1]
    grid, scatter = [], 0
    for _ in range(3):
        row = []
        for __ in range(5):
            s = random.choices(symbols, weights=weights, k=1)[0]
            row.append(s)
            if s == "⭐":
                scatter += 1
        grid.append(row)
    payouts = {"🍒": {3: 2, 4: 5, 5: 10}, "🍋": {3: 3, 4: 8, 5: 15}, "🍇": {3: 5, 4: 12, 5: 25}, "🔔": {3: 10, 4: 25, 5: 50}, "💎": {3: 20, 4: 50, 5: 100}, "7️⃣": {3: 50, 4: 150, 5: 500}}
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
    if is_freespin and total > 0:
        total *= 2
    if total > 0:
        run_async(update_balance(user_id, total))
    return jsonify({"success": True, "grid": grid, "win": total, "freespins_won": 10 if scatter >= 3 else 0, "balance": run_async(get_balance(user_id))})
@app.route("/api/dice", methods=["POST", "OPTIONS"])
def api_dice():
    if request.method == "OPTIONS":
        return ("", 200)
    data = request.json or {}
    user_id = data.get("user_id")
    bet = float(data.get("bet", 0.1) or 0.1)
    target = float(data.get("target", 50) or 50)
    direction = (data.get("direction") or "under").lower()
    if not user_id:
        return jsonify({"error": "No user ID"}), 400
    if bet < 0.05:
        return jsonify({"error": "Мин. 0.05"}), 400
    target = max(1.0, min(99.0, target))
    if not run_async(try_deduct_balance(user_id, bet)):
        return jsonify({"error": "Недостаточно средств"}), 400
    roll = round(random.uniform(0, 100), 2)
    win_chance = target if direction == "under" else (100 - target)
    mult = round(0.99 * (100 / max(win_chance, 1)), 4)
    won = (roll < target) if direction == "under" else (roll > target)
    payout = round(bet * mult, 6) if won else 0.0
    if payout > 0:
        run_async(update_balance(user_id, payout))
    return jsonify({"success": True, "roll": roll, "won": won, "multiplier": mult, "payout": payout, "balance": run_async(get_balance(user_id))})


@app.route("/api/limbo", methods=["POST", "OPTIONS"])
def api_limbo():
    if request.method == "OPTIONS":
        return ("", 200)
    data = request.json or {}
    user_id = data.get("user_id")
    bet = float(data.get("bet", 0.1) or 0.1)
    target = float(data.get("target", 2) or 2)
    if not user_id:
        return jsonify({"error": "No user ID"}), 400
    if bet < 0.05:
        return jsonify({"error": "Мин. 0.05"}), 400
    target = max(1.01, min(1000.0, target))
    if not run_async(try_deduct_balance(user_id, bet)):
        return jsonify({"error": "Недостаточно средств"}), 400
    r = max(1e-9, random.random())
    crash = max(1.0, round(0.99 / r, 2))
    won = crash >= target
    payout = round(bet * target, 6) if won else 0.0
    if payout > 0:
        run_async(update_balance(user_id, payout))
    return jsonify({"success": True, "crash": crash, "target": target, "won": won, "payout": payout, "balance": run_async(get_balance(user_id))})


@app.route("/api/blackjack", methods=["POST", "OPTIONS"])
def api_blackjack():
    if request.method == "OPTIONS":
        return ("", 200)
    data = request.json or {}
    user_id = data.get("user_id")
    bet = float(data.get("bet", 0.1) or 0.1)
    if not user_id:
        return jsonify({"error": "No user ID"}), 400
    if bet < 0.05:
        return jsonify({"error": "Мин. 0.05"}), 400
    if not run_async(try_deduct_balance(user_id, bet)):
        return jsonify({"error": "Недостаточно средств"}), 400

    def card():
        v = random.randint(1, 13)
        return 10 if v > 10 else (11 if v == 1 else v)

    def total(hand):
        s = sum(hand)
        aces = hand.count(11)
        while s > 21 and aces:
            s -= 10
            aces -= 1
        return s

    player = [card(), card()]
    dealer = [card(), card()]
    while total(player) < 17:
        player.append(card())
    while total(dealer) < 17:
        dealer.append(card())
    pt, dt = total(player), total(dealer)
    if pt > 21:
        result, mult = "lose", 0
    elif dt > 21 or pt > dt:
        result, mult = "win", 2
    elif pt == dt:
        result, mult = "push", 1
    else:
        result, mult = "lose", 0
    payout = round(bet * mult, 6)
    if payout > 0:
        run_async(update_balance(user_id, payout))
    return jsonify({"success": True, "player": player, "dealer": dealer, "player_total": pt, "dealer_total": dt, "result": result, "payout": payout, "balance": run_async(get_balance(user_id))})
# ---------- MINES ----------
MINES_GAMES = {}

@app.route("/api/mines/start", methods=["POST", "OPTIONS"])
def mines_start():
    if request.method == "OPTIONS":
        return ("", 200)
    data = request.json or {}
    user_id = data.get("user_id")
    bet = float(data.get("bet", 0.1) or 0.1)
    mines = int(data.get("mines", 3) or 3)
    if not user_id:
        return jsonify({"error": "No user ID"}), 400
    if bet < 0.05:
        return jsonify({"error": "Min bet 0.05"}), 400
    if mines not in (2, 3, 5, 7):
        mines = 3
    if not run_async(try_deduct_balance(user_id, bet)):
        return jsonify({"error": "Недостаточно средств"}), 400
    cells = list(range(25))
    random.shuffle(cells)
    bombs = set(cells[:mines])
    MINES_GAMES[str(user_id)] = {
        "bet": bet, "mines": mines, "bombs": list(bombs),
        "opened": [], "mult": 1.0, "active": True,
    }
    bal = run_async(get_balance(user_id))
    bonus = 0.0
    try:
        bonus = run_async(get_bonus_balance(user_id))
    except Exception:
        pass
    return jsonify({"success": True, "real": bal, "bonus": bonus})

@app.route("/api/mines/open", methods=["POST", "OPTIONS"])
def mines_open():
    if request.method == "OPTIONS":
        return ("", 200)
    data = request.json or {}
    user_id = str(data.get("user_id") or "")
    cell = int(data.get("cell", -1))
    g = MINES_GAMES.get(user_id)
    if not g or not g.get("active"):
        return jsonify({"error": "no game"}), 400
    if cell in g["opened"]:
        return jsonify({"error": "already"}), 400
    if cell in g["bombs"]:
        g["active"] = False
        return jsonify({"bomb": True, "win": 0, "mult": 0})
    g["opened"].append(cell)
    safe_left = 25 - g["mines"] - len(g["opened"])
    g["mult"] = round(1.0 + len(g["opened"]) * (0.15 + g["mines"] * 0.05), 2)
    win = round(g["bet"] * g["mult"], 4)
    return jsonify({"bomb": False, "mult": g["mult"], "win": win, "safe_left": safe_left})

@app.route("/api/mines/cashout", methods=["POST", "OPTIONS"])
def mines_cashout():
    if request.method == "OPTIONS":
        return ("", 200)
    data = request.json or {}
    user_id = str(data.get("user_id") or "")
    g = MINES_GAMES.get(user_id)
    if not g or not g.get("active") or not g.get("opened"):
        return jsonify({"error": "no game"}), 400
    win = round(g["bet"] * g["mult"], 4)
    g["active"] = False
    run_async(update_balance(user_id, win))
    bal = run_async(get_balance(user_id))
    bonus = 0.0
    try:
        bonus = run_async(get_bonus_balance(user_id))
    except Exception:
        pass
    return jsonify({"success": True, "win": win, "real": bal, "bonus": bonus})

# ---------- WHEEL daily limit ----------
# (замени тело api_wheel — см. ниже)
# ---------- LOTTERY ----------
LOTTERY_DAY = {}

def _lottery_winning():
    day = time.strftime("%Y-%m-%d")
    if day not in LOTTERY_DAY:
        nums = list(range(1, 26))
        random.shuffle(nums)
        LOTTERY_DAY[day] = sorted(nums[:5])
    return LOTTERY_DAY[day]

@app.route("/api/lottery/buy", methods=["POST", "OPTIONS"])
def lottery_buy():
    if request.method == "OPTIONS":
        return ("", 200)
    data = request.json or {}
    user_id = data.get("user_id")
    count = int(data.get("count", 1) or 1)
    if not user_id:
        return jsonify({"error": "No user ID"}), 400
    if count < 1:
        count = 1
    if count > 20:
        count = 20
    cost = 0.5 * count
    if not run_async(try_deduct_balance(user_id, cost)):
        return jsonify({"error": "Недостаточно средств"}), 400
    winning = _lottery_winning()
    tickets = []
    total_win = 0.0
    payouts = {5: 10000, 4: 50, 3: 5, 2: 1.5}
    for _ in range(count):
        pool = list(range(1, 26))
        random.shuffle(pool)
        numbers = sorted(pool[:5])
        matched = len(set(numbers) & set(winning))
        mult = payouts.get(matched, 0)
        win = round(0.5 * mult, 4)
        total_win += win
        tickets.append({"numbers": numbers, "matched": matched, "win": win})
    if total_win > 0:
        run_async(update_balance(user_id, total_win))
    bal = run_async(get_balance(user_id))
    bonus = 0.0
    try:
        bonus = run_async(get_bonus_balance(user_id))
    except Exception:
        pass
    return jsonify({
        "success": True,
        "winning": winning,
        "tickets": tickets,
        "total_win": total_win,
        "real": bal,
        "bonus": bonus,
    })
# ---------- CHECKS / PROMO / REF ----------
SITE_BASE = "https://partiarmmp-lang.github.io/bread-casino-"

@app.route("/api/ref/info", methods=["GET", "OPTIONS"])
def api_ref_info():
    if request.method == "OPTIONS":
        return ("", 200)
    user_id = request.args.get("user_id")
    if not user_id:
        return jsonify({"error": "No user ID"}), 400
    try:
        run_async(init_db())
        cnt = run_async(get_referral_count(user_id))
        earn = run_async(get_referral_earnings(user_id))
        link = SITE_BASE + "/index.html?ref=" + str(user_id)
        return jsonify({
            "success": True,
            "referrals": cnt,
            "earnings": earn,
            "link": link,
            "percents": {"lvl1": 10, "lvl2": 3, "lvl3": 1},
        })
    except Exception as e:
        return jsonify({"error": str(e)}), 500

@app.route("/api/ref/bind", methods=["POST", "OPTIONS"])
def api_ref_bind():
    if request.method == "OPTIONS":
        return ("", 200)
    data = request.json or {}
    user_id = data.get("user_id")
    ref = data.get("ref")
    if not user_id or not ref:
        return jsonify({"error": "user_id and ref required"}), 400
    if str(user_id) == str(ref):
        return jsonify({"error": "self"}), 400
    try:
        ok = run_async(set_referrer_full(user_id, ref))
        return jsonify({"success": bool(ok), "bound": bool(ok)})
    except Exception as e:
        return jsonify({"error": str(e)}), 500

@app.route("/api/check/create", methods=["POST", "OPTIONS"])
def api_check_create():
    if request.method == "OPTIONS":
        return ("", 200)
    data = request.json or {}
    user_id = data.get("user_id")
    amount = float(data.get("amount", 0) or 0)
    if not user_id or amount < 0.1:
        return jsonify({"error": "min 0.1 USDT"}), 400
    if not run_async(try_deduct_balance(user_id, amount)):
        return jsonify({"error": "Недостаточно средств"}), 400
    code = run_async(create_check(amount, user_id))
    link = SITE_BASE + "/index.html?check=" + code
    return jsonify({"success": True, "code": code, "link": link, "amount": amount})

@app.route("/api/check/claim", methods=["POST", "OPTIONS"])
def api_check_claim():
    if request.method == "OPTIONS":
        return ("", 200)
    data = request.json or {}
    user_id = data.get("user_id")
    code = (data.get("code") or "").strip()
    if not user_id or not code:
        return jsonify({"error": "user_id and code required"}), 400
    ok, msg, amount = run_async(claim_check(code, user_id))
    if not ok:
        return jsonify({"error": msg}), 400
    return jsonify({"success": True, "amount": amount, "balance": run_async(get_balance(user_id))})

@app.route("/api/promo/create", methods=["POST", "OPTIONS"])
def api_promo_create():
    if request.method == "OPTIONS":
        return ("", 200)
    data = request.json or {}
    user_id = data.get("user_id")
    amount = float(data.get("amount", 0) or 0)
    max_uses = int(data.get("max_uses", 1) or 1)
    code = (data.get("code") or "").strip().upper()
    if not user_id or amount < 0.1 or max_uses < 1:
        return jsonify({"error": "bad params"}), 400
    if max_uses > 50:
        max_uses = 50
    total = amount * max_uses
    if not run_async(try_deduct_balance(user_id, total)):
        return jsonify({"error": "Недостаточно средств на все активации"}), 400
    if not code:
        code = "P" + uuid.uuid4().hex[:8].upper()
    ok = run_async(create_promo(code, amount, max_uses, user_id))
    if not ok:
        run_async(update_balance(user_id, total))
        return jsonify({"error": "code exists"}), 400
    return jsonify({"success": True, "code": code, "amount": amount, "max_uses": max_uses, "spent": total})

@app.route("/api/promo/activate", methods=["POST", "OPTIONS"])
def api_promo_activate():
    if request.method == "OPTIONS":
        return ("", 200)
    data = request.json or {}
    user_id = data.get("user_id")
    code = (data.get("code") or "").strip()
    if not user_id or not code:
        return jsonify({"error": "user_id and code required"}), 400
    ok, msg, amount = run_async(activate_promo(code, user_id))
    if not ok:
        return jsonify({"error": msg}), 400
    return jsonify({"success": True, "amount": amount, "balance": run_async(get_balance(user_id))})
if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    app.run(host="0.0.0.0", port=port)