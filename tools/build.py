#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Сборка расписания Vireist: статический HTML для ботов + JSON-LD + единая JSON-лента.

Запуск (из корня репозитория или откуда угодно):
    py tools/build.py             # собрать статику из data/*.json
    py tools/build.py --migrate   # сначала перевести data/*.json в компактный формат

Что делает:
  * нормализует игры: date-число + month файла -> полная дата, case вычисляется из url;
  * с --migrate переносит игры, лежащие не в своём месяце, в правильный файл месяца;
  * вставляет в index.html статический список всех игр (виден ботам и браузерам без JS)
    и JSON-LD schema.org/Event в <head>;
  * пишет schedule.json (машинная лента) и llms.txt.
Только стандартная библиотека, без зависимостей.
"""
import argparse
import html
import json
import re
import sys
from datetime import date, datetime, timedelta
from pathlib import Path
from urllib.parse import quote

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data"
TZ_SUFFIX = "+03:00"  # Москва, без перехода на летнее время

MONTHS_NOM = ["Январь","Февраль","Март","Апрель","Май","Июнь","Июль","Август","Сентябрь","Октябрь","Ноябрь","Декабрь"]
MONTHS_GEN = ["января","февраля","марта","апреля","мая","июня","июля","августа","сентября","октября","ноября","декабря"]
MONTHS_SHORT = ["янв","фев","мар","апр","мая","июн","июл","авг","сен","окт","ноя","дек"]
WEEKDAYS = ["понедельник","вторник","среда","четверг","пятница","суббота","воскресенье"]

ISO_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
MONTH_RE = re.compile(r"^\d{4}-\d{2}$")


def esc(s):
    return html.escape(str(s if s is not None else ""), quote=True)


def read_json(path):
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def write_json(path, obj):
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        json.dump(obj, f, ensure_ascii=False, indent=2)
        f.write("\n")


def case_from_url(url):
    m = re.search(r"/game/(\d+)", str(url or ""))
    return "№ " + m.group(1) if m else None


def iso_date(g, month_key):
    """date может быть числом дня (новый формат) или полной ISO-датой (старый формат)."""
    d = g.get("date")
    if isinstance(d, int) or re.fullmatch(r"\d{1,2}", str(d or "")):
        n = int(d)
        if month_key and 1 <= n <= 31:
            return f"{month_key}-{n:02d}"
        return None
    if ISO_RE.match(str(d or "")):
        return d
    return None


def normalize(g, month_key):
    out = dict(g)
    out["date"] = iso_date(g, month_key)
    if not out.get("case"):
        out["case"] = case_from_url(out.get("url"))
    return out


def load_all():
    cfg = read_json(DATA / "config.json")
    months = sorted(m for m in cfg.get("months", []) if MONTH_RE.match(str(m)))
    games, problems = [], []
    for m in months:
        path = DATA / f"{m}.json"
        if not path.exists():
            problems.append(f"нет файла {path.name}")
            continue
        j = read_json(path)
        for g in j.get("games", []):
            n = normalize(g, m)
            if not n["date"]:
                problems.append(f"{path.name}: не разобрана дата у «{g.get('name')}»")
                continue
            games.append(n)
    games.sort(key=lambda g: (g["date"], str(g.get("time") or "")))
    return cfg, months, games, problems


def base_url(cfg):
    return str(cfg.get("baseUrl") or "https://vireist.ru/schedule/").rstrip("/") + "/"


def plural(n, one, few, many):
    n = abs(int(n)) % 100
    n1 = n % 10
    if 10 < n < 20: return many
    if 1 < n1 < 5: return few
    if n1 == 1: return one
    return many


def dur_text(h):
    if h in (None, ""): return ""
    nums = re.findall(r"\d+", str(h))
    word = plural(nums[-1], "час", "часа", "часов") if nums else "часов"
    return str(h) + " " + word


def max_hours(h):
    nums = re.findall(r"\d+", str(h or ""))
    return max(int(x) for x in nums) if nums else None


def is_fest(g):
    return g.get("free") is True or bool(g.get("event")) or "бесплат" in str(g.get("price") or "").lower()


def is_full(g):
    left = g.get("seatsLeft")
    s = str(g.get("status") or "").lower()
    return (isinstance(left, (int, float)) and left <= 0) or bool(re.search(r"нет мест|закрыт", s))


def price_text(g):
    if is_fest(g): return "вход по записи"
    return str(g.get("price") or "")


def tg_link(g, cfg, reserve=False):
    tg = str((cfg.get("brand") or {}).get("tg") or "").lstrip("@")
    if not tg: return ""
    y, m, d = map(int, g["date"].split("-"))
    when = f"{d} {MONTHS_SHORT[m - 1]}, {g.get('time') or 'время уточняется'} МСК"
    if reserve:
        text = f"Здравствуйте! На игру «{g['name']}» ({when}) мест нет. Хочу записаться в резерв."
    else:
        text = f"Здравствуйте! Хочу записаться на игру «{g['name']}» ({when})."
    return f"https://t.me/{tg}?text={quote(text)}"


# ---------- окно главной страницы и архив ----------
CUTOFF = None  # первый месяц, который остаётся на главной; задаётся в build()


def month_shift(key, delta):
    y, m = map(int, key.split("-"))
    t = y * 12 + (m - 1) + delta
    return f"{t // 12}-{t % 12 + 1:02d}"


def window_cutoff(cfg, months, today=None):
    """Главная держит предыдущий месяц и всё будущее. Остальное уезжает в архив."""
    today = today or date.today().isoformat()
    back = int(cfg.get("staticMonthsBack", 1))
    cutoff = month_shift(today[:7], -back)
    future = [m for m in months if m >= cutoff]
    if future: return future[0]
    return months[-1] if months else cutoff


def day_url(cfg, iso):
    base = base_url(cfg)
    if CUTOFF and iso[:7] < CUTOFF:
        return base + "archive/" + iso[:4] + ".html#" + iso
    return base + "#" + iso


# ---------- миграция в компактный формат ----------

def migrate():
    cfg = read_json(DATA / "config.json")
    months = sorted(m for m in cfg.get("months", []) if MONTH_RE.match(str(m)))
    by_month, report = {}, []
    known = set(months)
    for m in months:
        path = DATA / f"{m}.json"
        if not path.exists(): continue
        j = read_json(path)
        for g in j.get("games", []):
            iso = iso_date(g, m)
            if not iso:
                report.append(f"ПРОПУСК: не разобрана дата у «{g.get('name')}» в {m}.json")
                continue
            target = iso[:7]
            if target != m:
                report.append(f"ПЕРЕНОС: «{g['name']}» {iso} из {m}.json в {target}.json")
                known.add(target)
            slim = dict(g)
            slim["date"] = int(iso[8:10])
            derived = case_from_url(slim.get("url"))
            if derived and slim.get("case") == derived:
                del slim["case"]
            by_month.setdefault(target, []).append(slim)
    for m in sorted(known):
        games = sorted(by_month.get(m, []), key=lambda g: (g["date"], str(g.get("time") or "")))
        write_json(DATA / f"{m}.json", {"month": m, "games": games})
    if sorted(known) != months:
        cfg["months"] = sorted(known)
        write_json(DATA / "config.json", cfg)
        report.append("config.json: обновлён список months")
    print("Миграция:")
    print("\n".join("  " + r for r in report) if report else "  переносов нет, файлы уже компактные")


# ---------- статический HTML ----------

def static_block(cfg, games, links=True, title="Ближайшие игры", note=None):
    if note is None:
        note = ('Текстовая версия календаря: работает без JavaScript и доступна поисковым роботам и ИИ-агентам. '
                'Время московское (MSK, UTC+3). Прошедшие сезоны — в архиве по годам.')
    parts = [
        '<section class="static-schedule" id="static-schedule" aria-label="Расписание списком">',
        '    <h2 class="static-title">' + esc(title) + '</h2>',
        '    <p class="static-note">' + esc(note) + '</p>',
        ]
    cur_month = None
    cur_day = None
    for g in games:
        y, m, d = map(int, g["date"].split("-"))
        mk = g["date"][:7]
        if mk != cur_month:
            if cur_day is not None: parts.append("    </section>")
            if cur_month is not None: parts.append("</section>")
            cur_month, cur_day = mk, None
            parts.append(f'<section class="static-month"><h3>{MONTHS_NOM[m - 1]} {y}</h3>')
        if g["date"] != cur_day:
            if cur_day is not None: parts.append("    </section>")
            cur_day = g["date"]
            wd = WEEKDAYS[date(y, m, d).weekday()]
            parts.append(f'    <section class="static-day" id="{cur_day}">')
            parts.append(f'        <h4><time datetime="{cur_day}">{d} {MONTHS_GEN[m - 1]} {y}, {wd}</time></h4>')
        meta = []
        if g.get("case"): meta.append("дело " + g["case"])
        if g.get("event"): meta.append(g["event"])
        for k in ("format", "system"):
            if g.get(k): meta.append(g[k])
        if g.get("time"): meta.append(g["time"] + " МСК")
        if g.get("durationHours") not in (None, ""): meta.append(dur_text(g["durationHours"]))
        if g.get("age"): meta.append(g["age"])
        if price_text(g): meta.append(price_text(g))
        meta.append(str(g.get("status") or "набор открыт"))
        left, total = g.get("seatsLeft"), g.get("seatsTotal")
        if isinstance(left, (int, float)):
            meta.append(f"свободно мест: {left}" + (f" из {total}" if isinstance(total, (int, float)) else ""))
        name = esc(g["name"])
        title_html = f'<a href="{esc(g["url"])}">{name}</a>' if g.get("url") else name
        parts.append('        <article class="static-game">')
        parts.append(f"            <h5>{title_html}</h5>")
        parts.append(f'            <p class="sg-meta">{esc(" · ".join(meta))}</p>')
        if g.get("description"):
            parts.append(f'            <p class="sg-desc">{esc(g["description"])}</p>')
        links_html = []
        if links:
            reserve = is_full(g)
            tg = tg_link(g, cfg, reserve)
            if tg:
                label = "Записаться в резерв" if reserve else "Записаться в Telegram"
                links_html.append(f'<a href="{esc(tg)}" rel="noopener">{label}</a>')
        links_html.append(f'<a href="#{cur_day}">ссылка на день</a>')
        parts.append(f'            <p class="sg-links">{" · ".join(links_html)}</p>')
        parts.append("        </article>")
    if cur_day is not None: parts.append("    </section>")
    if cur_month is not None: parts.append("</section>")
    parts.append("</section>")
    return "\n".join(parts)


# ---------- JSON-LD ----------
def archive_page(cfg, year, games):
    base = base_url(cfg)
    body = static_block(cfg, games, links=False, title=f"Игры {year} года",
                        note="Игры, которые уже прошли. Актуальные наборы — в расписании. Время московское (MSK, UTC+3).")
    return f"""<!doctype html>
<html lang="ru" data-theme="dark">
<head>
    <meta charset="utf-8">
    <meta name="viewport" content="width=device-width, initial-scale=1">
    <title>Архив {year} · Расписание Vireist</title>
    <meta name="description" content="Архив НРИ-игр мастера Vireist за {year} год: даты, системы, форматы и описания прошедших игр.">
    <link rel="canonical" href="{base}archive/{year}.html">
    <link rel="stylesheet" href="../css/style.css">
    <link rel="icon" type="image/png" href="../favicon.png">
    <script>try{{var t=localStorage.getItem('vireist-theme');if(t)document.documentElement.setAttribute('data-theme',t);}}catch(e){{}}</script>
</head>
<body class="archive">
<header class="topbar">
    <a class="logo" href="../">
        <span class="logo-v">V</span>
        <span class="logo-text"><strong>VIREIST</strong><small>расписание игр</small></span>
    </a>
    <nav class="nav">
        <a href="../">← расписание</a>
    </nav>
</header>
<main class="container">
    <section class="page-head">
        <div class="overline">VIREIST • АРХИВ СЕЗОНА</div>
        <h1 class="page-title">Архив {year}</h1>
        <p class="page-note">Игры, которые уже прошли. Актуальные наборы — <a href="../">в расписании</a>. Время московское.</p>
    </section>
{body}
</main>
<footer class="footer">
    <div class="container">
        <p><a href="../">← текущее расписание</a> • <a href="https://vireist.ru" target="_blank" rel="noopener">vireist.ru</a></p>
    </div>
</footer>
</body>
</html>
"""


def archive_links_block(cfg, years):
    if not years: return '<nav class="archive-links" aria-label="Архив расписания" hidden></nav>'
    items = " ".join(f'<a href="archive/{y}.html">{y}</a>' for y in sorted(years, reverse=True))
    return ('<nav class="archive-links" aria-label="Архив расписания">'
            '<span class="ar-label">архив сезонов</span>' + items + '</nav>')

def jsonld_block(cfg, games):
    base = base_url(cfg)
    loc = cfg.get("location") or "Москва"
    loc_name = loc if isinstance(loc, str) else loc.get("name", "Москва")
    graph = [{
        "@type": "Person", "@id": "https://vireist.ru/#vireist",
        "name": (cfg.get("brand") or {}).get("name", "Vireist"), "url": "https://vireist.ru",
    }]
    for g in games:
        y, m, d = map(int, g["date"].split("-"))
        t = str(g.get("time") or "")
        start = f"{g['date']}T{t}:00{TZ_SUFFIX}" if re.fullmatch(r"\d{2}:\d{2}", t) else g["date"]
        ev = {
            "@type": "Event",
            "name": g["name"],
            "startDate": start,
            "eventAttendanceMode": "https://schema.org/OfflineEventAttendanceMode",
            "eventStatus": "https://schema.org/EventScheduled",
            "inLanguage": "ru",
            "location": {"@type": "Place", "name": loc_name,
                         "address": {"@type": "PostalAddress", "addressLocality": loc_name, "addressCountry": "RU"}},
            "organizer": {"@id": "https://vireist.ru/#vireist"},
            "url": g.get("url") or day_url(cfg, g["date"]),
        }
        hours = max_hours(g.get("durationHours"))
        if hours and re.fullmatch(r"\d{2}:\d{2}", t):
            end = datetime(y, m, d, int(t[:2]), int(t[3:])) + timedelta(hours=hours)
            ev["endDate"] = end.strftime("%Y-%m-%dT%H:%M:00") + TZ_SUFFIX
        if g.get("description"): ev["description"] = g["description"]
        if g.get("cover"): ev["image"] = base + str(g["cover"]).lstrip("/")
        if isinstance(g.get("seatsTotal"), (int, float)): ev["maximumAttendeeCapacity"] = g["seatsTotal"]
        if isinstance(g.get("seatsLeft"), (int, float)): ev["remainingAttendeeCapacity"] = g["seatsLeft"]
        free = is_fest(g)
        price = "0" if free else re.sub(r"\D", "", str(g.get("price") or ""))
        if price:
            ev["offers"] = {
                "@type": "Offer", "price": price, "priceCurrency": "RUB",
                "availability": "https://schema.org/SoldOut" if is_full(g) else "https://schema.org/InStock",
                "url": g.get("url") or day_url(cfg, g["date"]),
            }
        if free: ev["isAccessibleForFree"] = True
        graph.append(ev)
    data = {"@context": "https://schema.org", "@graph": graph}
    return ('<script type="application/ld+json">\n'
            + json.dumps(data, ensure_ascii=False, indent=2)
            + "\n</script>")


# ---------- лента и llms.txt ----------

def feed(cfg, months, games, years):
    out = []
    for g in games:
        row = dict(g)
        row["dayUrl"] = day_url(cfg, g["date"])
        out.append(row)
    return {"site": base_url(cfg), "timezone": "Europe/Moscow",
            "months": [m for m in months if not CUTOFF or m >= CUTOFF],
            "archive": [{"year": y, "url": base_url(cfg) + "archive/" + y + ".html"} for y in sorted(years, reverse=True)],
            "games": out}


def llms_txt(cfg, games, years):
    base = base_url(cfg)
    lines = ["# Vireist — расписание НРИ-игр", "",
             "> Публичный календарь офлайн-игр мастера Vireist (Москва и область). Время московское (MSK, UTC+3). Запись через Telegram.", "",
             f"- Календарь: {base}", f"- Машинная лента (JSON): {base}schedule.json",
             "- Канал с анонсами: https://t.me/vireist_nri", "- Каталог игр: https://vireist.ru"]
    for y in sorted(years, reverse=True):
        lines.append(f"- Архив {y}: {base}archive/{y}.html")
    lines += ["", "## Ближайшие игры", ""]
    for g in games:
        seats = g.get("seatsLeft")
        s = f", свободно мест: {seats}" if isinstance(seats, (int, float)) else ""
        lines.append(f"- {g['date']} {g.get('time') or '??:??'} МСК · {g['name']} "
                     f"({g.get('system')}, {g.get('format')}, {price_text(g)}{s}) · {g.get('url') or day_url(cfg, g['date'])}")
    return "\n".join(lines) + "\n"


# ---------- вставка в index.html ----------

def inject(html_text, name, payload, fallback_anchor):
    start, end = f"<!-- {name}:START -->", f"<!-- {name}:END -->"
    block = start + "\n" + payload + "\n" + end
    if start in html_text and end in html_text:
        pattern = re.escape(start) + r".*?" + re.escape(end)
        return re.sub(pattern, lambda _: block, html_text, count=1, flags=re.S)
    if fallback_anchor not in html_text:
        raise SystemExit(f"В index.html нет ни маркеров {name}, ни якоря {fallback_anchor}")
    return html_text.replace(fallback_anchor, block + "\n" + fallback_anchor, 1)


def build():
    global CUTOFF
    cfg, months, games, problems = load_all()
    CUTOFF = window_cutoff(cfg, months)
    live = [g for g in games if g["date"][:7] >= CUTOFF]
    past = [g for g in games if g["date"][:7] < CUTOFF]
    by_year = {}
    for g in past: by_year.setdefault(g["date"][:4], []).append(g)

    ip = ROOT / "index.html"
    h = ip.read_text(encoding="utf-8")
    h = inject(h, "BUILD:JSONLD", jsonld_block(cfg, live), "</head>")
    h = inject(h, "BUILD:STATIC", static_block(cfg, live), "</main>")
    h = inject(h, "BUILD:ARCHIVE", archive_links_block(cfg, by_year.keys()), "</main>")
    with open(ip, "w", encoding="utf-8", newline="\n") as f: f.write(h)

    adir = ROOT / "archive"
    adir.mkdir(exist_ok=True)
    for y, gs in by_year.items():
        with open(adir / f"{y}.html", "w", encoding="utf-8", newline="\n") as f:
            f.write(archive_page(cfg, y, gs))
    for old in adir.glob("????.html"):
        if old.stem not in by_year: old.unlink()

    write_json(ROOT / "schedule.json", feed(cfg, months, live, by_year.keys()))
    with open(ROOT / "llms.txt", "w", encoding="utf-8", newline="\n") as f:
        f.write(llms_txt(cfg, live, by_year.keys()))
    print(f"Готово: на главной {len(live)} игр (с {CUTOFF}), в архиве {len(past)} игр / {len(by_year)} стр.")
    for p in problems: print("  ВНИМАНИЕ:", p)


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="Сборка статики расписания")
    ap.add_argument("--migrate", action="store_true", help="перевести data/*.json в компактный формат")
    args = ap.parse_args()
    if args.migrate:
        migrate()
    build()