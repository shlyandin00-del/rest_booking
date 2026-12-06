import logging
from datetime import date
import httpx

logger = logging.getLogger(__name__)


class BookingError(Exception):
    """Ошибка бизнес-логики при бронировании (например, стол уже занят)."""


_client: httpx.AsyncClient | None = None


def _get_client() -> httpx.AsyncClient:
    if _client is None:
        raise RuntimeError("База данных не инициализирована. Вызовите init_db().")
    return _client


async def init_db(supabase_url: str, supabase_key: str) -> None:
    """Инициализация общего HTTP-клиента для Supabase REST API."""
    global _client

    if not supabase_url or "YOUR_PROJECT_ID" in supabase_url:
        raise RuntimeError("Укажите корректный SUPABASE_URL в настройках.")
    if not supabase_key or "YOUR_SUPABASE" in supabase_key:
        raise RuntimeError("Укажите корректный SUPABASE_KEY в настройках.")

    base_url = f"{supabase_url.rstrip('/')}/rest/v1"
    headers = {
        "apikey": supabase_key,
        "Content-Type": "application/json",
    }
    if not supabase_key.startswith("sb_"):
        headers["Authorization"] = f"Bearer {supabase_key}"

    _client = httpx.AsyncClient(base_url=base_url, headers=headers, timeout=15.0)

    resp = await _client.get("/tables", params={"select": "id", "limit": "1"})
    resp.raise_for_status()
    logger.info("Подключение к Supabase успешно установлено")


async def close_db() -> None:
    """Закрытие соединений при остановке бота."""
    global _client
    if _client is not None:
        await _client.aclose()
        _client = None


def _map_table(row: dict) -> dict:
    return {
        "table_id": row["id"],
        "table_number": row.get("table_number") or row["id"],
        "name": row.get("name") or f"Стол №{row['id']}",
        "zone": row.get("zone") or "Основной зал",
        "capacity": int(row["capacity"]),
    }


def _allocate_occupied_ids(bookings: list[dict], tables: list[dict]) -> set[int]:
    """Распределяет существующие брони по самым маленьким подходящим столам (как на сайте)."""
    sorted_tables = sorted(tables, key=lambda t: int(t["capacity"]))
    sorted_bookings = sorted(bookings, key=lambda b: int(b.get("guests") or 1), reverse=True)
    occupied: set[int] = set()

    for b in sorted_bookings:
        guests = int(b.get("guests") or 1)
        match = next(
            (t for t in sorted_tables if int(t["id"]) not in occupied and int(t["capacity"]) >= guests),
            None,
        ) or next((t for t in sorted_tables if int(t["id"]) not in occupied), None)
        if match:
            occupied.add(int(match["id"]))

    return occupied


async def _fetch_all_tables() -> list[dict]:
    client = _get_client()
    resp = await client.get("/tables", params={"select": "*", "order": "capacity.asc,id.asc"})
    resp.raise_for_status()
    return resp.json()


async def _fetch_slot_bookings(booking_date: str, time_slot: str) -> list[dict]:
    client = _get_client()
    resp = await client.get(
        "/bookings",
        params={
            "booking_date": f"eq.{booking_date}",
            "booking_time": f"eq.{time_slot}",
            "select": "id,guests",
        },
    )
    resp.raise_for_status()
    return resp.json()


async def get_user(user_id: int) -> dict | None:
    client = _get_client()
    resp = await client.get(
        "/users",
        params={
            "user_id": f"eq.{user_id}",
            "select": "user_id,full_name,phone",
            "limit": "1",
        },
    )
    resp.raise_for_status()
    rows = resp.json()
    return rows[0] if rows else None


async def add_user(user_id: int, full_name: str, phone: str) -> None:
    client = _get_client()
    resp = await client.post(
        "/users",
        params={"on_conflict": "user_id"},
        headers={"Prefer": "resolution=merge-duplicates,return=minimal"},
        json={
            "user_id": user_id,
            "full_name": full_name,
            "phone": phone,
        },
    )
    resp.raise_for_status()


async def get_max_capacity() -> int:
    client = _get_client()
    resp = await client.get(
        "/tables",
        params={"select": "capacity", "order": "capacity.desc", "limit": "1"},
    )
    resp.raise_for_status()
    rows = resp.json()
    return int(rows[0]["capacity"]) if rows else 8


async def get_table(table_id: int) -> dict | None:
    client = _get_client()
    resp = await client.get(
        "/tables",
        params={"id": f"eq.{table_id}", "select": "*", "limit": "1"},
    )
    resp.raise_for_status()
    rows = resp.json()
    return _map_table(rows[0]) if rows else None


async def get_available_tables(booking_date: str, time_slot: str, guests_count: int) -> list[dict]:
    all_tables = await _fetch_all_tables()
    slot_bookings = await _fetch_slot_bookings(booking_date, time_slot)
    occupied_ids = _allocate_occupied_ids(slot_bookings, all_tables)

    return [
        _map_table(t)
        for t in all_tables
        if int(t["id"]) not in occupied_ids and int(t["capacity"]) >= guests_count
    ]


async def create_booking(
    user_id: int,
    table_id: int,
    booking_date: str,
    time_slot: str,
    guests_count: int,
    preorder: str | None = None,
) -> int:
    client = _get_client()

    user = await get_user(user_id)
    if not user:
        raise BookingError("Профиль не найден. Пройдите регистрацию через /start.")

    table = await get_table(table_id)
    if not table or table["capacity"] < guests_count:
        raise BookingError("Этот столик недоступен или не вмещает столько гостей.")

    # Контрольная проверка свободных мест на этот слот
    available = await get_available_tables(booking_date, time_slot, guests_count)
    if not available:
        raise BookingError("К сожалению, свободных столиков на это время уже не осталось.")

    payload = {
        "user_id": user_id,
        "guest_name": user["full_name"],
        "guest_phone": user["phone"],
        "booking_date": booking_date,
        "booking_time": time_slot,
        "guests": guests_count,
        "preorder": preorder,
    }

    insert_resp = await client.post(
        "/bookings",
        headers={"Prefer": "return=representation"},
        json=payload,
    )

    if insert_resp.status_code == 409 or "23505" in insert_resp.text:
        raise BookingError("К сожалению, этот столик только что забронировал другой гость.")

    insert_resp.raise_for_status()
    created = insert_resp.json()
    return int(created[0]["id"])


async def get_booking_by_id(booking_id: int) -> dict | None:
    client = _get_client()
    resp = await client.get(
        "/bookings",
        params={
            "id": f"eq.{booking_id}",
            "select": "id,user_id,guest_name,guest_phone,booking_date,booking_time,guests,preorder",
            "limit": "1",
        },
    )
    resp.raise_for_status()
    rows = resp.json()
    return rows[0] if rows else None


async def attach_user_to_booking(booking_id: int, user_id: int) -> dict | None:
    client = _get_client()
    booking = await get_booking_by_id(booking_id)
    if not booking:
        return None

    if booking.get("user_id") is None:
        resp = await client.patch(
            "/bookings",
            params={"id": f"eq.{booking_id}"},
            json={"user_id": user_id},
            headers={"Prefer": "return=representation"},
        )
        resp.raise_for_status()
        rows = resp.json()
        if rows:
            booking = rows[0]

    return booking


async def get_user_bookings(user_id: int, phone: str | None = None) -> list[dict]:
    client = _get_client()
    today_iso = date.today().isoformat()

    params = {
        "booking_date": f"gte.{today_iso}",
        "select": "id,user_id,guest_name,guest_phone,booking_date,booking_time,guests,preorder",
        "order": "booking_date.asc,booking_time.asc",
    }

    if phone:
        params["or"] = f"(user_id.eq.{user_id},guest_phone.eq.{phone})"
    else:
        params["user_id"] = f"eq.{user_id}"

    resp = await client.get("/bookings", params=params)
    resp.raise_for_status()
    rows = resp.json()

    if not rows:
        return []

    result = []
    for b in rows:
        result.append(
            {
                "booking_id": b["id"],
                "booking_date": b["booking_date"],
                "time_slot": str(b["booking_time"])[:5],
                "table_number": "по факту",
                "zone": "Зал",
                "guests_count": b["guests"],
                "guest_name": b.get("guest_name"),
                "guest_phone": b.get("guest_phone"),
                "preorder": b.get("preorder"),
            }
        )
    return result


async def cancel_booking(booking_id: int, user_id: int) -> bool:
    client = _get_client()
    resp = await client.delete(
        "/bookings",
        params={
            "id": f"eq.{booking_id}",
            "user_id": f"eq.{user_id}",
        },
        headers={"Prefer": "return=representation"},
    )
    resp.raise_for_status()
    return len(resp.json()) > 0


async def get_active_bookings_by_date(booking_date: str) -> list[dict]:
    client = _get_client()
    resp = await client.get(
        "/bookings",
        params={
            "booking_date": f"eq.{booking_date}",
            "select": "id,booking_time,guests,guest_name,guest_phone,preorder",
            "order": "booking_time.asc,id.asc",
        },
    )
    resp.raise_for_status()
    rows = resp.json()

    result = []
    for b in rows:
        result.append(
            {
                "booking_id": b["id"],
                "time_slot": str(b["booking_time"])[:5],
                "table_number": "по факту",
                "zone": "Зал",
                "full_name": b.get("guest_name") or "Гость",
                "phone": b.get("guest_phone") or "—",
                "guests_count": b["guests"],
                "preorder": b.get("preorder"),
            }
        )
    return result


async def get_menu_categories() -> list[str]:
    client = _get_client()
    resp = await client.get(
        "/menu_items",
        params={
            "is_available": "eq.true",
            "select": "category",
            "order": "id.asc",
        },
    )
    resp.raise_for_status()
    return list(dict.fromkeys(row["category"] for row in resp.json()))


async def get_menu_items(category: str) -> list[dict]:
    client = _get_client()
    resp = await client.get(
        "/menu_items",
        params={
            "is_available": "eq.true",
            "category": f"eq.{category}",
            "select": "id,name,description,price",
            "order": "id.asc",
        },
    )
    resp.raise_for_status()
    return resp.json()
