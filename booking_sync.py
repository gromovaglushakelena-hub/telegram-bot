import re
from datetime import date, timedelta

MONTHS = ("январ января січня", "феврал февраля лютого", "март марта березня", "апрел апреля квітня", "май мая травня", "июнь июня червня", "июль июля липня", "август августа серпня", "сентябрь сентября вересня", "октябрь октября жовтня", "ноябрь ноября листопада", "декабрь декабря грудня")
HEADERS = [(r"gray fusion|grey fusion", "GRAY FUSION"), (r"камуфляж|тонуван|тонирован", "камуфляж / тонування"), (r"женск|жіноч", "жіноча стрижка"), (r"мужск|чоловіч", "чоловіча стрижка"), (r"реконструкц", "реконструкція 8D"), (r"выход|вихід", "dark")]
def parse(text, today):
    sections = {}
    current = None
    for raw in text.splitlines():
        line = raw.strip().lower()
        if not line: continue
        match = re.fullmatch(r"(\d{1,2})\s+([а-яіїє]+)\s+(?:на|о|в)\s*(\d{1,2}):(\d{2})", line)
        if match:
            if current is None: raise ValueError("Нет названия услуги")
            d, word, h, m = match.groups()
            month = next((i+1 for i, words in enumerate(MONTHS) if word in words.split()), None)
            if month is None or int(h)>23 or int(m)>59: raise ValueError("Неверная дата или время")
            day = date(today.year, month, int(d))
            if day < today and month < today.month and today.month == 12: day = day.replace(year=today.year+1)
            if day < today or day > today+timedelta(days=90): raise ValueError("Дата вне допустимого периода")
            sections[current].append((day.isoformat(), f"{int(h):02d}:{m}"))
        else:
            key = next((key for pattern,key in HEADERS if re.search(pattern,line)),None)
            if not key or re.search(r"отмен|скас|занят|зайнят|\d{1,2}:\d{2}",line): raise ValueError("Неоднозначная строка")
            current=key
            sections.setdefault(key,[])
    if not sections or any(not v for v in sections.values()): raise ValueError("Пустой список")
    if "dark" in sections:
        rows=sections["dark"]
        if len(rows)%2 or any(date.fromisoformat(rows[i+1][0])-date.fromisoformat(rows[i][0]) != timedelta(days=1) for i in range(0,len(rows),2)): raise ValueError("Нужны пары последовательных дней")
    return sections

def merge(old, sections, today):
    import copy
    result=copy.deepcopy(old)
    for key, rows in sections.items():
        if key=="dark":
            result["DARK_WINDOW_PAIRS"]=[list(rows[i]+rows[i+1]) for i in range(0,len(rows),2)]
        else:
            days={}
            for d,h in rows:
                if h not in days.setdefault(d,[]): days[d].append(h)
            result["WINDOW_SERVICES"][key]=days
    result["WINDOWS_UPDATED"]=today.strftime("%d.%m.%Y")
    return result
