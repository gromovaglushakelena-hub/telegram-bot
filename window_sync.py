"""Parse salon booking windows from one authorized Telegram staff-group message.

No network, secrets or Telegram API are used here. Unknown messages fail closed.
Each recognized message REPLACES its own service, not the whole calendar.
"""
import re
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

TZ = ZoneInfo("Europe/Kyiv")
MONTHS = {
    "січня": 1, "января": 1, "лютого": 2, "февраля": 2,
    "березня": 3, "марта": 3, "квітня": 4, "апреля": 4,
    "травня": 5, "мая": 5, "червня": 6, "июня": 6,
    "липня": 7, "июля": 7, "серпня": 8, "августа": 8,
    "вересня": 9, "сентября": 9, "жовтня": 10, "октября": 10,
    "листопада": 11, "ноября": 11, "грудня": 12, "декабря": 12,
}
DAYS = re.compile(
    r"(?<!\d)(\d{1,2})\s+(" + "|".join(sorted(MONTHS, key=len, reverse=True)) +
    r")(?:\s+(20\d{2}))?\s*(?:(?:на|о|в)\s*)?(\d{1,2})[:.]([0-5]\d)",
    flags=re.I,
)
SERVICE_HEADS = (
    ("GRAY FUSION", ("gray fusion", "грей фьюжн", "грей фьюжен")),
    ("камуфляж / тонування", ("камуфляж", "тонування", "тонирование")),
    ("жіноча стрижка", ("стрижка женская", "жіноча стрижка", "женская стрижка")),
    ("чоловіча стрижка", ("стрижка мужская", "чоловіча стрижка", "мужская стрижка")),
    ("реконструкція 8D", ("реконструкция 8d", "реконструкція 8d", "реконструкция 8 д")),
    ("вихід із темного", ("выход с черного", "выход из черного", "вихід з темного", "вихід із темного", "выход из тёмного")),
    ("розгладжування", ("modific", "modifix", "розгладжування")),
)

def identify(text):
    first = next((x.strip() for x in str(text).splitlines() if x.strip()), "")
    normalized = first.casefold().replace("ё", "е")
    for service, names in SERVICE_HEADS:
        if any(name in normalized for name in names):
            return service
    return None

def parse(text, message_time=None):
    """Return sanitized {service, slots, pairs} or None. Date horizon: 0..45 days."""
    if message_time is None:
        message_time = datetime.now(TZ)
    if message_time.tzinfo is None:
        message_time = message_time.replace(tzinfo=TZ)
    message_time = message_time.astimezone(TZ)
    service = identify(text)
    if not service:
        return None
    found = []
    for match in DAYS.finditer(str(text).casefold()):
        daynum, monthtext, yeartext, hourtext, minutes = match.groups()
        year = int(yeartext or message_time.year)
        month = MONTHS[monthtext]
        try:
            day = date(year, month, int(daynum))
            if not yeartext and day < message_time.date() - timedelta(days=31):
                day = date(year + 1, month, int(daynum))
        except ValueError:
            continue
        hour = int(hourtext)
        if hour > 23 or not message_time.date() <= day <= message_time.date() + timedelta(days=45):
            continue
        item = [day.isoformat(), f"{hour:02d}:{minutes}"]
        if item not in found:
            found.append(item)
    if not found or len(found) > 24:
        return None
    if service == "вихід із темного":
        if len(found) % 2:
            return None
        pairs = []
        for index in range(0, len(found), 2):
            start, finish = found[index], found[index + 1]
            if not (start[0] < finish[0] and (date.fromisoformat(finish[0]) -
                                             date.fromisoformat(start[0])).days <= 3):
                return None
            pairs.append(start + finish)
        return {"service": service, "slots": [], "pairs": pairs}
    return {"service": service, "slots": sorted(found), "pairs": []}

def snapshot_from_messages(messages, when=None):
    result = {"schema": "gromova.windows.snapshot.v1", "source": "authorized telegram group",
              "updated_at": "", "services": {}, "pairs": []}
    for index, message in enumerate(messages):
        parsed = parse(message, when)
        if not parsed:
            continue
        if parsed["service"] == "вихід із темного":
            result["pairs"] = parsed["pairs"]
        else:
            result["services"][parsed["service"]] = parsed["slots"]
    return result
