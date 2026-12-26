# database.py
import aiosqlite
import os
from typing import Optional, List, Tuple, Any
import asyncio
import json
from decimal import Decimal
import logging
from datetime import datetime, timedelta
from functools import wraps
import traceback
from utils import notify_admin
from config.config import courts
from datetime import date as date_type
from calendar_api.grid_utils import _build_cancelled_pairs, _build_grid

logger = logging.getLogger(__name__)


def serialized_transaction(func):
    """Декоратор, который гарантирует, что методы изменения данных

    выполняются строго по очереди (100% защита от гонок данных).
    """
    @wraps(func)
    async def wrapper(self, *args, **kwargs):
        async with self._tx_lock:
            return await func(self, *args, **kwargs)
    return wrapper


class Database:

    def __init__(self, db_name: str = "users.db"):
        self.path_to_db = os.path.join(os.path.dirname(__file__), db_name)
        self.connection: aiosqlite.Connection
        self._tx_lock = asyncio.Lock()

    async def connect(self):
        """Открывает одно глобальное соединение"""
        self.connection = await aiosqlite.connect(self.path_to_db)
        await self.connection.execute("PRAGMA foreign_keys = ON;")
        await self.connection.execute("PRAGMA busy_timeout = 5000;")
        await self.create_payment_tables()
        await self.create_promo_tables()

    async def _begin_immediate(self, conn) -> None:
        """Начинает транзакцию; если на общем соединении осталась «висячая» (например, после отмены запроса) — откатывает её."""
        if conn.in_transaction:
            logger.warning("Stale transaction detected before BEGIN IMMEDIATE - rolling back")
            await conn.rollback()
        await conn.execute("BEGIN IMMEDIATE")

    async def close(self):
        """Закрывает соединение"""
        if self.connection:
            await self.connection.close()

    async def execute(
            self,
            sql: str,
            parameters: Optional[tuple] = None,
            fetchone: bool = False,
            fetchall: bool = False,
            commit: bool = False
    ) -> Any:
        if not parameters:
            parameters = tuple()

        if not self.connection:
            raise RuntimeError("База данных не инициализирована! Вызовите db.connect() в lifespan.")

        async with self.connection.execute(sql, parameters) as cursor:
            data = None
            if fetchone:
                data = await cursor.fetchone()
            elif fetchall:
                data = await cursor.fetchall()

            if commit:
                await self.connection.commit()

            return data

    @serialized_transaction
    async def insert_into(self, id: int, name: str, username: str, number: str, language: str):
        sql = "INSERT OR IGNORE INTO users (id, name, username, number, language, OfferOk) VALUES (?, ?, ?, ?, ?, ?)"
        params = (id, name, username, number, language, 1)
        await self.execute(sql, parameters=params, commit=True)

    async def get_user_data_by_id(self, id: int) -> Optional[Tuple[str, str]]:
        sql = "SELECT number, username FROM users WHERE id=?"
        params = (id,)
        return await self.execute(sql, parameters=params, fetchone=True)

    async def get_number_by_id(self, id: int) -> Optional[str]:
        sql = "SELECT number FROM users WHERE id=?"
        params = (id,)
        result = await self.execute(sql, parameters=params, fetchone=True)
        return result[0] if result else None

    async def get_all_users(self) -> List[Tuple[int]]:
        sql = "SELECT id FROM users"
        return await self.execute(sql, fetchall=True)

    @serialized_transaction
    async def delete_booking(self, order_id: str) -> bool:
        sql = """
        DELETE FROM bookings 
        WHERE order_id = ?
        """
        params = (order_id, )
        await self.execute(sql, parameters=params, commit=True)
        return True

    async def get_lang(self, tg_id: int) -> Optional[str]:
        sql = "SELECT language FROM users WHERE id=?"
        params = (tg_id,)
        result = await self.execute(sql, parameters=params, fetchone=True)
        return result[0] if result else None

    async def get_by_booking_id(self, booking_id: str) -> List[tuple]:
        sql = "SELECT * FROM pending_bookings WHERE booking_id=?"
        params = (booking_id,)
        return await self.execute(sql, parameters=params, fetchall=True)

    @serialized_transaction
    async def kill_from_pending_bookings(self, booking_id: str):
        sql = "DELETE FROM pending_bookings WHERE booking_id=?"
        params = (booking_id,)
        await self.execute(sql, parameters=params, commit=True)

    async def get_all_bookings(self, telegram_id: int) -> List[tuple]:
        # БЕЗОПАСНО: Исправили интерполяцию строк f"{}" на безопасные параметры ?
        sql = "SELECT * FROM bookings WHERE telegram_id=?"
        params = (telegram_id,)
        return await self.execute(sql, parameters=params, fetchall=True)

    @serialized_transaction
    async def update_user_profile(self, telegram_id: int, name: Optional[str] = None, number: Optional[str] = None):
        updates = []
        params = []
        if name is not None:
            updates.append("name=?")
            params.append(name)
        if number is not None:
            updates.append("number=?")
            params.append(number)
            
        if not updates:
            return
            
        sql = f"UPDATE users SET {', '.join(updates)} WHERE id=?"
        params.append(telegram_id)
        await self.execute(sql, parameters=tuple(params), commit=True)

    async def get_full_profile(self, telegram_id: int):
        profile_sql = "SELECT name, number FROM users WHERE id=?"

        bookings_sql = """
            SELECT
                location,
                booking_date,
                time_slot
            FROM bookings
            WHERE telegram_id = ?
            AND datetime(
                booking_date || ' ' ||
                substr(time_slot, 7, 5)
            ) > datetime('now', 'localtime')
            ORDER BY booking_date, time_slot
        """

        profile = await self.execute(
            profile_sql,
            parameters=(telegram_id,),
            fetchone=True
        )

        if not profile:
            return None

        bookings = await self.execute(
            bookings_sql,
            parameters=(telegram_id,),
            fetchall=True
        )

        return {
            "profile": profile,
            "future_bookings": bookings
        }



    async def pendings(self, location: str, day: str, time_slot: str) -> int:
        sql = "SELECT COUNT(*) FROM pending_table WHERE location=? AND booking_date=? AND time_slot=? AND expires_at > ?"
        params = (location, day, time_slot, datetime.now().strftime('%Y-%m-%d %H:%M:%S'))
        data = await self.execute(sql, parameters=params, fetchone=True)

        sql2 = "SELECT COUNT(*) FROM pending_bookings WHERE location=? AND booking_date=? AND time_slots=?"
        params2 = (location, day, time_slot)
        data2 = await self.execute(sql2, parameters=params2, fetchone=True)

        # Защита от None на случай пустых таблиц
        count1 = data[0] if data else 0
        count2 = data2[0] if data2 else 0
        return count1 + count2

    async def get_user_language(self, user_id: int) -> Optional[str]:
        sql = "SELECT language FROM users WHERE id = ?"
        result = await self.execute(sql, (user_id,), fetchone=True)
        return result[0] if result else None

    async def get_price(self, location: str, time_slot: str) -> Optional[int]:
        sql = "SELECT price FROM price WHERE location = ? AND time_slot = ?"
        result = await self.execute(sql, (location, time_slot), fetchone=True)
        return result[0] if result else None

    async def get_prices_by_location(self, location: str):
        sql = "SELECT * FROM price WHERE location = ?"
        result = await self.execute(sql, (location,), fetchall=True)
        return result if result else None

    @serialized_transaction
    async def update_price(self, location: str, time_slot: str, new_price: int):
        sql = """
           UPDATE price
           SET price = ?
           WHERE location = ? AND time_slot = ?
           """
        await self.execute(sql, (new_price, location, time_slot), commit=True)

    @serialized_transaction
    async def update_user_language(self, user_id: int, new_language: str):
        sql = """
           UPDATE users
           SET language = ?
           WHERE id = ?
           """
        await self.execute(sql, (new_language, user_id), commit=True)

    @serialized_transaction
    async def delete_user_by_id(self, user_id: int) -> bool:
        sql = "DELETE FROM users WHERE id=?"
        params = (user_id,)
        await self.execute(sql, parameters=params, commit=True)
        return True

    async def get_prices_bulk(self, location: str, time_slots: list) -> list:
        if not time_slots:
            return []
        placeholders = ', '.join(['?'] * len(time_slots))
        sql = f"SELECT price FROM price WHERE location = ? AND time_slot IN ({placeholders})"
        params = (location, *time_slots)
        results = await self.execute(sql, params, fetchall=True)
        return [r[0] for r in results] if results else []

    @staticmethod
    def _slot_to_datetimes(date_str: str, slot_time: str) -> Optional[Tuple[str, str]]:
        """Та же логика, что в telegram_bot/admin.py: 'HH:MM-HH:MM' -> (start_dt, end_dt)."""
        parts = slot_time.split("-")
        if len(parts) != 2:
            return None
        start_str, end_str = parts
        if end_str == "00:00":
            dt_obj = datetime.strptime(date_str, "%Y-%m-%d") + timedelta(days=1)
            end_dt = f"{dt_obj.strftime('%Y-%m-%d')} 00:00:00"
        else:
            end_dt = f"{date_str} {end_str}:00"
        return f"{date_str} {start_str}:00", end_dt

    async def _slot_occupancy(self, location: str, booking_date: str, time_slot: str) -> Tuple[int, int]:
        """
        Возвращает (занято, вместимость). НЕ коммитит и НЕ берёт lock —
        вызывать только внутри открытой транзакции из @serialized_transaction метода.
        Ошибки пробрасываются наружу (чтобы вызывающий откатил транзакцию),
        а не глотаются — иначе занятость будет занижена.
        """
        calendar_row = await self.execute(
            "SELECT max_events_per_hour FROM calendars WHERE id=?", (location,), fetchone=True
        )
        max_capacity = calendar_row[0] if calendar_row else courts.get(location, 1)

        now = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
        r = await self.execute(
            """SELECT COUNT(*) FROM pending_table
               WHERE location=? AND booking_date=? AND time_slot=? AND expires_at > ?""",
            (location, booking_date, time_slot, now), fetchone=True,
        )
        n_pending_table = r[0] if r else 0

        r = await self.execute(
            "SELECT COUNT(*) FROM pending_bookings WHERE location=? AND booking_date=? AND time_slots=?",
            (location, booking_date, time_slot), fetchone=True,
        )
        n_pending_bookings = r[0] if r else 0

        dts = self._slot_to_datetimes(booking_date, time_slot)
        if not dts:
            raise ValueError(f"Bad time_slot: {time_slot}")
        start_dt, end_dt = dts

        r = await self.execute(
            """SELECT COUNT(*) FROM single_events
               WHERE calendar_id=? AND start_datetime < ? AND end_datetime > ? AND status='confirmed'""",
            (location, end_dt, start_dt), fetchone=True,
        )
        n_single = r[0] if r else 0

        n_recurring = 0
        weekday = datetime.strptime(booking_date, "%Y-%m-%d").weekday()
        recurring_rows = await self.execute(
            "SELECT id, start_time, end_time, start_date, end_date FROM recurring_events WHERE calendar_id=? AND day_of_week=?",
            (location, weekday), fetchall=True,
        )
        if recurring_rows:
            cancelled_rows = await self.execute(
                """SELECT recurring_event_id FROM single_events
                   WHERE calendar_id=? AND start_datetime < ? AND end_datetime > ?
                     AND status='cancelled' AND recurring_event_id IS NOT NULL""",
                (location, end_dt, start_dt), fetchall=True,
            )
            cancelled_ids = {c[0] for c in cancelled_rows} if cancelled_rows else set()
            next_day = (datetime.strptime(booking_date, "%Y-%m-%d") + timedelta(days=1)).strftime("%Y-%m-%d")
            for re_id, r_start, r_end, r_sd, r_ed in recurring_rows:
                if re_id in cancelled_ids:
                    continue
                if (r_sd and booking_date < r_sd) or (r_ed and booking_date > r_ed):
                    continue
                r_start = r_start if len(r_start) == 8 else f"{r_start}:00"
                r_end = r_end if len(r_end) == 8 else f"{r_end}:00"
                re_start_dt = f"{booking_date} {r_start}"
                re_end_dt = f"{next_day} 00:00:00" if r_end == "00:00:00" else f"{booking_date} {r_end}"
                if re_start_dt < end_dt and re_end_dt > start_dt:
                    n_recurring += 1

        return n_pending_table + n_pending_bookings + n_single + n_recurring, max_capacity

    @serialized_transaction
    async def create_pending_multi(
        self,
        temporary_order_id: str,
        location: str,
        booking_date: str,
        time_slots: List[str],
        telegram_id: int,
        expires_at: str,
    ) -> dict:
        """
        Всё-или-ничего: либо созданы холды на ВСЕ слоты, либо ни одного.
        Возвращает {"ok": True} или {"ok": False, "reason": "occupied", "slot": ...}.
        Любая другая ошибка -> rollback + исключение.
        """
        conn = self.connection
        try:
            await self._begin_immediate(conn)
            for slot in time_slots:
                occupied, capacity = await self._slot_occupancy(location, booking_date, slot)
                if occupied >= capacity:
                    await conn.rollback()
                    return {"ok": False, "reason": "occupied", "slot": slot}
                await conn.execute(
                    """INSERT INTO pending_table
                           (temporary_order_id, location, booking_date, time_slot, telegram_id, expires_at)
                       VALUES (?, ?, ?, ?, ?, ?)""",
                    (temporary_order_id, location, booking_date, slot, telegram_id, expires_at),
                )
            await conn.commit()
            return {"ok": True}
        except Exception:
            await conn.rollback()
            logger.exception("create_pending_multi failed: order_id=%s", temporary_order_id)
            raise

    @serialized_transaction
    async def confirm_pending_booking(self, order_id: str, title: str) -> dict:
        """
        Атомарно: pending_table -> single_events + bookings, затем удаление холдов.
        Идемпотентно: повторный вызов вернёт {"status": "already"}.
        Возвращает {"status": "created" | "already" | "not_found"}.
        """
        conn = self.connection
        try:
            await self._begin_immediate(conn)

            async with conn.execute("SELECT 1 FROM bookings WHERE booking_id=? LIMIT 1", (order_id,)) as cur:
                if await cur.fetchone():
                    await conn.rollback()
                    return {"status": "already"}

            async with conn.execute(
                "SELECT location, booking_date, time_slot FROM pending_table WHERE temporary_order_id=?",
                (order_id,),
            ) as cur:
                holds = await cur.fetchall()
            if not holds:
                await conn.rollback()
                return {"status": "not_found"}

            for rec in holds:
                location = rec[0]
                date_str = rec[1]
                slot_time = rec[2]

                dts = self._slot_to_datetimes(date_str, slot_time)
                if dts:
                    await conn.execute(
                        """INSERT INTO single_events
                               (calendar_id, created_by, title, start_datetime, end_datetime, status)
                           VALUES (?, NULL, ?, ?, ?, 'confirmed')""",
                        (location, title, dts[0], dts[1]),
                    )

                async with conn.execute(
                    "SELECT price FROM price WHERE location=? AND time_slot=?", (location, slot_time)
                ) as cur:
                    prow = await cur.fetchone()
                price = prow[0] if prow else 0

                await conn.execute(
                    """INSERT INTO bookings
                           (telegram_id, location, booking_date, time_slot, screenshot_path, price, booking_id)
                       VALUES (?, ?, ?, ?, '', ?, ?)""",
                    (0, location, date_str, slot_time, price, order_id),
                )

            await conn.execute("DELETE FROM pending_table WHERE temporary_order_id=?", (order_id,))
            await conn.commit()
            return {"status": "created"}
        except Exception:
            await conn.rollback()
            logger.exception("confirm_pending_booking failed: order_id=%s", order_id)
            raise

    @serialized_transaction
    async def create_pending(
        self,
        slot_quantity: int,
        temporary_order_id: str,
        location: str,
        booking_date: str,
        time_slot: str,
        telegram_id: int,
        expires_at: str,
    ):
        """
        Атомарно создаёт временный холд (запись в pending_table).

        Защита от race conditions:
          - asyncio.Lock (через @serialized_transaction) — только 1 запрос одновременно
          - BEGIN IMMEDIATE — write-lock на уровне SQLite

        Проверяет 3 источника занятости:
          1. pending_table    — активные холды
          2. pending_bookings — старые pending-брони
          3. single_events    — подтверждённые брони из календаря

        slot_quantity принимается от клиента для каждого конкретного слота, 
        но ограничивается сверху значением из конфига (защита от подделки).

        Возвращает True если холд создан, 0 если слот занят, 0 при ошибке.
        """

        calendar_id = location
        calendar_row = await self.execute("SELECT max_events_per_hour FROM calendars WHERE id=?", (calendar_id,), fetchone=True)
        max_capacity = calendar_row[0] if calendar_row else courts.get(location, 1)

        try:
            await self._begin_immediate(self.connection)

            # 1. Активные холды в pending_table
            res_table = await self.execute(
                """
                SELECT COUNT(*) FROM pending_table
                WHERE location = ? AND booking_date = ? AND time_slot = ? AND expires_at > ?
                """,
                (location, booking_date, time_slot, datetime.now().strftime('%Y-%m-%d %H:%M:%S')),
                fetchone=True,
            )
            n_pending_table = res_table[0] if res_table else 0

            # 2. pending_bookings (старый механизм)
            res_bookings = await self.execute(
                "SELECT COUNT(*) FROM pending_bookings WHERE location = ? AND booking_date = ? AND time_slots = ?",
                (location, booking_date, time_slot),
                fetchone=True,
            )
            n_pending_bookings = res_bookings[0] if res_bookings else 0

            # 3. Подтверждённые брони из календаря (single_events + recurring_events) — источник правды
            n_single_events = 0
            n_recurring_events = 0
            if calendar_id is not None:
                # Слот формата "HH:MM-HH:MM" → парсим start/end
                parts = time_slot.split("-")
                start_str = parts[0]
                end_str = parts[1]
                start_dt = f"{booking_date} {start_str}:00"
                if end_str == "00:00":
                    dt_obj = datetime.strptime(booking_date, "%Y-%m-%d") + timedelta(days=1)
                    end_dt = f"{dt_obj.strftime('%Y-%m-%d')} 00:00:00"
                else:
                    end_dt = f"{booking_date} {end_str}:00"

                # a) Одиночные события (single_events)
                res_single = await self.execute(
                    """
                    SELECT COUNT(*) FROM single_events
                    WHERE calendar_id = ?
                      AND start_datetime < ?
                      AND end_datetime > ?
                      AND status IN ('confirmed')
                    """,
                    (calendar_id, end_dt, start_dt),
                    fetchone=True,
                )
                n_single_events = res_single[0] if res_single else 0

                # b) Повторяющиеся события (recurring_events)
                try:
                    weekday = datetime.strptime(booking_date, "%Y-%m-%d").weekday()
                    recurring_rows = await self.execute(
                        """
                        SELECT id, start_time, end_time, start_date, end_date FROM recurring_events
                        WHERE calendar_id = ? AND day_of_week = ?
                        """,
                        (calendar_id, weekday),
                        fetchall=True,
                    )
                    if recurring_rows:
                        cancelled_rows = await self.execute(
                            """
                            SELECT recurring_event_id FROM single_events
                            WHERE calendar_id = ?
                              AND start_datetime < ?
                              AND end_datetime > ?
                              AND status = 'cancelled'
                              AND recurring_event_id IS NOT NULL
                            """,
                            (calendar_id, end_dt, start_dt),
                            fetchall=True,
                        )
                        cancelled_ids = {r[0] for r in cancelled_rows} if cancelled_rows else set()

                        for re in recurring_rows:
                            re_id, r_start, r_end = re[0], re[1], re[2]
                            if re_id in cancelled_ids:
                                continue
                            if (re[3] and booking_date < re[3]) or (re[4] and booking_date > re[4]):
                                continue

                            r_start_fmt = r_start if len(r_start) == 8 else f"{r_start}:00"
                            r_end_fmt = r_end if len(r_end) == 8 else f"{r_end}:00"

                            re_start_dt = f"{booking_date} {r_start_fmt}"
                            if r_end_fmt == "00:00:00":
                                next_day = (datetime.strptime(booking_date, "%Y-%m-%d") + timedelta(days=1)).strftime("%Y-%m-%d")
                                re_end_dt = f"{next_day} 00:00:00"
                            else:
                                re_end_dt = f"{booking_date} {r_end_fmt}"

                            if re_start_dt < end_dt and re_end_dt > start_dt:
                                n_recurring_events += 1
                except Exception as ex:
                    logger.error("Error querying recurring_events in create_pending: %s", ex)

            total_occupied = n_pending_table + n_pending_bookings + n_single_events + n_recurring_events

            if total_occupied >= max_capacity:
                await self.connection.rollback()
                return 0

            await self.connection.execute(
                """INSERT INTO pending_table
                       (temporary_order_id, location, booking_date, time_slot, telegram_id, expires_at)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (temporary_order_id, location, booking_date, time_slot, telegram_id, expires_at),
            )
            await self.connection.commit()
            return True

        except aiosqlite.IntegrityError:
            await self.connection.rollback()
            return 0

        except Exception as exp:
            await self.connection.rollback()
            logger.exception(
                "Error while creating pending: telegram_id=%s, temporary_order_id=%s, exp=%s",
                telegram_id, temporary_order_id, exp,
            )
    @serialized_transaction
    async def create_pending_booking(self, booking_id: str, location: str, day: str, time_slot: str, telegram_id: int):
        sql = "INSERT INTO pending_bookings(booking_id, location, booking_date, time_slots, telegram_ID) VALUES (?, ?, ?, ?, ?)"
        params = (booking_id, location, day, time_slot, telegram_id)
        await self.execute(sql, parameters=params, commit=True)

    @serialized_transaction
    async def cancel_pending_by_order_id(self, temporary_order_id: str) -> None:
        """
        Удаляет все холды в pending_table для данного temporary_order_id.
        Используется для отката частично записанных слотов при ошибке создания брони.
        """
        await self.execute(
            "DELETE FROM pending_table WHERE temporary_order_id = ?",
            (temporary_order_id,),
            commit=True,
        )

    @serialized_transaction
    async def save_message_id(self, telegram_id: int, message_id: int, chat_id: int):
        sql = "INSERT INTO message_ids(telegram_id, message_id, chat_id) VALUES (?, ?, ?)"
        params = (telegram_id, message_id, chat_id)
        await self.execute(sql, parameters=params, commit=True)

    async def get_booked_slots(self, location: str, date_str: str) -> dict:
        """
        Возвращает список занятых time_slot для данной локации и даты.
        Учитывает как single_events, так и recurring_events (с учётом отмен).
        Разбивает события любой длительности (в т.ч. многочасовые) на 1-часовые слоты из TIME_SLOTS.
        pending_table учитывается отдельно через db.pendings().
        """
        from config.config import TIME_SLOTS

        calendar_id = location
        if not calendar_id:
            logger.warning("get_booked_slots: unknown location=%s", location)
            return {"max_quantity": 1, "slots": []}

        try:
            target_date = date_type.fromisoformat(date_str)
        except ValueError:
            logger.warning("get_booked_slots: invalid date_str=%s", date_str)
            return {"max_quantity": 1, "slots": []}

        from_str = f"{date_str} 00:00:00"
        to_str = f"{date_str} 23:59:59"

        active = await self.get_single_events_for_calendar(
            calendar_id, from_str, to_str, statuses=["confirmed", "pending_payment"]
        )
        cancelled = await self.get_single_events_for_calendar(
            calendar_id, from_str, to_str, statuses=["cancelled"]
        )
        cancelled_pairs = _build_cancelled_pairs(cancelled)
        recurring = await self.get_recurring_events_for_calendar(calendar_id)

        grid = _build_grid(active, cancelled_pairs, recurring, target_date, target_date)

        row = await self.execute("SELECT max_events_per_hour FROM calendars WHERE id=?", (calendar_id,), fetchone=True)
        max_quantity = row[0] if row else courts.get(location, 1)

        booked_slots = []
        for e in grid:
            try:
                e_start = datetime.fromisoformat(e["start_datetime"])
                e_end = datetime.fromisoformat(e["end_datetime"])
            except Exception:
                continue

            for slot in TIME_SLOTS:
                parts = slot.split("-")
                s_start_str, s_end_str = parts[0], parts[1]
                slot_start = datetime.fromisoformat(f"{date_str} {s_start_str}:00")
                if s_end_str == "00:00":
                    next_d = target_date + timedelta(days=1)
                    slot_end = datetime.fromisoformat(f"{next_d.isoformat()} 00:00:00")
                else:
                    slot_end = datetime.fromisoformat(f"{date_str} {s_end_str}:00")

                if e_start < slot_end and e_end > slot_start:
                    booked_slots.append(slot)

        return {
            "max_quantity": max_quantity,
            "slots": booked_slots
        }

    # ---------------------------------------------------------
    # Calendar DB
    # ---------------------------------------------------------

    async def check_calendar_exists(self, calendar_id: str) -> bool:
        row = await self.execute("SELECT id FROM calendars WHERE id=?", (calendar_id,), fetchone=True)
        return row is not None

    async def get_user(self, telegram_id: int) -> Optional[dict]:
        sql = "SELECT telegram_id, username, full_name, created_at FROM calendar_users WHERE telegram_id=?"
        params = (telegram_id,)
        try:
            row = await self.execute(sql, parameters=params, fetchone=True)
            if not row:
                return None
            return {
                "telegram_id": row[0],
                "username": row[1],
                "full_name": row[2],
                "created_at": row[3],
            }
        except Exception:
            logger.exception("get_user failed: telegram_id=%s", telegram_id)
            return None

    async def get_all_calendar_users(self) -> List[dict]:
        sql = "SELECT telegram_id, username, full_name, created_at FROM calendar_users"
        try:
            rows = await self.execute(sql, fetchall=True)
            if not rows:
                return []
            return [
                {
                    "telegram_id": r[0],
                    "username": r[1],
                    "full_name": r[2],
                    "created_at": r[3],
                }
                for r in rows
            ]
        except Exception:
            logger.exception("get_all_users failed")
            return []

    @serialized_transaction
    async def create_calendar_user(
            self,
            telegram_id: int,
            username: Optional[str],
            full_name: str,
    ) -> Optional[dict]:
        sql = "INSERT OR IGNORE INTO calendar_users (telegram_id, username, full_name) VALUES (?, ?, ?)"
        params = (telegram_id, username, full_name)
        try:
            await self.execute(sql, parameters=params, commit=True)
            return await self.get_user(telegram_id)
        except Exception:
            logger.exception("create_user failed: telegram_id=%s", telegram_id)
            return None

    @serialized_transaction
    async def delete_user(self, telegram_id: int) -> bool:
        sql = "DELETE FROM calendar_users WHERE telegram_id=?"
        params = (telegram_id,)
        try:
            await self.execute(sql, parameters=params, commit=True)
            return True
        except Exception:
            logger.exception("delete_user failed: telegram_id=%s", telegram_id)
            return False

    # ──────────────────────────────────────────────────────────────────────────
    #  CALENDARS
    # ──────────────────────────────────────────────────────────────────────────

    async def get_calendar(self, calendar_id: str) -> Optional[dict]:
        sql = "SELECT id, name, max_events_per_hour, created_at FROM calendars WHERE id=?"
        params = (calendar_id,)
        try:
            row = await self.execute(sql, parameters=params, fetchone=True)
            if not row:
                return None
            return {
                "id": row[0],
                "name": row[1],
                "max_events_per_hour": row[2],
                "created_at": row[3],
            }
        except Exception:
            logger.exception("get_calendar failed: calendar_id=%s", calendar_id)
            return None

    async def get_user_calendars(self, telegram_id: int) -> List[dict]:
        sql = """
            SELECT c.id, c.name, c.max_events_per_hour, c.created_at
            FROM calendars c
            JOIN calendar_members cm ON c.id = cm.calendar_id
            WHERE cm.telegram_id=?
        """
        params = (telegram_id,)
        try:
            rows = await self.execute(sql, parameters=params, fetchall=True)
            if not rows:
                return []
            return [
                {
                    "id": r[0],
                    "name": r[1],
                    "max_events_per_hour": r[2],
                    "created_at": r[3],
                }
                for r in rows
            ]
        except Exception:
            logger.exception("get_user_calendars failed: telegram_id=%s", telegram_id)
            return []

    @serialized_transaction
    async def create_calendar(
            self,
            id: str,
            name: str,
            max_events_per_hour: int = 1,
            owner_telegram_id: Optional[int] = None,
    ) -> Optional[dict]:
        existing = await self.get_calendar(id)
        if existing:
            return None

        try:
            await self.connection.execute(
                "INSERT INTO calendars (id, name, max_events_per_hour) VALUES (?, ?, ?)",
                (id, name, max_events_per_hour),
            )
            calendar_id = id

            if owner_telegram_id is not None:
                await self.connection.execute(
                    "INSERT OR IGNORE INTO calendar_members (calendar_id, telegram_id) VALUES (?, ?)",
                    (calendar_id, owner_telegram_id),
                )

            await self.connection.commit()
            return await self.get_calendar(calendar_id)
        except Exception:
            await self.connection.rollback()
            logger.exception("create_calendar failed: id=%s, name=%s", id, name)
            return None

    @serialized_transaction
    async def delete_calendar(self, calendar_id: str) -> bool:
        try:
            await self.connection.execute("DELETE FROM calendar_members WHERE calendar_id=?", (calendar_id,))
            await self.connection.execute("DELETE FROM single_events WHERE calendar_id=?", (calendar_id,))
            await self.connection.execute("DELETE FROM recurring_events WHERE calendar_id=?", (calendar_id,))
            await self.connection.execute("DELETE FROM calendars WHERE id=?", (calendar_id,))
            await self.connection.commit()
            return True
        except Exception:
            await self.connection.rollback()
            logger.exception("delete_calendar failed: calendar_id=%s", calendar_id)
            return False

    @serialized_transaction
    async def create_booking(
        self,
        telegram_id: int,
        location: str,
        booking_date: str,
        time_slot: str,
        screenshot_path: str = "",
        price: float = 0.0,
        booking_id: str | None = None,
        calendar_id: int = 0
    ):
        sql = """
        INSERT OR IGNORE INTO bookings (telegram_id, location, booking_date, time_slot, screenshot_path, price, booking_id, calendar_id)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """
        params = (telegram_id, location, booking_date, time_slot, screenshot_path, price, booking_id, calendar_id)
        await self.execute(sql, parameters=params, commit=True)


    @serialized_transaction
    async def update_calendar_capacity(
            self, calendar_id: str, max_events_per_hour: int
    ) -> Optional[dict]:
        sql = "UPDATE calendars SET max_events_per_hour=? WHERE id=?"
        params = (max_events_per_hour, calendar_id)
        try:
            await self.execute(sql, parameters=params, commit=True)
            return await self.get_calendar(calendar_id)
        except Exception:
            logger.exception("update_calendar_capacity failed: calendar_id=%s", calendar_id)
            return None

    # ──────────────────────────────────────────────────────────────────────────
    #  CALENDAR MEMBERS
    # ──────────────────────────────────────────────────────────────────────────

    async def check_member_access(self, calendar_id: str, telegram_id: int) -> bool:
        sql = "SELECT 1 FROM calendar_members WHERE calendar_id=? AND telegram_id=?"
        params = (calendar_id, telegram_id)
        try:
            row = await self.execute(sql, parameters=params, fetchone=True)
            return row is not None
        except Exception:
            logger.exception("check_member_access failed: calendar_id=%s, telegram_id=%s", calendar_id, telegram_id)
            return False

    async def get_calendar_members(self, calendar_id: str) -> List[dict]:
        sql = "SELECT calendar_id, telegram_id, role, COALESCE(notify_on_payment, 1) FROM calendar_members WHERE calendar_id=?"
        params = (calendar_id,)
        try:
            rows = await self.execute(sql, parameters=params, fetchall=True)
            if not rows:
                return []
            return [
                {"calendar_id": r[0], "telegram_id": r[1], "role": r[2], "notify_on_payment": bool(r[3])}
                for r in rows
            ]
        except Exception:
            logger.exception("get_calendar_members failed: calendar_id=%s", calendar_id)
            return []

    async def get_payment_notify_members(self, calendar_id: str) -> List[int]:
        rows = await self.execute(
            "SELECT telegram_id FROM calendar_members WHERE calendar_id=? AND COALESCE(notify_on_payment, 1) = 1",
            (calendar_id,), fetchall=True,
        )
        return [r[0] for r in rows] if rows else []

    @serialized_transaction
    async def set_member_payment_notify(self, calendar_id: str, telegram_id: int, enabled: bool) -> bool:
        cursor = await self.connection.execute(
            "UPDATE calendar_members SET notify_on_payment = ? WHERE calendar_id = ? AND telegram_id = ?",
            (1 if enabled else 0, calendar_id, telegram_id),
        )
        await self.connection.commit()
        return cursor.rowcount > 0

    @serialized_transaction
    async def add_member(self, calendar_id: str, telegram_id: int, role: str = "trainer") -> Optional[dict]:
        try:
            await self.connection.execute(
                """
                INSERT INTO calendar_members (calendar_id, telegram_id, role)
                VALUES (?, ?, ?)
                ON CONFLICT(calendar_id, telegram_id) DO UPDATE SET role=excluded.role
                """,
                (calendar_id, telegram_id, role),
            )
            await self.connection.commit()
            return {"calendar_id": calendar_id, "telegram_id": telegram_id, "role": role}
        except Exception:
            logger.exception("add_member failed: calendar_id=%s, telegram_id=%s", calendar_id, telegram_id)
            return None

    async def get_member_role(self, calendar_id: str, telegram_id: int) -> Optional[str]:
        """Возвращает роль пользователя в календаре: 'admin', 'trainer' или None."""
        sql = "SELECT role FROM calendar_members WHERE calendar_id=? AND telegram_id=?"
        try:
            row = await self.execute(sql, (calendar_id, telegram_id), fetchone=True)
            return row[0] if row else None
        except Exception:
            logger.exception("get_member_role failed: calendar_id=%s, telegram_id=%s", calendar_id, telegram_id)
            return None

    async def get_monthly_stats(self, calendar_id: str, from_date: str, to_date: str) -> dict:
        """
        Возвращает статистику заработков за период из таблицы bookings.
        from_date / to_date — строки 'YYYY-MM-DD'.
        """
        try:
            rows = await self.execute(
                """
                SELECT booking_date, COUNT(*) as bookings_count, COALESCE(SUM(price), 0) as total_earned
                FROM bookings
                WHERE location = ? AND booking_date BETWEEN ? AND ?
                GROUP BY booking_date
                ORDER BY booking_date
                """,
                (calendar_id, from_date, to_date),
                fetchall=True,
            )
            daily = [
                {"date": r[0], "bookings_count": r[1], "total_earned": r[2]}
                for r in (rows or [])
            ]
            total_bookings = sum(d["bookings_count"] for d in daily)
            total_earned = sum(d["total_earned"] for d in daily)
            return {
                "from_date": from_date,
                "to_date": to_date,
                "total_bookings": total_bookings,
                "total_earned": total_earned,
                "daily": daily,
            }
        except Exception:
            logger.exception("get_monthly_stats failed: calendar_id=%s", calendar_id)
            return {"from_date": from_date, "to_date": to_date, "total_bookings": 0, "total_earned": 0, "daily": []}

    @serialized_transaction
    async def remove_member(self, calendar_id: int, telegram_id: int) -> bool:
        sql = "DELETE FROM calendar_members WHERE calendar_id=? AND telegram_id=?"
        params = (calendar_id, telegram_id)
        try:
            await self.execute(sql, parameters=params, commit=True)
            return True
        except Exception:
            logger.exception("remove_member failed: calendar_id=%s, telegram_id=%s", calendar_id, telegram_id)
            return False

    # ──────────────────────────────────────────────────────────────────────────
    #  SINGLE EVENTS
    # ──────────────────────────────────────────────────────────────────────────

    async def get_single_event(self, event_id: int) -> Optional[dict]:
        sql = """
            SELECT id, calendar_id, created_by, title,
                   start_datetime, end_datetime, status, recurring_event_id, created_at
            FROM single_events WHERE id=?
        """
        params = (event_id,)
        try:
            row = await self.execute(sql, parameters=params, fetchone=True)
            if not row:
                return None
            return {
                "id": row[0],
                "calendar_id": row[1],
                "created_by": row[2],
                "title": row[3],
                "start_datetime": row[4],
                "end_datetime": row[5],
                "status": row[6],
                "recurring_event_id": row[7],
                "created_at": row[8],
            }
        except Exception:
            logger.exception("get_single_event failed: event_id=%s", event_id)
            return None

    @serialized_transaction
    async def update_single_event(self, event_id: int, start_datetime: str, end_datetime: str, title: Optional[str] = None):
        if title:
            sql = "UPDATE single_events SET start_datetime=?, end_datetime=?, title=? WHERE id=?"
            params = (start_datetime, end_datetime, title, event_id)
        else:
            sql = "UPDATE single_events SET start_datetime=?, end_datetime=? WHERE id=?"
            params = (start_datetime, end_datetime, event_id)
            
        await self.execute(sql, parameters=params, commit=True)
        return await self.get_single_event(event_id)

    @serialized_transaction
    async def delete_single_event(self, event_id: int) -> bool:
        sql = "DELETE FROM single_events WHERE id=?"
        await self.execute(sql, parameters=(event_id,), commit=True)
        return True

    async def get_single_events_for_calendar(
            self,
            calendar_id: str,
            from_dt: str,
            to_dt: str,
            statuses: Optional[List[str]] = None,
    ) -> List[dict]:
        """
        from_dt / to_dt — строки в формате 'YYYY-MM-DD HH:MM:SS'.
        statuses — опциональный список статусов (напр. ['confirmed', 'pending_payment']).
        """
        try:
            if statuses:
                placeholders = ", ".join("?" * len(statuses))
                sql = f"""
                    SELECT id, calendar_id, created_by, title,
                           start_datetime, end_datetime, status, recurring_event_id, created_at
                    FROM single_events
                    WHERE calendar_id=? AND start_datetime<? AND end_datetime>?
                      AND status IN ({placeholders})
                """
                params = (calendar_id, to_dt, from_dt, *statuses)
            else:
                sql = """
                    SELECT id, calendar_id, created_by, title,
                           start_datetime, end_datetime, status, recurring_event_id, created_at
                    FROM single_events
                    WHERE calendar_id=? AND start_datetime<? AND end_datetime>?
                """
                params = (calendar_id, to_dt, from_dt)

            lst = []
            pending_table_sql = "SELECT * FROM pending_table WHERE booking_date BETWEEN ? AND ? AND location = ? AND expires_at > ?"
            pendinds_params = (from_dt[:10], to_dt[:10], calendar_id, datetime.now().strftime('%Y-%m-%d %H:%M:%S'))
            pending_table = await self.execute(pending_table_sql, parameters=pendinds_params, fetchall=True)

            pending_bookings_sql = "SELECT * FROM pending_bookings WHERE booking_date BETWEEN ? AND ? AND location = ?"
            pending_bookings_params = (from_dt[:10], to_dt[:10], calendar_id)
            pending_bookings = await self.execute(pending_bookings_sql, parameters=pending_bookings_params, fetchall=True)

            if pending_table:
                for pending in pending_table:
                    lst.append(
                        {
                            "id": pending[5],
                            "calendar_id": calendar_id,
                            "created_by": 0,
                            "title": f"Пользователь думает...",
                            "start_datetime": f"{pending[1]} {pending[2][:5]}:00",
                            "end_datetime": f"{pending[1]} {pending[2][6:]}:00",
                            "status": "pending",
                            "recurring_event_id": 0,
                            "created_at": 0,
                        }
                    )

            if pending_bookings:
                for pending in pending_bookings:
                    lst.append(
                        {
                            "id": pending[0],
                            "calendar_id": calendar_id,
                            "created_by": 0,
                            "title": f"{pending[0]} ждет подтверждения от админа",
                            "start_datetime": f"{pending[2]} {pending[3][:5]}:00",
                            "end_datetime": f"{pending[2]} {pending[3][6:]}:00",
                            "status": "pending",
                            "recurring_event_id": 0,
                            "created_at": 0,
                        }
                    )

            rows = await self.execute(sql, parameters=params, fetchall=True)
            return_rows = []
            if rows:
                return_rows = [
                    {
                        "id": r[0],
                        "calendar_id": r[1],
                        "created_by": r[2],
                        "title": r[3],
                        "start_datetime": r[4],
                        "end_datetime": r[5],
                        "status": r[6],
                        "recurring_event_id": r[7],
                        "created_at": r[8],
                    }
                    for r in rows
                ]
            
            final = return_rows + lst
            if not final:
                return []
            return sorted(final, key=lambda x: x["start_datetime"])
        except Exception:
            logger.exception("get_single_events_for_calendar failed: calendar_id=%s", calendar_id)
            return []

    @serialized_transaction
    async def create_single_event(
            self,
            calendar_id: str,
            created_by: Optional[int],
            title: str,
            start_datetime: str,
            end_datetime: str,
            status: str,
            recurring_event_id: Optional[int] = None,
    ) -> Optional[dict]:
        """start_datetime / end_datetime — строки 'YYYY-MM-DD HH:MM:SS'."""
        try:
            # Гарантируем существование записи в calendars для этого calendar_id
            await self.connection.execute(
                "INSERT OR IGNORE INTO calendars (id, name, max_events_per_hour) VALUES (?, ?, ?)",
                (calendar_id, f"Корт {calendar_id}", courts.get(calendar_id, 1)),
            )

            # Гарантируем существование записи в calendar_users для created_by (если указан)
            if created_by:
                await self.connection.execute(
                    "INSERT OR IGNORE INTO calendar_users (telegram_id, username, full_name) VALUES (?, ?, ?)",
                    (created_by, "", "User"),
                )
            else:
                created_by = None

            if recurring_event_id:
                async with self.connection.execute("SELECT id FROM recurring_events WHERE id=?", (recurring_event_id,)) as cursor:
                    rec_row = await cursor.fetchone()
                if not rec_row:
                    recurring_event_id = None

            sql = """
                INSERT INTO single_events
                    (calendar_id, created_by, title, start_datetime, end_datetime, status, recurring_event_id)
                VALUES (?, ?, ?, ?, ?, ?, ?)
            """
            params = (calendar_id, created_by, title, start_datetime, end_datetime, status, recurring_event_id)
            await self.connection.execute(sql, params)
            await self.connection.commit()

            row = await self.execute("SELECT last_insert_rowid()", fetchone=True)
            return await self.get_single_event(row[0])
        except Exception:
            await self.connection.rollback()
            logger.exception("create_single_event failed: calendar_id=%s", calendar_id)
            return None

    async def get_recurring_events_for_calendar(
            self,
            calendar_id: str,
            days_of_week: Optional[List[int]] = None,
    ) -> List[dict]:
        try:
            if days_of_week is not None:
                placeholders = ", ".join("?" * len(days_of_week))
                sql = f"""
                    SELECT id, calendar_id, created_by, title,
                           day_of_week, start_time, end_time, created_at, start_date, end_date
                    FROM recurring_events
                    WHERE calendar_id=? AND day_of_week IN ({placeholders})
                """
                params = (calendar_id, *days_of_week)
            else:
                sql = """
                    SELECT id, calendar_id, created_by, title,
                           day_of_week, start_time, end_time, created_at, start_date, end_date
                    FROM recurring_events WHERE calendar_id=?
                """
                params = (calendar_id,)

            rows = await self.execute(sql, parameters=params, fetchall=True)
            if not rows:
                return []
            return [
                {
                    "id": r[0],
                    "calendar_id": r[1],
                    "created_by": r[2],
                    "title": r[3],
                    "day_of_week": r[4],
                    "start_time": r[5],
                    "end_time": r[6],
                    "created_at": r[7],
                    "start_date": r[8],
                    "end_date": r[9],
                }
                for r in rows
            ]
        except Exception:
            logger.exception("get_recurring_events_for_calendar failed: calendar_id=%s", calendar_id)
            return []

    async def get_recurring_event(self, event_id: int) -> Optional[dict]:
        sql = """
            SELECT id, calendar_id, created_by, title,
                   day_of_week, start_time, end_time, created_at, start_date, end_date
            FROM recurring_events WHERE id=?
        """
        try:
            row = await self.execute(sql, (event_id,), fetchone=True)
            if not row:
                return None
            return {
                "id": row[0],
                "calendar_id": row[1],
                "created_by": row[2],
                "title": row[3],
                "day_of_week": row[4],
                "start_time": row[5],
                "end_time": row[6],
                "created_at": row[7],
                "start_date": row[8],
                "end_date": row[9],
            }
        except Exception:
            logger.exception("get_recurring_event failed: event_id=%s", event_id)
            return None

    @serialized_transaction
    async def create_recurring_event(
            self,
            calendar_id: str,
            created_by: Optional[int],
            title: str,
            day_of_week: int,
            start_time: str,
            end_time: str,
    ) -> Optional[dict]:
        """start_time / end_time — строки 'HH:MM:SS'."""
        try:
            await self.connection.execute(
                "INSERT OR IGNORE INTO calendars (id, name, max_events_per_hour) VALUES (?, ?, ?)",
                (calendar_id, f"Корт {calendar_id}", courts.get(calendar_id, 1)),
            )
            if created_by:
                await self.connection.execute(
                    "INSERT OR IGNORE INTO calendar_users (telegram_id, username, full_name) VALUES (?, ?, ?)",
                    (created_by, "", "User"),
                )
            else:
                created_by = None

            sql = """
                INSERT INTO recurring_events
                    (calendar_id, created_by, title, day_of_week, start_time, end_time)
                VALUES (?, ?, ?, ?, ?, ?)
            """
            params = (calendar_id, created_by, title, day_of_week, start_time, end_time)
            await self.connection.execute(sql, params)
            await self.connection.commit()

            row = await self.execute("SELECT last_insert_rowid()", fetchone=True)
            return await self.get_recurring_event(row[0])
        except Exception:
            await self.connection.rollback()
            logger.exception("create_recurring_event failed: calendar_id=%s", calendar_id)
            return None

    @serialized_transaction
    async def create_recurring_events_bulk(
            self,
            calendar_id: str,
            created_by: int,
            title: str,
            days_of_week: List[int],
            start_time: str,
            end_time: str,
            start_date: Optional[str] = None,
            end_date: Optional[str] = None,
    ) -> List[dict]:
        """Создать события для нескольких дней недели в одном коммите."""
        sql = """
            INSERT INTO recurring_events
                (calendar_id, created_by, title, day_of_week, start_time, end_time, start_date, end_date)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """
        try:
            ids = []
            for day in days_of_week:
                await self.connection.execute(sql, (calendar_id, created_by, title, day, start_time, end_time, start_date, end_date))
                cursor = await self.connection.execute("SELECT last_insert_rowid()")
                row = await cursor.fetchone()
                ids.append(row[0])
            await self.connection.commit()

            result = []
            for event_id in ids:
                event = await self.get_recurring_event(event_id)
                if event:
                    result.append(event)
            return result
        except Exception:
            await self.connection.rollback()
            logger.exception("create_recurring_events_bulk failed: calendar_id=%s", calendar_id)
            return []

    @serialized_transaction
    async def delete_recurring_event(self, event_id: int) -> bool:
        sql = "DELETE FROM recurring_events WHERE id=?"
        params = (event_id,)
        try:
            await self.execute(sql, parameters=params, commit=True)
            return True
        except Exception:
            logger.exception("delete_recurring_event failed: event_id=%s", event_id)
            return False

    @serialized_transaction
    async def cancel_recurring_instance(
            self,
            recurring_event_id: int,
            cancel_date: str,
            created_by: int,
    ) -> Optional[dict]:
        try:
            rec = await self.get_recurring_event(recurring_event_id)
            if not rec:
                return None

            dt = datetime.strptime(cancel_date, "%Y-%m-%d")
            if dt.weekday() != rec["day_of_week"]:
                return None

            start_dt = f"{cancel_date} {rec['start_time']}"
            end_dt = f"{cancel_date} {rec['end_time']}"

            sql = """
                INSERT INTO single_events
                    (calendar_id, created_by, title, start_datetime, end_datetime, status, recurring_event_id)
                VALUES (?, ?, ?, ?, ?, 'cancelled', ?)
            """
            params = (rec["calendar_id"], created_by, rec["title"], start_dt, end_dt, recurring_event_id)
            await self.execute(sql, parameters=params, commit=True)

            row = await self.execute("SELECT last_insert_rowid()", fetchone=True)
            return await self.get_single_event(row[0])
        except Exception:
            logger.exception("cancel_recurring_instance failed: recurring_event_id=%s", recurring_event_id)
            return None


    # ──────────────────────────────────────────────────────────────────────────
    #  OVERRIDES (переименование одного слота серии) и ПАКЕТНЫЕ БРОНИ
    # ──────────────────────────────────────────────────────────────────────────

    @serialized_transaction
    async def set_instance_title_override(
            self, recurring_event_id: int, date_str: str, title: str, created_by: Optional[int]
    ) -> bool:
        try:
            await self.connection.execute(
                """
                INSERT INTO recurring_event_overrides (recurring_event_id, date, title, created_by)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(recurring_event_id, date) DO UPDATE SET title=excluded.title
                """,
                (recurring_event_id, date_str, title, created_by),
            )
            await self.connection.commit()
            return True
        except Exception:
            await self.connection.rollback()
            logger.exception("set_instance_title_override failed: id=%s date=%s", recurring_event_id, date_str)
            return False

    @serialized_transaction
    async def delete_instance_override(self, recurring_event_id: int, date_str: str) -> bool:
        """True если override существовал и удалён."""
        try:
            cursor = await self.connection.execute(
                "DELETE FROM recurring_event_overrides WHERE recurring_event_id=? AND date=?",
                (recurring_event_id, date_str),
            )
            await self.connection.commit()
            return cursor.rowcount > 0
        except Exception:
            await self.connection.rollback()
            logger.exception("delete_instance_override failed")
            return False

    async def get_overrides_for_calendar(self, calendar_id: str, from_date: str, to_date: str) -> dict:
        """Возвращает {(recurring_event_id, 'YYYY-MM-DD'): title} за период."""
        try:
            rows = await self.execute(
                """
                SELECT o.recurring_event_id, o.date, o.title
                FROM recurring_event_overrides o
                JOIN recurring_events r ON r.id = o.recurring_event_id
                WHERE r.calendar_id=? AND o.date BETWEEN ? AND ?
                """,
                parameters=(calendar_id, from_date, to_date),
                fetchall=True,
            )
            return {(r[0], r[1]): r[2] for r in rows} if rows else {}
        except Exception:
            logger.exception("get_overrides_for_calendar failed: calendar_id=%s", calendar_id)
            return {}

    @serialized_transaction
    async def create_single_events_bulk(
            self,
            calendar_id: str,
            created_by: Optional[int],
            title: str,
            intervals: List[Tuple[str, str]],
            status: str = "confirmed",
    ) -> List[dict]:
        """Создать много одиночных событий одним коммитом. intervals — [(start, end)] 'YYYY-MM-DD HH:MM:SS'."""
        try:
            if created_by:
                await self.connection.execute(
                    "INSERT OR IGNORE INTO calendar_users (telegram_id, username, full_name) VALUES (?, ?, ?)",
                    (created_by, "", "User"),
                )
            else:
                created_by = None
            ids = []
            for start_dt, end_dt in intervals:
                cursor = await self.connection.execute(
                    """INSERT INTO single_events
                       (calendar_id, created_by, title, start_datetime, end_datetime, status, recurring_event_id)
                       VALUES (?, ?, ?, ?, ?, ?, NULL)""",
                    (calendar_id, created_by, title, start_dt, end_dt, status),
                )
                ids.append(cursor.lastrowid)
            await self.connection.commit()
            result = []
            for i in ids:
                ev = await self.get_single_event(i)
                if ev:
                    result.append(ev)
            return result
        except Exception:
            await self.connection.rollback()
            logger.exception("create_single_events_bulk failed: calendar_id=%s", calendar_id)
            return []

    # ──────────────────────────────────────────────────────────────────────────
    #  ПОИСК и ДНЕВНОЙ ОТЧЁТ ПО БРОНЯМ (только чтение)
    # ──────────────────────────────────────────────────────────────────────────

    async def get_single_events_for_search(self, calendar_id: str, from_dt: str) -> List[dict]:
        """Не отменённые одиночные события (не слоты серий), которые заканчиваются после from_dt."""
        try:
            rows = await self.execute(
                """
                SELECT id, title, start_datetime, end_datetime, status
                FROM single_events
                WHERE calendar_id=? AND end_datetime > ?
                  AND status IN ('confirmed', 'pending_payment')
                  AND recurring_event_id IS NULL
                ORDER BY start_datetime
                """,
                parameters=(calendar_id, from_dt),
                fetchall=True,
            )
            return [
                {"id": r[0], "title": r[1], "start_datetime": r[2], "end_datetime": r[3], "status": r[4]}
                for r in (rows or [])
            ]
        except Exception:
            logger.exception("get_single_events_for_search failed: calendar_id=%s", calendar_id)
            return []

    async def get_day_bookings(self, calendar_id: str, date_str: str) -> List[dict]:
        """
        Строки таблицы bookings за дату и локацию (по одной на слот) + имя/номер из users.
        Для PlayOn (telegram_id=0) номер берётся из названия события 'PlayOn - <номер>' в single_events
        (связи между bookings и single_events у PlayOn нет — сопоставление по слоту и порядку создания).
        """
        cols = await self.execute("PRAGMA table_info(bookings)", fetchall=True)
        has_booking_id = any(c[1] == "booking_id" for c in (cols or []))
        booking_id_expr = "b.booking_id" if has_booking_id else "NULL"
        rows = await self.execute(
            f"""
            SELECT b.rowid, b.telegram_id, b.time_slot, COALESCE(b.price, 0), {booking_id_expr},
                   u.name, u.number
            FROM bookings b
            LEFT JOIN users u ON u.id = b.telegram_id
            WHERE b.location=? AND b.booking_date=?
            ORDER BY b.time_slot, b.rowid
            """,
            parameters=(calendar_id, date_str),
            fetchall=True,
        )

        playon_titles = {}
        ev_rows = await self.execute(
            """
            SELECT start_datetime, end_datetime, title FROM single_events
            WHERE calendar_id=? AND start_datetime >= ? AND start_datetime <= ?
              AND title LIKE 'PlayOn - %'
            ORDER BY id
            """,
            parameters=(calendar_id, f"{date_str} 00:00:00", f"{date_str} 23:59:59"),
            fetchall=True,
        )
        for s, e, title in (ev_rows or []):
            playon_titles.setdefault((s, e), []).append(title[len("PlayOn - "):])

        result = []
        for rowid, tg_id, slot, price, booking_id, name, number in (rows or []):
            if tg_id == 0 and not number:
                dts = self._slot_to_datetimes(date_str, slot)
                titles = playon_titles.get(dts) if dts else None
                if titles:
                    number = titles.pop(0)
            result.append({
                "rowid": rowid, "telegram_id": tg_id, "time_slot": slot, "price": price,
                "booking_id": booking_id, "name": name, "number": number,
            })
        return result
    # ──────────────────────────────────────────────────────────────────────────
    #  STATS
    # ──────────────────────────────────────────────────────────────────────────

    async def get_calendar_stats(self, calendar_id: str) -> dict:
        """Статистика: активные, отменённые, кол-во повторяющихся серий."""
        try:
            active_row = await self.execute(
                "SELECT COUNT(*) FROM single_events WHERE calendar_id=? AND status IN ('confirmed', 'pending_payment')",
                parameters=(calendar_id,),
                fetchone=True,
            )
            cancelled_row = await self.execute(
                "SELECT COUNT(*) FROM single_events WHERE calendar_id=? AND status='cancelled'",
                parameters=(calendar_id,),
                fetchone=True,
            )
            recurring_row = await self.execute(
                "SELECT COUNT(*) FROM recurring_events WHERE calendar_id=?",
                parameters=(calendar_id,),
                fetchone=True,
            )
            return {
                "calendar_id": calendar_id,
                "active_single_events": active_row[0] if active_row else 0,
                "cancelled_events": cancelled_row[0] if cancelled_row else 0,
                "recurring_series": recurring_row[0] if recurring_row else 0,
            }
        except Exception:
            logger.exception("get_calendar_stats failed: calendar_id=%s", calendar_id)
            return {
                "calendar_id": calendar_id,
                "active_single_events": 0,
                "cancelled_events": 0,
                "recurring_series": 0,
            }

    async def get_events_on_date(self, calendar_id: str, target_date: str) -> dict:
        """
        Все активные события на конкретную дату.
        target_date — строка 'YYYY-MM-DD'.

        Возвращает: {"date": ..., "single_events": [...], "recurring_instances": [...]}
        """
        try:
            from_dt = f"{target_date} 00:00:00"
            to_dt = f"{target_date} 23:59:59"

            # Одиночные (confirmed / pending_payment)
            single_rows = await self.execute(
                """
                SELECT id, calendar_id, created_by, title,
                       start_datetime, end_datetime, status, recurring_event_id, created_at
                FROM single_events
                WHERE calendar_id=? AND start_datetime>=? AND end_datetime<=?
                  AND status IN ('confirmed', 'pending_payment')
                """,
                parameters=(calendar_id, from_dt, to_dt),
                fetchall=True,
            )

            # Отменённые экземпляры повторяющихся (чтобы исключить из виртуальных)
            cancelled_rows = await self.execute(
                """
                SELECT recurring_event_id FROM single_events
                WHERE calendar_id=? AND start_datetime>=? AND end_datetime<=?
                  AND status='cancelled' AND recurring_event_id IS NOT NULL
                """,
                parameters=(calendar_id, from_dt, to_dt),
                fetchall=True,
            )
            cancelled_ids = {r[0] for r in cancelled_rows} if cancelled_rows else set()

            # Повторяющиеся на нужный день недели (0=Пн, 6=Вс)
            weekday = datetime.strptime(target_date, "%Y-%m-%d").weekday()
            recurring_rows = await self.execute(
                """
                SELECT id, title, start_time, end_time
                FROM recurring_events
                WHERE calendar_id=? AND day_of_week=?
                """,
                parameters=(calendar_id, weekday),
                fetchall=True,
            )

            recurring_instances = [
                {
                    "recurring_event_id": r[0],
                    "title": r[1],
                    "start_datetime": f"{target_date} {r[2]}",
                    "end_datetime": f"{target_date} {r[3]}",
                    "status": "confirmed",
                    "type": "recurring_instance",
                }
                for r in (recurring_rows or [])
                if r[0] not in cancelled_ids
            ]

            return {
                "date": target_date,
                "single_events": [
                    {
                        "id": r[0],
                        "calendar_id": r[1],
                        "created_by": r[2],
                        "title": r[3],
                        "start_datetime": r[4],
                        "end_datetime": r[5],
                        "status": r[6],
                        "recurring_event_id": r[7],
                        "created_at": r[8],
                    }
                    for r in (single_rows or [])
                ],
                "recurring_instances": recurring_instances,
            }
        except Exception:
            logger.exception("get_events_on_date failed: calendar_id=%s, target_date=%s", calendar_id, target_date)
            return {"date": target_date, "single_events": [], "recurring_instances": []}

    # ==================================================================
    # Платежи (Click / Payme)
    # Каждый публичный метод — одна атомарная транзакция под общим lock
    # (@serialized_transaction + BEGIN IMMEDIATE). Приватные _pay_* / _payme_* / _click_*
    # транзакцию не открывают — вызывать только изнутри таких методов.
    # ==================================================================

    _PAYMENT_SCHEMA = """
    CREATE TABLE IF NOT EXISTS payment_orders (
        order_id     TEXT PRIMARY KEY,
        order_type   TEXT NOT NULL DEFAULT 'booking',
        provider     TEXT NOT NULL,
        telegram_id  INTEGER NOT NULL,
        location     TEXT NOT NULL,
        booking_date TEXT NOT NULL,
        time_slots   TEXT NOT NULL,
        event_ids    TEXT NOT NULL,
        amount       INTEGER NOT NULL,
        status       TEXT NOT NULL DEFAULT 'paid' CHECK (status IN ('paid', 'cancelled')),
        paid_at      INTEGER NOT NULL,
        cancelled_at INTEGER
    );

    CREATE TABLE IF NOT EXISTS click_payments (
        id               INTEGER PRIMARY KEY AUTOINCREMENT,
        click_trans_id   INTEGER NOT NULL UNIQUE,
        click_paydoc_id  INTEGER,
        order_type       TEXT NOT NULL DEFAULT 'booking',
        order_id         TEXT NOT NULL,
        amount           INTEGER NOT NULL,
        state            TEXT NOT NULL DEFAULT 'prepared'
                         CHECK (state IN ('prepared', 'completed', 'cancelled', 'reversing', 'reversed')),
        click_error      INTEGER,
        click_error_note TEXT,
        reversal_error   TEXT,
        reversal_reason  TEXT,
        created_at       INTEGER NOT NULL,
        completed_at     INTEGER,
        cancelled_at     INTEGER,
        reversed_at      INTEGER
    );
    CREATE INDEX IF NOT EXISTS idx_click_payments_order ON click_payments (order_type, order_id);
    CREATE UNIQUE INDEX IF NOT EXISTS uq_click_payments_paid_order
        ON click_payments (order_type, order_id) WHERE state IN ('completed', 'reversing');

    CREATE TABLE IF NOT EXISTS payme_payments (
        id           INTEGER PRIMARY KEY AUTOINCREMENT,
        payme_id     TEXT NOT NULL UNIQUE,
        payme_time   INTEGER NOT NULL,
        order_type   TEXT NOT NULL DEFAULT 'booking',
        order_id     TEXT NOT NULL,
        account      TEXT NOT NULL,
        amount       INTEGER NOT NULL,
        state        INTEGER NOT NULL DEFAULT 1,
        reason       INTEGER,
        create_time  INTEGER NOT NULL,
        perform_time INTEGER NOT NULL DEFAULT 0,
        cancel_time  INTEGER NOT NULL DEFAULT 0
    );
    CREATE INDEX IF NOT EXISTS idx_payme_payments_order ON payme_payments (order_type, order_id);
    CREATE INDEX IF NOT EXISTS idx_payme_payments_time ON payme_payments (payme_time);
    CREATE UNIQUE INDEX IF NOT EXISTS uq_payme_payments_active_order
        ON payme_payments (order_type, order_id) WHERE state IN (1, 2);
    """

    _PAYME_COLUMNS = (
        "id, payme_id, payme_time, order_type, order_id, account, amount, "
        "state, reason, create_time, perform_time, cancel_time"
    )
    _CLICK_COLUMNS = "id, click_trans_id, click_paydoc_id, order_type, order_id, amount, state"

    async def create_payment_tables(self) -> None:
        """Идемпотентно создаёт таблицы платёжных систем (вызывается из connect)."""
        for statement in self._PAYMENT_SCHEMA.split(";"):
            if statement.strip():
                await self.connection.execute(statement)
        await self.connection.commit()

    # ---------- Заказ (pending_table) — приватные помощники ----------

    async def _pay_load_order(self, order_id: str) -> Optional[dict]:
        """Заказ из pending_table с суммой по таблице price. None — заказа нет или нет цены на слот."""
        rows = await self.execute(
            """SELECT location, booking_date, time_slot, telegram_id, expires_at
               FROM pending_table WHERE temporary_order_id = ? ORDER BY time_slot""",
            (order_id,), fetchall=True,
        )
        if not rows:
            return None

        amount = 0
        for location, booking_date, time_slot, _, _ in rows:
            price_info = await self._effective_slot_price(location, booking_date, time_slot)
            if price_info is None:
                logger.warning("No price for order=%s location=%s slot=%s", order_id, location, time_slot)
                return None
            amount += price_info["effective_price"]

        try:
            telegram_id = int(rows[0][3])
        except (TypeError, ValueError):
            return None
        return {
            "order_id": order_id,
            "telegram_id": telegram_id,
            "location": rows[0][0],
            "booking_date": rows[0][1],
            "time_slots": [row[2] for row in rows],
            "amount": amount,
            "expires_at": max(row[4] for row in rows),
        }

    async def _pay_order_status(self, order_id: str) -> Tuple[str, Optional[dict]]:
        """('paid' | 'not_found' | 'expired' | 'payable', заказ)."""
        paid = await self.execute(
            "SELECT 1 FROM payment_orders WHERE order_id = ? AND status = 'paid'", (order_id,), fetchone=True
        )
        if paid:
            return "paid", None
        order = await self._pay_load_order(order_id)
        if order is None:
            return "not_found", None
        if order["expires_at"] <= datetime.now().strftime("%Y-%m-%d %H:%M:%S"):
            return "expired", order
        return "payable", order

    async def _pay_confirm_booking(self, order_id: str, provider: str, now_ms: int) -> Tuple[str, Optional[dict]]:
        """
        Оплаченный заказ -> single_events + bookings + payment_orders, холды удаляются.
        Возвращает ('ok', бронь) либо (статус-причина, None): 'paid' | 'not_found' | 'slots_taken'.
        Все проверки идут до записей. Холд мог истечь за время оплаты, поэтому занятость слотов
        перепроверяется (свой неистёкший холд из подсчёта исключается).
        """
        status, order = await self._pay_order_status(order_id)
        if status == "paid" or order is None:
            return status, None

        own_active_hold = 1 if status == "payable" else 0
        for slot in order["time_slots"]:
            occupied, capacity = await self._slot_occupancy(order["location"], order["booking_date"], slot)
            if occupied - own_active_hold >= capacity:
                return "slots_taken", None

        user = await self.execute(
            "SELECT number, username FROM users WHERE id = ?", (order["telegram_id"],), fetchone=True
        )
        title = f"{user[1]} | {user[0]} | Click" if user else f"Booking #{order_id} | Click"

        event_ids = []
        for slot in order["time_slots"]:
            start_dt, end_dt = self._slot_to_datetimes(order["booking_date"], slot)
            cursor = await self.connection.execute(
                """INSERT INTO single_events (calendar_id, created_by, title, start_datetime, end_datetime, status)
                   VALUES (?, NULL, ?, ?, ?, 'confirmed')""",
                (order["location"], title, start_dt, end_dt),
            )
            event_ids.append(cursor.lastrowid)
            price_info = await self._effective_slot_price(order["location"], order["booking_date"], slot)
            slot_price = price_info["effective_price"] if price_info else 0
            await self.connection.execute(
                """INSERT INTO bookings (telegram_id, location, booking_date, time_slot, screenshot_path, price, calendar_id)
                   VALUES (?, ?, ?, ?, '', ?, ?)""",
                (order["telegram_id"], order["location"], order["booking_date"], slot, slot_price, cursor.lastrowid),
            )

        await self.connection.execute(
            """INSERT INTO payment_orders
                   (order_id, provider, telegram_id, location, booking_date, time_slots, event_ids, amount, paid_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                order_id, provider, order["telegram_id"], order["location"], order["booking_date"],
                json.dumps(order["time_slots"]), json.dumps(event_ids), order["amount"], now_ms,
            ),
        )
        await self.connection.execute("DELETE FROM pending_table WHERE temporary_order_id = ?", (order_id,))
        return "ok", {
            "order_id": order_id,
            "provider": provider,
            "telegram_id": order["telegram_id"],
            "location": order["location"],
            "booking_date": order["booking_date"],
            "time_slots": order["time_slots"],
            "event_ids": event_ids,
            "amount": order["amount"],
        }

    async def _pay_get_paid_booking(self, order_id: str) -> Optional[dict]:
        row = await self.execute(
            """SELECT telegram_id, location, booking_date, time_slots, event_ids, amount
               FROM payment_orders WHERE order_id = ? AND status = 'paid'""",
            (order_id,), fetchone=True,
        )
        if not row:
            return None
        return {
            "order_id": order_id,
            "telegram_id": row[0],
            "location": row[1],
            "booking_date": row[2],
            "time_slots": json.loads(row[3]),
            "event_ids": json.loads(row[4]),
            "amount": row[5],
        }

    def _pay_booking_started(self, booking: dict) -> bool:
        """True, если хотя бы один слот уже начался (услуга считается оказанной)."""
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        for slot in booking["time_slots"]:
            bounds = self._slot_to_datetimes(booking["booking_date"], slot)
            if bounds and bounds[0] <= now:
                return True
        return False

    async def _pay_cancel_paid_booking(self, order_id: str, now_ms: int) -> Optional[dict]:
        """Отменяет оплаченную бронь и освобождает слоты. None — оплаченной брони нет."""
        booking = await self._pay_get_paid_booking(order_id)
        if booking is None:
            return None
        placeholders = ", ".join("?" * len(booking["event_ids"]))
        await self.connection.execute(
            f"DELETE FROM bookings WHERE calendar_id IN ({placeholders})", booking["event_ids"]
        )
        await self.connection.execute(
            f"DELETE FROM single_events WHERE id IN ({placeholders})", booking["event_ids"]
        )
        await self.connection.execute(
            "UPDATE payment_orders SET status = 'cancelled', cancelled_at = ? WHERE order_id = ?",
            (now_ms, order_id),
        )
        return booking

    # ---------- Заказ — публичные методы ----------

    @serialized_transaction
    async def reserve_order_for_payment(self, user_id: int, order_id: str) -> dict:
        """
        Атомарно: проверяет, что заказ принадлежит пользователю и ещё актуален.
        Возвращает {"status": 'payable' | 'not_found' | 'expired' | 'paid', "order": dict | None}.
        """
        status, order = await self._pay_order_status(order_id)
        if status == "payable" and order["telegram_id"] != user_id:
            status = "not_found"
        return {"status": status, "order": order if status == "payable" else None}

    @serialized_transaction
    async def get_order_payment_status(self, order_id: str) -> str:
        """'paid' | 'payable' | 'expired' | 'not_found'."""
        status, _ = await self._pay_order_status(order_id)
        return status

    # ---------- Payme ----------

    @staticmethod
    def _payme_tx_from_row(row) -> Optional[dict]:
        if row is None:
            return None
        keys = (
            "id", "payme_id", "payme_time", "order_type", "order_id", "account", "amount",
            "state", "reason", "create_time", "perform_time", "cancel_time",
        )
        tx = dict(zip(keys, row))
        tx["account"] = json.loads(tx["account"])
        return tx

    async def _payme_get(self, payme_id: str) -> Optional[dict]:
        row = await self.execute(
            f"SELECT {self._PAYME_COLUMNS} FROM payme_payments WHERE payme_id = ?", (payme_id,), fetchone=True
        )
        return self._payme_tx_from_row(row)

    async def _payme_check_order(self, order_type: str, order_id: str, amount_tiyin: int) -> str:
        """'ok' | 'not_found' | 'unavailable' | 'bad_amount' — проверки CheckPerformTransaction."""
        status, order = await self._pay_order_status(order_id)
        if status == "not_found":
            return "not_found"
        if status != "payable":
            return "unavailable"
        if amount_tiyin != order["amount"] * 100:
            return "bad_amount"
        pending = await self.execute(
            "SELECT 1 FROM payme_payments WHERE order_type = ? AND order_id = ? AND state = 1",
            (order_type, order_id), fetchone=True,
        )
        return "unavailable" if pending else "ok"

    async def _payme_set_state(
        self, tx_id: int, from_state: int, to_state: int, reason: Optional[int] = None,
        perform_time: Optional[int] = None, cancel_time: Optional[int] = None,
    ) -> None:
        """Условный UPDATE: меняет состояние, только если оно всё ещё from_state."""
        cursor = await self.connection.execute(
            """UPDATE payme_payments
               SET state = ?, reason = COALESCE(?, reason),
                   perform_time = COALESCE(?, perform_time), cancel_time = COALESCE(?, cancel_time)
               WHERE id = ? AND state = ?""",
            (to_state, reason, perform_time, cancel_time, tx_id, from_state),
        )
        if cursor.rowcount != 1:
            raise RuntimeError(f"Payme transaction {tx_id}: expected state {from_state}")

    @serialized_transaction
    async def payme_check_perform(self, order_type: str, order_id: str, amount_tiyin: int) -> str:
        return await self._payme_check_order(order_type, order_id, amount_tiyin)

    @serialized_transaction
    async def payme_create_transaction(
        self, payme_id: str, payme_time: int, order_type: str, order_id: str, account: dict,
        amount_tiyin: int, now_ms: int, timeout_ms: int, timeout_reason: int,
    ) -> dict:
        """
        Возвращает {"result": 'ok' | 'not_found' | 'unavailable' | 'bad_amount' | 'cannot_perform',
                    "tx": dict | None}. Повтор того же payme_id идемпотентен.
        """
        conn = self.connection
        try:
            await self._begin_immediate(conn)
            tx = await self._payme_get(payme_id)
            result = "ok"
            if tx is None:
                result = await self._payme_check_order(order_type, order_id, amount_tiyin)
                if result == "ok":
                    await conn.execute(
                        """INSERT INTO payme_payments
                               (payme_id, payme_time, order_type, order_id, account, amount, state, create_time)
                           VALUES (?, ?, ?, ?, ?, ?, 1, ?)""",
                        (payme_id, payme_time, order_type, order_id, json.dumps(account), amount_tiyin, now_ms),
                    )
                    tx = await self._payme_get(payme_id)
            elif tx["state"] != 1:
                result = "cannot_perform"
            elif now_ms - tx["create_time"] > timeout_ms:
                await self._payme_set_state(tx["id"], 1, -1, reason=timeout_reason, cancel_time=now_ms)
                result = "cannot_perform"
            await conn.commit()
            return {"result": result, "tx": tx if result == "ok" else None}
        except Exception:
            await conn.rollback()
            logger.exception("payme_create_transaction failed: payme_id=%s", payme_id)
            raise

    @serialized_transaction
    async def payme_perform_transaction(
        self, payme_id: str, now_ms: int, timeout_ms: int, failure_reason: int
    ) -> dict:
        """
        Возвращает {"result": 'ok' | 'not_found' | 'cannot_perform', "tx": dict | None,
                    "booking": dict | None} — booking только если бронь подтверждена именно этим вызовом.
        """
        conn = self.connection
        try:
            await self._begin_immediate(conn)
            tx = await self._payme_get(payme_id)
            booking = None
            if tx is None:
                result = "not_found"
            elif tx["state"] == 2:
                result = "ok"
            elif tx["state"] != 1:
                result = "cannot_perform"
            elif now_ms - tx["create_time"] > timeout_ms:
                await self._payme_set_state(tx["id"], 1, -1, reason=failure_reason, cancel_time=now_ms)
                result = "cannot_perform"
            else:
                status, booking = await self._pay_confirm_booking(tx["order_id"], "payme", now_ms)
                if status == "ok":
                    await self._payme_set_state(tx["id"], 1, 2, perform_time=now_ms)
                    tx = await self._payme_get(payme_id)
                    result = "ok"
                else:
                    logger.warning("Payme perform rejected: order=%s status=%s", tx["order_id"], status)
                    await self._payme_set_state(tx["id"], 1, -1, reason=failure_reason, cancel_time=now_ms)
                    result = "cannot_perform"
            await conn.commit()
            return {"result": result, "tx": tx if result == "ok" else None, "booking": booking}
        except Exception:
            await conn.rollback()
            logger.exception("payme_perform_transaction failed: payme_id=%s", payme_id)
            raise

    @serialized_transaction
    async def payme_cancel_transaction(self, payme_id: str, reason: Optional[int], now_ms: int) -> dict:
        """
        Возвращает {"result": 'ok' | 'not_found' | 'cannot_cancel', "tx": dict | None,
                    "booking": dict | None} — booking только если этим вызовом отменена оплаченная бронь.
        """
        conn = self.connection
        try:
            await self._begin_immediate(conn)
            tx = await self._payme_get(payme_id)
            cancelled_booking = None
            result = "ok"
            if tx is None:
                result = "not_found"
            elif tx["state"] == 1:
                await self._payme_set_state(tx["id"], 1, -1, reason=reason, cancel_time=now_ms)
            elif tx["state"] == 2:
                booking = await self._pay_get_paid_booking(tx["order_id"])
                if booking and self._pay_booking_started(booking):
                    result = "cannot_cancel"
                else:
                    cancelled_booking = await self._pay_cancel_paid_booking(tx["order_id"], now_ms)
                    await self._payme_set_state(tx["id"], 2, -2, reason=reason, cancel_time=now_ms)
            if result == "ok":
                tx = await self._payme_get(payme_id)
            await conn.commit()
            return {"result": result, "tx": tx if result == "ok" else None, "booking": cancelled_booking}
        except Exception:
            await conn.rollback()
            logger.exception("payme_cancel_transaction failed: payme_id=%s", payme_id)
            raise

    @serialized_transaction
    async def payme_get_transaction(self, payme_id: str) -> Optional[dict]:
        return await self._payme_get(payme_id)

    @serialized_transaction
    async def payme_get_statement(self, time_from: int, time_to: int) -> List[dict]:
        rows = await self.execute(
            f"SELECT {self._PAYME_COLUMNS} FROM payme_payments WHERE payme_time BETWEEN ? AND ? ORDER BY payme_time",
            (time_from, time_to), fetchall=True,
        )
        return [self._payme_tx_from_row(row) for row in rows]

    # ---------- Click ----------

    @staticmethod
    def _click_payment_from_row(row) -> Optional[dict]:
        if row is None:
            return None
        keys = ("id", "click_trans_id", "click_paydoc_id", "order_type", "order_id", "amount", "state")
        return dict(zip(keys, row))

    async def _click_set_state(self, payment_id: int, from_state: str, to_state: str, **fields) -> None:
        """Условный UPDATE: меняет состояние, только если оно всё ещё from_state.
        `fields` — имена колонок из кода (не из пользовательского ввода)."""
        assignments = ", ".join(f"{name} = ?" for name in ("state", *fields))
        cursor = await self.connection.execute(
            f"UPDATE click_payments SET {assignments} WHERE id = ? AND state = ?",
            (to_state, *fields.values(), payment_id, from_state),
        )
        if cursor.rowcount != 1:
            raise RuntimeError(f"Click payment {payment_id}: expected state {from_state!r}")

    @serialized_transaction
    async def click_prepare(
        self, click_trans_id: int, click_paydoc_id: int, order_type: str, order_id: str,
        amount: Decimal, now_ms: int,
    ) -> dict:
        """
        Возвращает {"result": 'ok' | 'cancelled' | 'already_paid' | 'order_not_found' | 'bad_amount',
                    "payment_id": int | None}. Повтор того же click_trans_id идемпотентен.
        """
        conn = self.connection
        try:
            await self._begin_immediate(conn)
            payment_id = None
            existing = await self.execute(
                "SELECT id, state FROM click_payments WHERE click_trans_id = ?", (click_trans_id,), fetchone=True
            )
            if existing:
                payment_id, state = existing
                result = {"prepared": "ok", "cancelled": "cancelled"}.get(state, "already_paid")
            else:
                status, order = await self._pay_order_status(order_id)
                payme_pending = await self.execute(
                    "SELECT 1 FROM payme_payments WHERE order_type = ? AND order_id = ? AND state = 1",
                    (order_type, order_id), fetchone=True,
                )
                if status == "paid" or payme_pending:
                    result = "already_paid"
                elif status != "payable":
                    result = "order_not_found"
                elif amount != Decimal(order["amount"]):
                    result = "bad_amount"
                else:
                    cursor = await conn.execute(
                        """INSERT INTO click_payments
                               (click_trans_id, click_paydoc_id, order_type, order_id, amount, state, created_at)
                           VALUES (?, ?, ?, ?, ?, 'prepared', ?)""",
                        (click_trans_id, click_paydoc_id, order_type, order_id, order["amount"], now_ms),
                    )
                    payment_id = cursor.lastrowid
                    result = "ok"
            await conn.commit()
            return {"result": result, "payment_id": payment_id if result == "ok" else None}
        except Exception:
            await conn.rollback()
            logger.exception("click_prepare failed: click_trans_id=%s", click_trans_id)
            raise

    @serialized_transaction
    async def click_complete(
        self, prepare_id: int, click_trans_id: int, order_type: str, order_id: str, amount: Decimal,
        click_error: int, click_error_note: str, click_paydoc_id: int, now_ms: int,
    ) -> dict:
        """
        Возвращает {"result": 'ok' | 'not_found' | 'cancelled' | 'already_paid' | 'bad_amount',
                    "booking": dict | None} — booking только при успешной оплате.
        """
        conn = self.connection
        try:
            await self._begin_immediate(conn)
            row = await self.execute(
                f"SELECT {self._CLICK_COLUMNS} FROM click_payments WHERE id = ?", (prepare_id,), fetchone=True
            )
            payment = self._click_payment_from_row(row)
            booking = None
            if (
                payment is None
                or payment["click_trans_id"] != click_trans_id
                or (payment["order_type"], payment["order_id"]) != (order_type, order_id)
            ):
                result = "not_found"
            elif payment["state"] == "cancelled":
                result = "cancelled"
            elif payment["state"] != "prepared":
                result = "already_paid"
            elif amount != Decimal(payment["amount"]):
                result = "bad_amount"
            elif click_error != 0:  # Click отменил платёж; заказ не трогаем — можно попробовать снова
                await self._click_set_state(
                    payment["id"], "prepared", "cancelled",
                    click_error=click_error, click_error_note=click_error_note, cancelled_at=now_ms,
                )
                result = "cancelled"
            else:
                status, booking = await self._pay_confirm_booking(order_id, "click", now_ms)
                if status == "ok":
                    await self._click_set_state(
                        payment["id"], "prepared", "completed",
                        click_paydoc_id=click_paydoc_id, completed_at=now_ms,
                    )
                    result = "ok"
                else:
                    logger.warning("Click complete rejected: order=%s status=%s", order_id, status)
                    await self._click_set_state(
                        payment["id"], "prepared", "cancelled",
                        click_error_note=f"Order unavailable: {status}", cancelled_at=now_ms,
                    )
                    result = "already_paid" if status == "paid" else "cancelled"
            await conn.commit()
            return {"result": result, "booking": booking if result == "ok" else None}
        except Exception:
            await conn.rollback()
            logger.exception("click_complete failed: prepare_id=%s", prepare_id)
            raise

    @serialized_transaction
    async def click_begin_reversal(self, order_type: str, order_id: str, reason: str) -> Optional[dict]:
        """Захват платежа на отмену: completed -> reversing. None — нечего отменять (защита от двойного возврата)."""
        conn = self.connection
        try:
            await self._begin_immediate(conn)
            row = await self.execute(
                f"SELECT {self._CLICK_COLUMNS} FROM click_payments WHERE order_type = ? AND order_id = ? AND state = 'completed'",
                (order_type, order_id), fetchone=True,
            )
            payment = self._click_payment_from_row(row)
            if payment:
                await self._click_set_state(payment["id"], "completed", "reversing", reversal_reason=reason)
            await conn.commit()
            return payment
        except Exception:
            await conn.rollback()
            logger.exception("click_begin_reversal failed: order_id=%s", order_id)
            raise

    @serialized_transaction
    async def click_finish_reversal(self, payment_id: int, order_id: str, now_ms: int) -> Optional[dict]:
        """Click подтвердил отмену: reversing -> reversed и отмена брони. Возвращает отменённую бронь."""
        conn = self.connection
        try:
            await self._begin_immediate(conn)
            await self._click_set_state(payment_id, "reversing", "reversed", reversed_at=now_ms)
            booking = await self._pay_cancel_paid_booking(order_id, now_ms)
            await conn.commit()
            return booking
        except Exception:
            await conn.rollback()
            logger.exception("click_finish_reversal failed: order_id=%s", order_id)
            raise

    @serialized_transaction
    async def click_revert_reversal(self, payment_id: int, error: str) -> None:
        """Click отказал в отмене: reversing -> completed, причина сохраняется."""
        conn = self.connection
        try:
            await self._begin_immediate(conn)
            await self._click_set_state(payment_id, "reversing", "completed", reversal_error=error)
            await conn.commit()
        except Exception:
            await conn.rollback()
            logger.exception("click_revert_reversal failed: payment_id=%s", payment_id)
            raise

    @serialized_transaction
    async def click_note_reversal_error(self, payment_id: int, error: str) -> None:
        """Результат отмены неизвестен: платёж остаётся в reversing, ошибка сохраняется."""
        conn = self.connection
        try:
            await self._begin_immediate(conn)
            await conn.execute(
                "UPDATE click_payments SET reversal_error = ? WHERE id = ? AND state = 'reversing'",
                (error, payment_id),
            )
            await conn.commit()
        except Exception:
            await conn.rollback()
            logger.exception("click_note_reversal_error failed: payment_id=%s", payment_id)
            raise

    @serialized_transaction
    async def click_resolve_reversing(self, order_type: str, order_id: str, was_reversed: bool, now_ms: int) -> dict:
        """
        Ручной разбор платежа в reversing по данным кабинета Click.
        Возвращает {"found": bool, "booking": dict | None}.
        """
        conn = self.connection
        try:
            await self._begin_immediate(conn)
            row = await self.execute(
                f"SELECT {self._CLICK_COLUMNS} FROM click_payments WHERE order_type = ? AND order_id = ? AND state = 'reversing'",
                (order_type, order_id), fetchone=True,
            )
            payment = self._click_payment_from_row(row)
            booking = None
            if payment and was_reversed:
                await self._click_set_state(payment["id"], "reversing", "reversed", reversed_at=now_ms)
                booking = await self._pay_cancel_paid_booking(order_id, now_ms)
            elif payment:
                await self._click_set_state(payment["id"], "reversing", "completed")
            await conn.commit()
            return {"found": payment is not None, "booking": booking}
        except Exception:
            await conn.rollback()
            logger.exception("click_resolve_reversing failed: order_id=%s", order_id)
            raise

    # ==================================================================
    # Горячие слоты: скидки на конкретные слоты/даты и подписки на рассылку
    # ==================================================================

    async def create_promo_tables(self) -> None:
        """Идемпотентно создаёт таблицу скидок и колонку подписки у пользователей."""
        await self.connection.execute(
            """CREATE TABLE IF NOT EXISTS slot_discounts (
                   id             INTEGER PRIMARY KEY AUTOINCREMENT,
                   location       TEXT NOT NULL,
                   booking_date   TEXT NOT NULL,
                   time_slot      TEXT NOT NULL,
                   original_price INTEGER NOT NULL,
                   discount_price INTEGER NOT NULL,
                   created_by     INTEGER,
                   created_at     DATETIME DEFAULT CURRENT_TIMESTAMP,
                   UNIQUE (location, booking_date, time_slot)
               )"""
        )
        await self.connection.execute(
            "CREATE INDEX IF NOT EXISTS idx_slot_discounts_lookup ON slot_discounts (location, booking_date, time_slot)"
        )
        cols = await self.execute("PRAGMA table_info(users)", fetchall=True)
        col_names = {col[1] for col in (cols or [])}
        if "hot_slots_notify" not in col_names:
            await self.connection.execute("ALTER TABLE users ADD COLUMN hot_slots_notify INTEGER DEFAULT 1")

        cm_cols = await self.execute("PRAGMA table_info(calendar_members)", fetchall=True)
        cm_col_names = {col[1] for col in (cm_cols or [])}
        if "notify_on_payment" not in cm_col_names:
            await self.connection.execute("ALTER TABLE calendar_members ADD COLUMN notify_on_payment INTEGER DEFAULT 1")

        await self.connection.commit()

    async def _effective_slot_price(self, location: str, booking_date: str, time_slot: str) -> Optional[dict]:
        """Возвращает базовую и актуальную (с учётом скидки на дату) цену слота, либо None."""
        base_row = await self.execute(
            "SELECT price FROM price WHERE location = ? AND time_slot = ?",
            (location, time_slot), fetchone=True,
        )
        if not base_row or base_row[0] is None:
            return None
        original_price = int(base_row[0])

        disc_row = await self.execute(
            "SELECT discount_price FROM slot_discounts WHERE location = ? AND booking_date = ? AND time_slot = ?",
            (location, booking_date, time_slot), fetchone=True,
        )
        discount_price = int(disc_row[0]) if disc_row and disc_row[0] is not None else None
        return {
            "time_slot": time_slot,
            "original_price": original_price,
            "discount_price": discount_price,
            "effective_price": discount_price if discount_price is not None else original_price,
            "has_discount": discount_price is not None,
        }

    async def get_effective_price(self, location: str, booking_date: str, time_slot: str) -> Optional[int]:
        info = await self._effective_slot_price(location, booking_date, time_slot)
        return info["effective_price"] if info else None

    async def get_effective_prices_bulk(self, location: str, booking_date: str, time_slots: List[str]) -> List[dict]:
        """Список цен по каждому слоту с учётом скидки на конкретную дату."""
        result = []
        for slot in time_slots:
            info = await self._effective_slot_price(location, booking_date, slot)
            if info:
                result.append(info)
        return result

    @serialized_transaction
    async def set_slot_discounts(
        self, location: str, booking_date: str, time_slots: List[str], discount_price: int, created_by: int
    ) -> dict:
        """
        Атомарно ставит скидочную цену на один или несколько слотов конкретной даты.
        Возвращает {"ok": True, "discounts": [...]} или {"ok": False, "error": "..."}.
        """
        if discount_price <= 0:
            return {"ok": False, "error": "Скидочная цена должна быть больше 0"}
        conn = self.connection
        try:
            await self._begin_immediate(conn)
            saved = []
            for slot in time_slots:
                base_row = await self.execute(
                    "SELECT price FROM price WHERE location = ? AND time_slot = ?", (location, slot), fetchone=True
                )
                if not base_row or base_row[0] is None:
                    await conn.rollback()
                    return {"ok": False, "error": f"Не найдена базовая цена для слота {slot}"}
                original_price = int(base_row[0])
                if discount_price >= original_price:
                    await conn.rollback()
                    return {
                        "ok": False,
                        "error": f"Новая цена ({discount_price}) должна быть меньше обычной ({original_price}) для {slot}",
                    }
                await conn.execute(
                    """INSERT INTO slot_discounts (location, booking_date, time_slot, original_price, discount_price, created_by)
                       VALUES (?, ?, ?, ?, ?, ?)
                       ON CONFLICT(location, booking_date, time_slot) DO UPDATE SET
                           original_price = excluded.original_price,
                           discount_price = excluded.discount_price,
                           created_by = excluded.created_by,
                           created_at = CURRENT_TIMESTAMP""",
                    (location, booking_date, slot, original_price, discount_price, created_by),
                )
                saved.append({
                    "location": location,
                    "booking_date": booking_date,
                    "time_slot": slot,
                    "original_price": original_price,
                    "discount_price": discount_price,
                })
            await conn.commit()
            return {"ok": True, "discounts": saved}
        except Exception:
            await conn.rollback()
            logger.exception("set_slot_discounts failed: location=%s date=%s", location, booking_date)
            raise

    @serialized_transaction
    async def delete_slot_discounts(self, location: str, booking_date: str, time_slots: List[str]) -> int:
        if not time_slots:
            return 0
        placeholders = ", ".join("?" * len(time_slots))
        conn = self.connection
        try:
            await self._begin_immediate(conn)
            cursor = await conn.execute(
                f"DELETE FROM slot_discounts WHERE location = ? AND booking_date = ? AND time_slot IN ({placeholders})",
                (location, booking_date, *time_slots),
            )
            await conn.commit()
            return cursor.rowcount
        except Exception:
            await conn.rollback()
            logger.exception("delete_slot_discounts failed: location=%s date=%s", location, booking_date)
            raise

    async def get_slot_discounts(self, location: str, booking_date: Optional[str] = None) -> List[dict]:
        if booking_date:
            rows = await self.execute(
                """SELECT location, booking_date, time_slot, original_price, discount_price, created_by, created_at
                   FROM slot_discounts WHERE location = ? AND booking_date = ? ORDER BY time_slot""",
                (location, booking_date), fetchall=True,
            )
        else:
            rows = await self.execute(
                """SELECT location, booking_date, time_slot, original_price, discount_price, created_by, created_at
                   FROM slot_discounts WHERE location = ? ORDER BY booking_date, time_slot""",
                (location,), fetchall=True,
            )
        return [
            {
                "location": r[0], "booking_date": r[1], "time_slot": r[2],
                "original_price": r[3], "discount_price": r[4], "created_by": r[5], "created_at": r[6],
            }
            for r in (rows or [])
        ]

    @serialized_transaction
    async def get_occupied_slots_from_list(self, location: str, booking_date: str, time_slots: List[str]) -> List[str]:
        """Возвращает подмножество слотов, которые уже полностью заняты."""
        occupied_slots = []
        for slot in time_slots:
            occupied, capacity = await self._slot_occupancy(location, booking_date, slot)
            if occupied >= capacity:
                occupied_slots.append(slot)
        return occupied_slots

    async def has_hot_slot_admin_access(self, telegram_id: int, location: str, global_admin_id: int) -> bool:
        if telegram_id and global_admin_id and telegram_id == global_admin_id:
            return True
        role = await self.get_member_role(location, telegram_id)
        return role in ("admin", "trainer")

    async def get_hot_slots_notify(self, telegram_id: int) -> bool:
        row = await self.execute(
            "SELECT COALESCE(hot_slots_notify, 1) FROM users WHERE id = ?", (telegram_id,), fetchone=True
        )
        return bool(row[0]) if row else True

    @serialized_transaction
    async def set_hot_slots_notify(self, telegram_id: int, enabled: bool) -> bool:
        cursor = await self.connection.execute(
            "UPDATE users SET hot_slots_notify = ? WHERE id = ?", (1 if enabled else 0, telegram_id)
        )
        await self.connection.commit()
        return cursor.rowcount > 0

    async def get_hot_slot_subscribers(self) -> List[Tuple[int, Optional[str]]]:
        rows = await self.execute(
            "SELECT id, language FROM users WHERE COALESCE(hot_slots_notify, 1) = 1", fetchall=True
        )
        return list(rows) if rows else []


db = Database()
# asyncio.run(db.connect())
# asyncio.run(db.gg())


