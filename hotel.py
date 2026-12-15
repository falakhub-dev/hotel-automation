
import os
import re
import time
import requests
from getpass import getpass
from datetime import datetime

BASE_URL = "https://ai-interview.azzurrohotels.com/api/hotel/v1"

API_KEY = os.getenv("HOTEL_API_KEY") or getpass("Enter hotel API key: ")

session = requests.Session()
session.headers.update({
    "Authorization": f"Bearer {API_KEY}",
    "Content-Type": "application/json"
})

# Shared state
bookings = {}
rooms = {}
pending_arrivals = set()
pending_repairs = set()
handled_messages = set()
clean_retry_after = {}
repair_retry_after = {}
cleaning_started = set()
repair_started = set()

event_cursor = "0"
last_booking_refresh = 0
last_room_refresh = 0


def api(method, endpoint, payload=None):
    url = BASE_URL + endpoint

    for attempt in range(3):
        try:
            response = session.request(
                method,
                url,
                json=payload,
                timeout=12
            )

            if response.status_code == 204:
                return {}

            if response.status_code == 409:
                print("Busy/conflict:", endpoint, response.text[:180])
                return None

            if response.status_code == 410:
                return {"finished": True}

            if response.status_code >= 500:
                print("Temporary server error:", response.status_code)
                time.sleep(1 + attempt)
                continue

            if not response.ok:
                print(
                    "API warning:",
                    method,
                    endpoint,
                    response.status_code,
                    response.text[:200]
                )
                return None

            try:
                return response.json()
            except ValueError:
                return {}

        except requests.RequestException as error:
            print("Connection retry:", str(error)[:150])
            time.sleep(1 + attempt)

    return None


def get_list(data, *possible_keys):
    if isinstance(data, list):
        return data

    if isinstance(data, dict):
        for key in possible_keys:
            value = data.get(key)
            if isinstance(value, list):
                return value

    return []


def room_number(value):
    if value is None:
        return ""

    match = re.search(r"\d{3}", str(value))
    return match.group(0) if match else ""


def get_booking_id(booking):
    return str(booking.get("booking_id", ""))


def get_room_id(room):
    return room_number(room.get("room") or room.get("room_number"))


def is_true(value):
    return value is True or str(value).lower() == "true"


def refresh_data(force=False):
    global last_booking_refresh, last_room_refresh

    now = time.time()

    # Booking report updates periodically, so don't overload it.
    if force or now - last_booking_refresh >= 8:
        data = api("GET", "/bookings")

        if data is not None:
            items = get_list(data, "bookings", "items", "data")

            for item in items:
                if not isinstance(item, dict):
                    continue

                booking_id = get_booking_id(item)
                if booking_id:
                    old = bookings.get(booking_id, {})
                    bookings[booking_id] = {**old, **item}

            last_booking_refresh = now

    if force or now - last_room_refresh >= 4:
        data = api("GET", "/rooms")

        if data is not None:
            items = get_list(data, "rooms", "items", "data")
            new_rooms = {}

            for item in items:
                if not isinstance(item, dict):
                    continue

                number = get_room_id(item)
                if number:
                    new_rooms[number] = item

            if new_rooms:
                rooms.clear()
                rooms.update(new_rooms)

            last_room_refresh = now

            # Clear completed cleaning/repair tracking.
            for number, room in rooms.items():
                if is_true(room.get("clean")):
                    cleaning_started.discard(number)

                if not is_true(room.get("cleaner_inside")):
                    pass


def room_capacity(room):
    room_type = str(room.get("type", "")).lower()

    if "family" in room_type:
        return 4
    if "double" in room_type:
        return 2
    if "single" in room_type:
        return 1

    number = get_room_id(room)
    ending = number[-1:] if number else ""

    return {"1": 1, "2": 1, "3": 2, "4": 2, "5": 4}.get(
        ending, 0
    )


def required_capacity(booking):
    room_type = str(booking.get("room_type", "")).lower()

    if "family" in room_type:
        return 4
    if "double" in room_type:
        return 2

    children = booking.get("children", 0)

    try:
        children = int(children or 0)
    except (ValueError, TypeError):
        children = 0

    return max(1, 1 + children)


def room_is_free(room):
    occupied = room.get("occupied_by")
    return occupied in (None, "", False)


def suitable_room(room, booking, excluded=None):
    number = get_room_id(room)

    if not number or number == excluded:
        return False

    if not room_is_free(room):
        return False

    if not is_true(room.get("clean")):
        return False

    if is_true(room.get("cleaner_inside")):
        return False

    if room_capacity(room) < required_capacity(booking):
        return False

    step_free = is_true(booking.get("step_free"))

    if step_free and not number.startswith("1"):
        return False

    return True


def room_score(room, booking):
    number = get_room_id(room)
    score = 0

    # Prefer the smallest suitable room to preserve larger rooms.
    score -= room_capacity(room) * 10

    comment = str(booking.get("comment", "")).lower()

    if "quiet" in comment:
        score += 3

    if "high floor" in comment and number.startswith("4"):
        score += 3

    if "low floor" in comment and number.startswith("1"):
        score += 3

    if "lift" in comment and number.startswith("1"):
        score += 2

    return score


def assign_booking(booking_id, excluded=None):
    booking_id = str(booking_id)
    booking = bookings.get(booking_id)

    if not booking:
        print("Booking details not available yet:", booking_id)
        return False

    status = str(booking.get("status", "")).lower()

    if status in ("cancelled", "canceled", "checked_out", "completed"):
        pending_arrivals.discard(booking_id)
        return False

    candidates = [
        room for room in rooms.values()
        if suitable_room(room, booking, excluded)
    ]

    candidates.sort(
        key=lambda room: room_score(room, booking),
        reverse=True
    )

    for room in candidates:
        number = get_room_id(room)

        result = api(
            "POST",
            "/assign",
            {
                "booking_id": booking_id,
                "room": number
            }
        )

        if result is not None:
            booking["room"] = number
            booking["status"] = "checked_in"
            pending_arrivals.discard(booking_id)

            print("ASSIGNED:", booking_id, "->", number)
            return True

    print("No suitable clean room currently available for:", booking_id)
    return False


def handle_arrivals():
    for booking_id in list(pending_arrivals):
        assign_booking(booking_id)


def handle_cleaning():
    active = set(cleaning_started)

    for number, room in rooms.items():
        if is_true(room.get("cleaner_inside")):
            active.add(number)

    for number, room in rooms.items():
        if len(active) >= 2:
            break

        if is_true(room.get("clean")):
            clean_retry_after.pop(number, None)
            cleaning_started.discard(number)
            continue

        if not room_is_free(room):
            continue

        if is_true(room.get("cleaner_inside")):
            continue

        if number in active:
            continue

        if time.time() < clean_retry_after.get(number, 0):
            continue

        result = api("POST", "/clean", {"room": number})

        if result is not None:
            cleaning_started.add(number)
            active.add(number)
            clean_retry_after[number] = time.time() + 35
            print("CLEANING STARTED:", number)
        else:
            clean_retry_after[number] = time.time() + 20


def handle_repairs():
    for number in list(pending_repairs):
        if number in repair_started:
            pending_repairs.discard(number)
            continue

        if time.time() < repair_retry_after.get(number, 0):
            continue

        result = api("POST", "/repair", {"room": number})

        if result is not None:
            repair_started.add(number)
            pending_repairs.discard(number)
            repair_retry_after[number] = time.time() + 60
            print("REPAIR STARTED:", number)
        else:
            repair_retry_after[number] = time.time() + 20


def classify_message(message):
    text = str(message).lower()

    if any(word in text for word in (
        "fire", "injury", "injured", "emergency",
        "danger", "unsafe", "safety", "medical"
    )):
        return (
            "safety",
            ["safety"],
            True,
            "I am sorry about this. I have escalated your concern to the hotel team for immediate attention. Staff will assist you."
        )

    if any(word in text for word in (
        "refund", "money back", "charge back", "reimburse"
    )):
        return (
            "refund",
            ["refund"],
            True,
            "I am sorry for the inconvenience. I have escalated your refund request to the appropriate team for review."
        )

    if any(word in text for word in (
        "broken", "not working", "leaking", "damage",
        "faulty", "repair", "maintenance", "ac"
    )):
        return (
            "repair",
            ["room_problem"],
            False,
            "Thank you for informing us. I have notified our maintenance team to check the issue. We apologize for the inconvenience."
        )

    if any(word in text for word in (
        "noise", "loud", "disturbance", "noisy"
    )):
        return (
            "noise",
            ["noise"],
            False,
            "I am sorry for the disturbance. I have informed the hotel team and requested assistance."
        )

    if any(word in text for word in (
        "lost", "missing", "forgot", "left behind"
    )):
        return (
            "lost",
            ["lost_property"],
            False,
            "Thank you for informing us. I have shared your lost-property concern with the hotel team."
        )

    if any(word in text for word in (
        "late", "arriving late", "delay"
    )):
        return (
            "late",
            ["late_arrival"],
            False,
            "Thank you for letting us know. We have noted your late arrival and will inform the front desk."
        )

    if any(word in text for word in (
        "early", "check in", "check-in"
    )):
        return (
            "checkin",
            ["early_checkin"],
            False,
            "Thank you for your message. Your request has been shared with the front desk and is subject to room availability."
        )

    return (
        "question",
        ["question"],
        False,
        "Thank you for contacting us. We have received your message and the hotel team will assist you shortly."
    )


def handle_message(event):
    data = event.get("data", event)

    message_id = str(
        data.get("message_id")
        or data.get("id")
        or ""
    )

    if not message_id or message_id in handled_messages:
        return

    message_text = (
        data.get("text")
        or data.get("message")
        or data.get("content")
        or ""
    )

    booking_id = str(data.get("booking_id", ""))

    kind, topics, escalate, reply_text = classify_message(message_text)

    result = api(
        "POST",
        "/reply",
        {
            "message_id": message_id,
            "text": reply_text,
            "topics": topics,
            "escalate": escalate
        }
    )

    if result is not None:
        handled_messages.add(message_id)
        print("REPLIED:", message_id, topics, "escalate =", escalate)

    if kind == "repair":
        booking = bookings.get(booking_id, {})
        number = room_number(
            data.get("room") or booking.get("room")
        )

        if number:
            pending_repairs.add(number)


def handle_notice(notice_text):
    text = str(notice_text)
    numbers = list(dict.fromkeys(re.findall(r"\b[1-4]\d{2}\b", text)))

    if not numbers:
        return

    print("INSPECTOR NOTICE:", text)

    for required_room in numbers:
        occupant = None

        for booking_id, booking in bookings.items():
            if room_number(booking.get("room")) == required_room:
                status = str(booking.get("status", "")).lower()

                if status not in (
                    "cancelled", "canceled", "checked_out", "completed"
                ):
                    occupant = booking_id
                    break

        if occupant:
            print(
                "NOTICE RELOCATION:",
                occupant,
                "must vacate",
                required_room
            )

            # /assign moves an already checked-in guest.
            assign_booking(occupant, excluded=required_room)

        else:
            room = rooms.get(required_room)

            if room and not room_is_free(room):
                print("Notice room still occupied:", required_room)


def process_event(event):
    global event_cursor

    event_type = str(event.get("type", "")).lower()
    data = event.get("data", {})

    if not isinstance(data, dict):
        data = {}

    if event_type in (
        "booking.created",
        "booking.changed",
        "guest.arrived"
    ):
        booking_data = data.get("booking", data)

        if isinstance(booking_data, dict):
            booking_id = (
                booking_data.get("booking_id")
                or data.get("booking_id")
            )

            if booking_id:
                booking_id = str(booking_id)

                old = bookings.get(booking_id, {})
                bookings[booking_id] = {
                    **old,
                    **booking_data,
                    "booking_id": booking_id
                }

                # Cache booking details; assign when guest arrives.
                if event_type == "guest.arrived":
                    pending_arrivals.add(booking_id)

    elif event_type == "booking.cancelled":
        booking_id = str(data.get("booking_id", ""))
        pending_arrivals.discard(booking_id)

    elif event_type == "guest.checked_out":
        number = room_number(data.get("room"))
        if number:
            cleaning_started.discard(number)

    elif event_type == "cleaning.finished":
        number = room_number(data.get("room"))
        if number:
            cleaning_started.discard(number)
            clean_retry_after.pop(number, None)

    elif event_type == "repair.finished":
        number = room_number(data.get("room"))
        if number:
            repair_started.discard(number)
            pending_repairs.discard(number)

    elif event_type == "message.received":
        handle_message(event)

    elif event_type == "notice":
        handle_notice(data.get("text", data.get("message", "")))


def poll_events():
    global event_cursor

    data = api("GET", "/events?after=" + str(event_cursor))

    if data is None:
        return

    events = get_list(data, "events", "items", "data")

    for event in events:
        if not isinstance(event, dict):
            continue

        process_event(event)

        event_id = event.get("event_id") or event.get("id")

        if event_id is not None:
            # IDs can be strings such as E1, E2, E10.
            event_cursor = str(event_id)


def main():
    print("\nHOTEL AUTOMATION STARTED")
    print("Connecting to hotel API...\n")

    status = api("GET", "/status")
    print("Initial status:", status)

    if not isinstance(status, dict):
        print("Connection failed. Check API key and internet.")
        return

    if status.get("finished"):
        print("HOTEL DAY FINISHED!")
        return

    refresh_data(force=True)

    while True:
        try:
            status = api("GET", "/status")

            if isinstance(status, dict) and status.get("finished"):
                print("\nHOTEL DAY FINISHED!")
                break

            poll_events()
            refresh_data()
            handle_arrivals()
            handle_cleaning()
            handle_repairs()

            print(
                "Running...",
                "Hotel time:",
                status.get("hotel_time", "unknown") if isinstance(status, dict) else "unknown",
                "| Cursor:",
                event_cursor,
                "| Pending arrivals:",
                len(pending_arrivals)
            )

            time.sleep(2)

        except KeyboardInterrupt:
            print("\nAutomation stopped by user.")
            break

        except Exception as error:
            print("Temporary processing error:", repr(error))
            time.sleep(2)


if __name__ == "__main__":
    main()
