import asyncio

from .config import AccountConfig
from .crypto import Crypto, token_hash
from .db import Db
from .wb import WBClient, WBError


def order_article(order: dict) -> str:
    return str(order.get("article") or order.get("nmId") or order["id"])


def order_sku(order: dict) -> str:
    skus = order.get("skus") or []
    return str(skus[0]) if skus else ""


BOX_RETRY_DELAY = 2.0  # сек: свежесозданная поставка может появиться у WB не сразу


async def ensure_box(wb: WBClient, db: Db, order_id: int, errors: list[str] | None = None) -> str | None:
    """Грузоместо заказа: из базы, иначе создаёт одно в его поставке (с одним повтором при 404).

    Возвращает None, если WB грузоместо не создал: это не мешает сборке и передаче в доставку,
    просто в PDF не будет стикера грузоместа. Текст ошибки WB добавляется в errors, если он передан.
    """
    row = db.get(order_id)
    if row["trbx_id"]:
        return row["trbx_id"]
    for attempt in (1, 2):
        try:
            trbx = await wb.create_box(row["supply_id"])
        except WBError as e:
            if e.status == 404 and attempt == 1:
                await asyncio.sleep(BOX_RETRY_DELAY)
                continue
            if errors is not None:
                errors.append(str(e))
            return None
        db.set_trbx(order_id, trbx)
        return trbx
    return None


async def create_missing_boxes(wb: WBClient, db: Db, account: str | None = None) -> tuple[int, list[str]]:
    """Повторно создаёт грузоместа для заказов на сборке, у которых их нет (одно на поставку).

    Возвращает число поставок, где грузоместо создано, и ошибки WB по остальным.
    """
    by_supply: dict[str, list] = {}
    for r in db.assembling(account):
        if not r["trbx_id"]:
            by_supply.setdefault(r["supply_id"], []).append(r["order_id"])
    created, errors = 0, []
    for sid, order_ids in by_supply.items():
        errs: list[str] = []
        trbx = await ensure_box(wb, db, order_ids[0], errs)
        if not trbx:
            label = ", ".join(f"#{i}" for i in order_ids)
            errors.append(f"{label} ({sid}): {errs[-1] if errs else 'WB не создал грузоместо'}")
            continue
        for oid in order_ids[1:]:  # остальные заказы этой поставки — в то же грузоместо
            db.set_trbx(oid, trbx)
        created += 1
    return created, errors


async def move_to_assembly(wb: WBClient, db: Db, order: dict, account: str = "1") -> str | None:
    """Создаёт поставку (имя = артикул), кладёт в неё заказ и создаёт 1 грузоместо.

    Каждый шаг фиксируется в БД, поэтому повторный вызов после сбоя
    продолжает с места остановки и не плодит дубли поставок.
    Возвращает предупреждение, если не удалось создать грузоместо (заказ при этом уже на сборке).
    """
    oid = order["id"]
    db.ensure(oid, order_article(order), order_sku(order), account)
    row = db.get(oid)
    for attempt in (1, 2):
        if not row["supply_id"]:
            db.set_supply(oid, await wb.create_supply(row["article"]))
            row = db.get(oid)
        if not row["added"]:
            try:
                await wb.add_order(row["supply_id"], oid)
            except WBError as e:
                # WB удаляет пустые поставки: сохранённая могла исчезнуть — создаём заново
                if e.status == 404 and attempt == 1:
                    db.reset_supply(oid)
                    row = db.get(oid)
                    continue
                raise
            db.set_added(oid)
            row = db.get(oid)
        break
    if not await ensure_box(wb, db, oid):
        return f"#{oid} ({row['supply_id']}): WB не создал грузоместо — заказ на сборке, стикер грузоместа не будет"
    return None


LEFT_ASSEMBLY = {"complete", "cancel"}


async def refresh_assembling(wb: WBClient, db: Db, account: str | None = None) -> list:
    """Список «На сборке» без заказов, которые уже переданы в доставку или отменены.

    При сбое запроса к WB возвращает список из базы без изменений.
    """
    rows = db.assembling(account)
    if not rows:
        return rows
    try:
        statuses = await wb.orders_status([r["order_id"] for r in rows])
    except WBError:
        return rows
    gone = [r["order_id"] for r in rows if statuses.get(r["order_id"]) in LEFT_ASSEMBLY]
    if gone:
        db.remove(gone)
    return [r for r in rows if r["order_id"] not in gone]


async def deliver_all(
    wb: WBClient, db: Db, rows: list, shipping: dict | None = None
) -> tuple[int, list[str]]:
    """Устанавливает параметры отгрузки (если заданы), передаёт поставки в доставку
    и убирает успешно переданные из списка «На сборке».

    shipping: {"point_id": int, "type": str, "dt": "YYYY-MM-DD"} или None.
    """
    by_supply: dict[str, list] = {}
    for r in rows:  # в поставке из кабинета WB может быть несколько заказов
        by_supply.setdefault(r["supply_id"], []).append(r)
    done, errors, stale = [], [], []
    blocked: dict[str, str] = {}
    if shipping:
        try:
            res = await wb.set_shipping(
                list(by_supply), shipping["point_id"], shipping["type"], shipping["dt"]
            )
        except WBError as e:
            return 0, [f"Параметры отгрузки: {e}"]
        # SupplyAlreadyScanned — параметры уже зафиксированы, передаём как есть
        blocked = {k: v for k, v in res.items() if v and v != "SupplyAlreadyScanned"}
    for sid, group in by_supply.items():
        ids = [r["order_id"] for r in group]
        label = ", ".join(f"#{i}" for i in ids) + f" ({sid})"
        if sid in blocked:
            errors.append(f"{label}: параметры отгрузки: {blocked[sid]}")
            continue
        try:
            await wb.deliver(sid)
            done += ids
        except WBError as e:
            if e.status == 409 and "SupplyHasZeroOrders" in str(e):
                # заказ отменён или перемещён в другую поставку — передавать нечего
                stale += ids
                errors.append(f"{label}: поставка пуста (заказ отменён или перемещён), убрана из списка")
            else:
                errors.append(f"{label}: {e}")
    if done or stale:
        db.remove(done + stale)
    return len({r["supply_id"] for r in rows if r["order_id"] in done}), errors


async def import_assembling(wb: WBClient, db: Db, account: str = "1") -> tuple[int, list[str]]:
    """Синхронизирует заказы confirm и их текущие поставки из WB с локальным списком.

    Повторный запуск также исправляет устаревшие supplyId/trbxId у уже известных заказов.
    """
    orders = [o for o in await wb.orders_since(30) if o.get("supplyId")]
    if not orders:
        return 0, []
    statuses = await wb.orders_status([o["id"] for o in orders])
    orders = [o for o in orders if statuses.get(o["id"]) == "confirm"]
    added, errors, by_supply = 0, [], {}
    for o in orders:
        sid = o["supplyId"]
        oid = o["id"]
        row = db.get(oid)
        if row is not None and row["account"] != account:
            # Order IDs are scoped to a seller account; don't overwrite another account's row.
            continue
        if row is None:
            db.ensure(oid, order_article(o), order_sku(o), account)
            added += 1
        elif row["supply_id"] != sid:
            db.replace_supply(oid, sid)
        db.set_added(oid)
        by_supply.setdefault(sid, []).append(oid)

    for sid, order_ids in by_supply.items():
        try:
            found = await wb.supply_boxes(sid)
        except WBError as e:
            errors.append(f"{sid}: не удалось проверить грузоместа: {e}")
            continue
        trbx = found[0] if found else None
        if not trbx:
            # Clear stale IDs before attempting to create one for the current supply.
            for oid in order_ids:
                db.set_trbx(oid, "")
            errs: list[str] = []
            trbx = await ensure_box(wb, db, order_ids[0], errs)
            if not trbx:
                errors.append(f"{sid}: WB не создал грузоместо — стикера грузоместа не будет")
                continue
        for oid in order_ids:
            db.set_trbx(oid, trbx)
    return added, errors


def seed_legacy_stores(db: Db, crypto: Crypto, admin_id: int | None, accounts: list[AccountConfig]) -> int:
    """Переносит аккаунты из .env в базу владельцу (ADMIN_ID), если магазинов ещё нет.

    id магазина = номер аккаунта, поэтому заказы «На сборке» из прошлых версий остаются на месте.
    """
    if not admin_id or not accounts or db.any_stores():
        return 0
    for a in accounts:
        db.add_store(
            admin_id, a.name, crypto.encrypt(a.wb_token), token_hash(a.wb_token), a.seller_name,
            store_id=int(a.id), shipping_point_id=a.shipping_point_id,
            shipping_type=a.shipping_type, shipping_days=a.shipping_days,
        )
    return len(accounts)

