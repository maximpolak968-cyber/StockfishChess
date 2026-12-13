"""
Пополнение и вывод через Crypto Pay (@CryptoBot).

Внутренний баланс — в центах USD, как и раньше.
• Пополнение: счёт в USD (currency_type=fiat), игрок платит в USDT/TON/BTC внутри @CryptoBot.
  Зачисление — по вебхуку invoice_paid (подпись проверяется) и сверкой раз в минуту:
  бесплатный Render засыпает, и вебхук может не дойти. Зачисление идемпотентно.
• Вывод: перевод в @CryptoBot (transfer) в CRYPTO_WITHDRAW_ASSET. spend_id = id операции,
  поэтому повтор запроса не выплатит дважды. Лимиты и автоматизм — по уровню доверия (app/core/trust.py):
  админ видит только выводы с причиной для проверки.
• Без CRYPTO_PAY_TOKEN модуль выключен и работает прежний ручной режим.
"""
import asyncio
import hashlib
import hmac
import json
import uuid
from decimal import Decimal, ROUND_DOWN
from typing import Dict, Optional

from app.core.config import (
    ADMIN_TG_ID, PUBLIC_BASE, MIN_DEPOSIT_CENTS, MIN_WITHDRAW_CENTS,
    CRYPTO_PAY_TOKEN, CRYPTO_PAY_TESTNET, CRYPTO_ACCEPTED_ASSETS, CRYPTO_WITHDRAW_ASSET,
    WITHDRAW_AUTO_MAX_CENTS, WITHDRAW_DAILY_MAX_CENTS, MAX_DEPOSIT_CENTS,
)
from app.core.database import db_connect, db_release

import os
BASE = (os.getenv("CRYPTO_PAY_API_BASE") or ("https://testnet-pay.crypt.bot" if CRYPTO_PAY_TESTNET else "https://pay.crypt.bot")).rstrip("/")
PROVIDER = "cryptopay"
TRUSTED_MIN_GAMES = 3
POLL_SEC = int(os.getenv("CRYPTO_POLL_SEC", "60"))
# Перевод «в пути»: столько секунд заявку нельзя ни повторить, ни отклонить (иначе можно выплатить дважды).
# Дольше — считаем, что сервер упал посреди перевода, и сверяемся с Crypto Pay.
STUCK_SEC = int(os.getenv("CRYPTO_STUCK_SEC", "300"))


def _in_flight(status: str, meta) -> bool:
    if status != "processing":
        return False
    m = meta if isinstance(meta, dict) else json.loads(meta or "{}")
    import time as _t
    return _t.time() - float(m.get("processing_at") or 0) < STUCK_SEC


class CryptoPayError(Exception):
    def __init__(self, name: str, code=None):
        super().__init__(name)
        self.name, self.code = name, code


def enabled() -> bool:
    return bool(CRYPTO_PAY_TOKEN)


def _usd(cents: int) -> str:
    return f"${cents / 100:.2f}"


async def call(method: str, **params):
    """Вызов Crypto Pay API. Возвращает result или бросает CryptoPayError(имя ошибки)."""
    import aiohttp
    clean = {k: (str(v).lower() if isinstance(v, bool) else str(v)) for k, v in params.items() if v is not None}
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=25)) as s:
        async with s.get(f"{BASE}/api/{method}", params=clean, headers={"Crypto-Pay-API-Token": CRYPTO_PAY_TOKEN}) as r:
            try:
                data = await r.json(content_type=None)
            except Exception:
                raise CryptoPayError(f"HTTP_{r.status}")
    if not data.get("ok"):
        err = data.get("error") or {}
        raise CryptoPayError(str(err.get("name") or "UNKNOWN"), err.get("code"))
    return data["result"]


def verify_signature(body: bytes, signature: Optional[str]) -> bool:
    """HMAC-SHA256 тела запроса; ключ — SHA-256 от токена приложения."""
    if not (CRYPTO_PAY_TOKEN and signature):
        return False
    key = hashlib.sha256(CRYPTO_PAY_TOKEN.encode()).digest()
    return hmac.compare_digest(hmac.new(key, body, hashlib.sha256).hexdigest(), signature)


async def _notify(uid, text):
    from app.instances import bot
    try:
        await bot.send_message(int(uid), text)
    except Exception as e:
        print(f"[CryptoPay] Не удалось уведомить {uid}: {e}")


async def _notify_admin(text):
    if not ADMIN_TG_ID:
        return
    from aiogram.types import InlineKeyboardMarkup
    from app.core.keyboard_policy import open_button, app_url
    from app.instances import bot
    try:
        await bot.send_message(int(ADMIN_TG_ID), text, reply_markup=InlineKeyboardMarkup(
            inline_keyboard=[[open_button("👑 Открыть заявки", app_url("admin"))]]))
    except Exception as e:
        print(f"[CryptoPay] Не удалось уведомить админа: {e}")


# ---------------------------------------------------------------- пополнение

async def create_deposit(uid: str, cents: int) -> dict:
    if cents < MIN_DEPOSIT_CENTS:
        return {"ok": False, "error": "min_deposit", "min_cents": MIN_DEPOSIT_CENTS}
    if cents > MAX_DEPOSIT_CENTS:
        return {"ok": False, "error": "max_deposit", "max_cents": MAX_DEPOSIT_CENTS}
    from app.core import trust
    bad = await trust.check_deposit(uid, cents)
    if bad:
        return bad
    txid = uuid.uuid4().hex
    conn = await db_connect()
    try:
        open_now = await conn.fetchval(
            """SELECT COUNT(*) FROM wallet_tx WHERE tg_id = $1 AND kind = 'deposit' AND provider = $2
               AND status = 'pending' AND created_at > NOW() - INTERVAL '1 hour'""", uid, PROVIDER)
        if open_now >= 3:
            return {"ok": False, "error": "too_many_invoices"}
        await conn.execute(
            """INSERT INTO wallet_tx (id, tg_id, kind, amount_cents, status, comment, provider)
               VALUES ($1, $2, 'deposit', $3, 'pending', 'Пополнение через @CryptoBot', $4)""", txid, uid, cents, PROVIDER)
    finally:
        await db_release(conn)
    params = dict(currency_type="fiat", fiat="USD", amount=f"{cents / 100:.2f}", accepted_assets=CRYPTO_ACCEPTED_ASSETS,
                  description=f"Пополнение баланса в шахматах на {_usd(cents)}", payload=txid, expires_in=3600,
                  allow_comments=False, allow_anonymous=False)
    if PUBLIC_BASE.startswith("https://"):
        params.update(paid_btn_name="callback", paid_btn_url=f"{PUBLIC_BASE}/app#wallet")
    try:
        inv = await call("createInvoice", **params)
    except Exception as e:
        print(f"[CryptoPay] createInvoice для {uid}: {e}")
        await _set_status(txid, "failed", {"error": str(e)})
        return {"ok": False, "error": "payment_unavailable"}
    conn = await db_connect()
    try:
        await conn.execute("UPDATE wallet_tx SET provider_ref = $1, meta = $2 WHERE id = $3",
                           str(inv["invoice_id"]), json.dumps({"invoice_id": inv["invoice_id"]}), txid)
    finally:
        await db_release(conn)
    url = inv.get("mini_app_invoice_url") or inv.get("bot_invoice_url") or inv.get("web_app_invoice_url")
    return {"ok": True, "txid": txid, "cents": cents, "pay_url": url, "provider": PROVIDER}


async def _set_status(txid, status, meta: Optional[dict] = None):
    conn = await db_connect()
    try:
        await conn.execute("UPDATE wallet_tx SET status = $1, meta = COALESCE(meta, '{}'::jsonb) || $2::jsonb WHERE id = $3",
                           status, json.dumps(meta or {}), txid)
    finally:
        await db_release(conn)


async def credit_invoice(inv: dict) -> bool:
    """Зачисляет оплаченный счёт. Повторный вызов ничего не делает. True — если зачислили сейчас."""
    if inv.get("status") != "paid":
        return False
    txid = str(inv.get("payload") or "")
    conn = await db_connect()
    try:
        async with conn.transaction():
            t = await conn.fetchrow(
                "SELECT tg_id, amount_cents, status, provider_ref FROM wallet_tx WHERE id = $1 AND provider = $2 AND kind = 'deposit' FOR UPDATE",
                txid, PROVIDER)
            if not t or t["status"] not in ("pending", "cancelled"):
                return False
            if t["provider_ref"] and str(inv.get("invoice_id")) != t["provider_ref"]:
                print(f"[CryptoPay] Счёт {inv.get('invoice_id')} не совпадает с операцией {txid}")
                return False
            # Сумма счёта в USD должна совпадать с суммой операции (защита от подмены payload)
            if inv.get("currency_type") == "fiat" and inv.get("fiat") == "USD":
                if int(round(float(inv.get("amount", 0)) * 100)) != int(t["amount_cents"]):
                    print(f"[CryptoPay] Сумма счёта {inv.get('amount')} не равна {t['amount_cents']} центам ({txid})")
                    return False
            cents = int(t["amount_cents"])
            await conn.execute("UPDATE users SET balance_cents = balance_cents + $1 WHERE tg_id = $2", cents, t["tg_id"])
            from app.core import trust
            await trust.add_deposit(conn, t["tg_id"], cents)
            await conn.execute(
                "UPDATE wallet_tx SET status = 'completed', meta = COALESCE(meta, '{}'::jsonb) || $1::jsonb WHERE id = $2",
                json.dumps({"paid_asset": inv.get("paid_asset"), "paid_amount": inv.get("paid_amount"),
                            "paid_at": inv.get("paid_at")}), txid)
            uid = t["tg_id"]
    finally:
        await db_release(conn)
    paid = f" (оплачено {inv.get('paid_amount')} {inv.get('paid_asset')})" if inv.get("paid_asset") else ""
    await _notify(uid, f"💳 Баланс пополнен на {_usd(cents)}{paid}. Удачной игры!")
    print(f"[CryptoPay] Зачислено {cents} центов игроку {uid} по счёту {inv.get('invoice_id')}")
    return True


async def handle_webhook(body: bytes, signature: Optional[str]) -> bool:
    ok = verify_signature(body, signature)
    try:
        upd = json.loads(body)
    except ValueError:
        upd = {}
    # Строка в журнал для каждого вебхука: так видно, дошёл ли запрос и верен ли токен
    print(f"[CryptoPay] Вебхук {upd.get('update_type') or '?'}: подпись {'есть' if signature else 'НЕТ'}, "
          f"токен на сервере {'задан' if CRYPTO_PAY_TOKEN else 'НЕ задан'}, проверка {'пройдена' if ok else 'НЕ пройдена'}, "
          f"сеть {'тестовая' if CRYPTO_PAY_TESTNET else 'основная'}")
    if not ok:
        return False
    if upd.get("update_type") == "invoice_paid":
        await credit_invoice(upd.get("payload") or {})
    return True


async def poll_deposits():
    """Сверка счетов, которые ещё ждут оплаты (вебхук мог не дойти, пока сервер спал)."""
    conn = await db_connect()
    try:
        rows = await conn.fetch(
            """SELECT id, provider_ref FROM wallet_tx WHERE provider = $1 AND kind = 'deposit' AND status = 'pending'
               AND provider_ref IS NOT NULL AND created_at > NOW() - INTERVAL '2 days' LIMIT 100""", PROVIDER)
    finally:
        await db_release(conn)
    if not rows:
        return
    res = await call("getInvoices", invoice_ids=",".join(r["provider_ref"] for r in rows), count=100)
    items = res.get("items", res) if isinstance(res, dict) else res
    for inv in items or []:
        if inv.get("status") == "paid":
            await credit_invoice(inv)
        elif inv.get("status") == "expired":
            await _set_status(str(inv.get("payload") or ""), "cancelled", {"expired": True})


async def deposit_status(uid: str, txid: str) -> dict:
    conn = await db_connect()
    try:
        t = await conn.fetchrow("SELECT status, amount_cents FROM wallet_tx WHERE id = $1 AND tg_id = $2", txid, uid)
    finally:
        await db_release(conn)
    if not t:
        return {"ok": False, "error": "not_found"}
    return {"ok": True, "status": t["status"], "cents": int(t["amount_cents"])}


# ---------------------------------------------------------------- вывод

async def request_withdraw(uid: str, cents: int) -> dict:
    if cents < MIN_WITHDRAW_CENTS:
        return {"ok": False, "error": "min_withdraw", "min_cents": MIN_WITHDRAW_CENTS}
    from app.core import trust
    bad = await trust.check_withdraw(uid, cents)
    if bad:
        return bad
    txid = uuid.uuid4().hex
    conn = await db_connect()
    try:
        async with conn.transaction():
            res = await conn.execute(
                "UPDATE users SET balance_cents = balance_cents - $1, locked_cents = locked_cents + $1 "
                "WHERE tg_id = $2 AND balance_cents >= $1", cents, uid)
            if not res.endswith(" 1"):
                return {"ok": False, "error": "insufficient_funds"}
            await conn.execute(
                """INSERT INTO wallet_tx (id, tg_id, kind, amount_cents, status, comment, provider)
                   VALUES ($1, $2, 'withdraw', $3, 'pending', 'Вывод в @CryptoBot', $4)""", txid, uid, cents, PROVIDER)
    finally:
        await db_release(conn)
    try:
        kassa = await kassa_cents()
    except Exception as e:
        print(f"[CryptoPay] Не удалось узнать кассу: {e}")
        kassa = 0
    reason = await trust.review_reason(uid, cents, kassa)
    if reason is None:
        status = await payout(txid)
        return {"ok": True, "txid": txid, "cents": cents, "status": status, "provider": PROVIDER}
    await _set_status(txid, "pending", {"review": reason})
    await _notify_admin(f"🏧 <b>Вывод на проверку</b>: {_usd(cents)}\nИгрок <code>{uid}</code>. Причина: {reason}.")
    return {"ok": True, "txid": txid, "cents": cents, "status": "review", "provider": PROVIDER}


async def kassa_cents() -> int:
    """Сколько в кассе приложения в монете выплат, в центах USD."""
    bal = await call("getBalance")
    b = next((x for x in bal if x.get("currency_code") == CRYPTO_WITHDRAW_ASSET), None)
    if not b:
        return 0
    avail = Decimal(str(b.get("available") or 0))
    rate = Decimal("1")
    if CRYPTO_WITHDRAW_ASSET not in ("USDT", "USDC"):
        rates = await call("getExchangeRates")
        r = next((x for x in rates if x.get("source") == CRYPTO_WITHDRAW_ASSET and x.get("target") == "USD" and x.get("is_valid")), None)
        rate = Decimal(str(r["rate"])) if r else Decimal("0")
    return int(avail * rate * 100)


async def _asset_amount(cents: int, asset: str) -> Decimal:
    """Сумма в монете по курсу Crypto Pay (для USDT ≈ 1:1). Округление вниз."""
    usd = Decimal(cents) / 100
    rate = Decimal("1")
    if asset not in ("USDT", "USDC"):
        rates = await call("getExchangeRates")
        r = next((x for x in rates if x.get("source") == asset and x.get("target") == "USD" and x.get("is_valid")), None)
        if not r:
            raise CryptoPayError("NO_RATE")
        rate = Decimal(str(r["rate"]))
    places = Decimal("0.01") if asset in ("USDT", "USDC") else Decimal("0.000001")
    return (usd / rate).quantize(places, rounding=ROUND_DOWN)


async def payout(txid: str, retry: bool = False) -> str:
    """Перевод выигрыша в @CryptoBot. Возвращает completed | review.
    retry=True (админ повторяет) разрешает и «processing»: повтор с тем же spend_id не выплатит дважды."""
    conn = await db_connect()
    try:
        async with conn.transaction():
            t = await conn.fetchrow(
                "SELECT tg_id, amount_cents, status, meta FROM wallet_tx WHERE id = $1 AND kind = 'withdraw' AND provider = $2 FOR UPDATE",
                txid, PROVIDER)
            if not t or t["status"] not in (("pending", "processing") if retry else ("pending",)):
                return t["status"] if t else "not_found"
            if _in_flight(t["status"], t["meta"]):
                return "in_progress"
            import time as _t
            await conn.execute("UPDATE wallet_tx SET status = 'processing', meta = COALESCE(meta, '{}'::jsonb) || $2::jsonb WHERE id = $1",
                               txid, json.dumps({"processing_at": _t.time()}))
    finally:
        await db_release(conn)
    uid, cents, asset = t["tg_id"], int(t["amount_cents"]), CRYPTO_WITHDRAW_ASSET
    try:
        amount = await _asset_amount(cents, asset)
        tr = await call("transfer", user_id=int(uid), asset=asset, amount=str(amount), spend_id=txid,
                        comment=f"Вывод выигрыша {_usd(cents)}")
    except CryptoPayError as e:
        try:
            done = await transfer_done(txid)
        except Exception:
            done = None
        if done:   # перевод с этим spend_id уже был (повтор после обрыва связи) — это не ошибка
            return await _complete(txid, uid, cents, done, asset, done.get("amount"))
        await _set_status(txid, "pending", {"error": e.name})
        hint = ("Игрок ещё не запускал @CryptoBot — попросите нажать «Старт» и повторите." if "USER" in e.name else
                "В кассе приложения не хватает монет — пополните её в @CryptoBot." if "INSUFFICIENT" in e.name or "FUNDS" in e.name else
                f"Ошибка Crypto Pay: {e.name}.")
        await _notify_admin(f"⚠️ Автовывод {_usd(cents)} игроку <code>{uid}</code> не прошёл. {hint}")
        await _notify(uid, "🏧 Заявка на вывод принята, выплата задерживается — администратор уже видит её. "
                           "Убедитесь, что вы запускали @CryptoBot.")
        return "review"
    except Exception as e:   # сеть: перевод мог пройти — сверка (reconcile) или повтор с тем же spend_id выяснят
        try:
            done = await transfer_done(txid)
        except Exception:
            done = None
        if done:
            return await _complete(txid, uid, cents, done, asset, done.get("amount"))
        await _set_status(txid, "pending", {"error": f"network: {e}"})
        await _notify_admin(f"⚠️ Вывод {_usd(cents)} игроку <code>{uid}</code>: нет связи с Crypto Pay, повторите из заявок.")
        return "review"
    return await _complete(txid, uid, cents, tr, asset, amount)


async def _complete(txid, uid, cents, tr: dict, asset, amount) -> str:
    """Перевод прошёл: снять заморозку и закрыть заявку — один раз и только из «в пути»/«ждёт»."""
    conn = await db_connect()
    try:
        async with conn.transaction():
            st = await conn.fetchval("SELECT status FROM wallet_tx WHERE id = $1 FOR UPDATE", txid)
            ok = st in ("processing", "pending")
            if ok:
                await conn.execute("UPDATE users SET locked_cents = GREATEST(0, locked_cents - $1) WHERE tg_id = $2", cents, uid)
                await conn.execute(
                    "UPDATE wallet_tx SET status = 'completed', meta = COALESCE(meta, '{}'::jsonb) || $1::jsonb WHERE id = $2",
                    json.dumps({"transfer_id": tr.get("transfer_id"), "asset": asset, "amount": str(amount)}), txid)
    finally:
        await db_release(conn)
    if not ok:
        if st != "completed":
            await _notify_admin(f"🚨 Перевод {_usd(cents)} игроку <code>{uid}</code> прошёл, но заявка {txid} уже «{st}». "
                                f"Проверьте баланс игрока вручную.")
        return "completed"
    await _notify(uid, f"🏧 Вывод {_usd(cents)} отправлен: {amount} {asset} уже в вашем @CryptoBot.")
    print(f"[CryptoPay] Выплачено {amount} {asset} игроку {uid} ({txid})")
    return "completed"


async def transfer_done(txid: str) -> Optional[dict]:
    """Прошёл ли перевод по этой заявке (spend_id = id заявки). Бросает исключение, если Crypto Pay не ответил."""
    res = await call("getTransfers", spend_id=txid, count=1)
    items = res.get("items", res) if isinstance(res, dict) else res
    return next((t for t in (items or []) if str(t.get("spend_id")) == txid and t.get("status") == "completed"), None)


async def reject_withdraw(txid: str) -> bool:
    """Отклонить вывод и вернуть сумму на баланс. Если перевод в @CryptoBot на самом деле уже прошёл
    (например, связь оборвалась после отправки), заявка помечается выплаченной — иначе игрок получил бы деньги дважды."""
    conn = await db_connect()
    try:
        row = await conn.fetchrow("SELECT provider, status, meta FROM wallet_tx WHERE id = $1", txid)
    finally:
        await db_release(conn)
    prov = row["provider"] if row else None
    if row and _in_flight(row["status"], row["meta"]):
        raise CryptoPayError("IN_PROGRESS")   # перевод прямо сейчас уходит — вернуть деньги на баланс нельзя
    if prov == PROVIDER and enabled():
        try:
            tr = await transfer_done(txid)
        except Exception as e:
            print(f"[CryptoPay] Не удалось проверить перевод {txid} перед отклонением: {e}")
            raise CryptoPayError("CANNOT_VERIFY")
        if tr:
            conn = await db_connect()
            try:
                async with conn.transaction():
                    t = await conn.fetchrow("SELECT tg_id, amount_cents, status FROM wallet_tx WHERE id = $1 FOR UPDATE", txid)
                    if t and t["status"] in ("pending", "processing"):
                        await conn.execute("UPDATE users SET locked_cents = GREATEST(0, locked_cents - $1) WHERE tg_id = $2",
                                           int(t["amount_cents"]), t["tg_id"])
                        await conn.execute("UPDATE wallet_tx SET status = 'completed', meta = COALESCE(meta, '{}'::jsonb) || $1::jsonb WHERE id = $2",
                                           json.dumps({"transfer_id": tr.get("transfer_id"), "found_on_reject": True}), txid)
            finally:
                await db_release(conn)
            print(f"[CryptoPay] Вывод {txid}: перевод уже прошёл — помечен выплаченным, а не отклонён")
            raise CryptoPayError("ALREADY_PAID")
    conn = await db_connect()
    try:
        async with conn.transaction():
            t = await conn.fetchrow("SELECT tg_id, amount_cents, status, meta FROM wallet_tx WHERE id = $1 AND kind = 'withdraw' FOR UPDATE", txid)
            if not t or t["status"] not in ("pending", "processing"):
                return False
            if _in_flight(t["status"], t["meta"]):
                raise CryptoPayError("IN_PROGRESS")
            await conn.execute("UPDATE users SET locked_cents = GREATEST(0, locked_cents - $1), balance_cents = balance_cents + $1 "
                               "WHERE tg_id = $2", int(t["amount_cents"]), t["tg_id"])
            await conn.execute("UPDATE wallet_tx SET status = 'rejected' WHERE id = $1", txid)
    finally:
        await db_release(conn)
    await _notify(t["tg_id"], f"⛔️ Вывод {_usd(int(t['amount_cents']))} отклонён, сумма вернулась на баланс.")
    return True


async def admin_status() -> dict:
    if not enabled():
        return {"ok": True, "enabled": False}
    try:
        me = await call("getMe")
        bal = await call("getBalance")
        balances = [{"asset": b["currency_code"], "available": b["available"], "onhold": b.get("onhold")}
                    for b in bal if float(b.get("available") or 0) or float(b.get("onhold") or 0)]
        return {"ok": True, "enabled": True, "testnet": CRYPTO_PAY_TESTNET, "app": me.get("name"), "balances": balances,
                "withdraw_asset": CRYPTO_WITHDRAW_ASSET, "paused": await _paused()}
    except Exception as e:
        return {"ok": True, "enabled": True, "testnet": CRYPTO_PAY_TESTNET, "error": str(e)}


async def _paused() -> bool:
    from app.core import trust
    conn = await db_connect()
    try:
        return bool(await trust.get_setting(conn, "payouts_paused", False))
    finally:
        await db_release(conn)


async def reconcile_withdrawals():
    """Выводы, застрявшие «в пути» (сервер перезапустился посреди перевода): спрашиваем Crypto Pay по spend_id.
    Прошёл — закрываем как выплаченный; не прошёл — возвращаем в «ждёт», админ увидит заявку."""
    import time as _t
    conn = await db_connect()
    try:
        rows = await conn.fetch(
            """SELECT id, tg_id, amount_cents, meta FROM wallet_tx WHERE provider = $1 AND kind = 'withdraw' AND status = 'processing'
               AND COALESCE((meta->>'processing_at')::float, 0) < $2 LIMIT 50""", PROVIDER, _t.time() - STUCK_SEC)
    finally:
        await db_release(conn)
    for r in rows:
        tr = await transfer_done(r["id"])   # нет ответа — исключение, попробуем в следующий раз
        if tr:
            await _complete(r["id"], r["tg_id"], int(r["amount_cents"]), tr, tr.get("asset"), tr.get("amount"))
            print(f"[CryptoPay] Сверка: вывод {r['id']} уже был выплачен — закрыт")
        else:
            conn = await db_connect()
            try:
                await conn.execute("UPDATE wallet_tx SET status = 'pending', meta = COALESCE(meta, '{}'::jsonb) || $2::jsonb "
                                   "WHERE id = $1 AND status = 'processing'", r["id"], json.dumps({"error": "stuck"}))
            finally:
                await db_release(conn)
            await _notify_admin(f"⚠️ Вывод {_usd(int(r['amount_cents']))} игроку <code>{r['tg_id']}</code> завис и не был выплачен — "
                                f"повторите или отклоните в заявках.")


async def poll_loop():
    await asyncio.sleep(20)
    while True:
        if enabled():
            try:
                await poll_deposits()
            except Exception as e:
                print(f"[CryptoPay] Ошибка сверки: {e}")
            try:
                await reconcile_withdrawals()
            except Exception as e:
                print(f"[CryptoPay] Ошибка сверки выводов: {e}")
        await asyncio.sleep(POLL_SEC)
