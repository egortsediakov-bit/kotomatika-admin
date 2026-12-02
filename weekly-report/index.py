"""
Котоматика — еженедельный отчёт в Telegram.
Yandex Cloud Function (Python 3.12), запускается таймером каждую среду.

Собирает за последние 7 дней (со сравнением с предыдущей неделей):
  * Яндекс Метрика — визиты, источники, заявки и другие цели;
  * Яндекс Директ — показы, клики, расход, заявки по кампаниям (Reports API);
  * подписка Яндекс Бизнеса — визиты и заявки по её кампании (через Метрику:
    у подписки нет открытого API, расход смотрите в кабинете Бизнеса).

Переменные окружения (секреты — только в Yandex Cloud, НЕ в GitHub):
  TELEGRAM_BOT_TOKEN   токен бота от BotFather
  TELEGRAM_CHAT_ID     id чата/группы, куда слать отчёт
  YANDEX_OAUTH_TOKEN   OAuth-токен Яндекса с правами metrika:read и direct:api
Необязательные (есть значения по умолчанию):
  METRIKA_COUNTER      112505956
  DIRECT_CLIENT_LOGIN  логин рекламодателя в Директе (нужен только агентским аккаунтам)
  BUSINESS_CAMPAIGN    55794841 — номер кампании подписки Яндекс Бизнеса
  DIRECT_ENABLED       "1" — запрашивать Директ (поставьте "0", пока нет доступа к API)
"""
import datetime as dt
import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request

METRIKA_API = "https://api-metrika.yandex.net/stat/v1/data"
DIRECT_REPORTS_API = "https://api.direct.yandex.com/json/v5/reports"

# Цели Метрики (созданы 02.12.2026). Порядок = порядок строк в отчёте.
GOALS = [
    ("713167758", "★ Заявки с сайта (дошли)"),
    ("612088396", "Отправки формы (все)"),
    ("713155267", "Прошли тест на пробелы"),
    ("713157195", "Кнопка Telegram"),
    ("612729586", "Переход в мессенджер"),
    ("662973411", "Клик по телефону"),
]
LEAD_GOAL = GOALS[0][0]

SOURCE_NAMES = {
    "ad": "Реклама", "organic": "Поиск", "direct": "Прямые заходы",
    "referral": "Ссылки с сайтов", "social": "Соцсети", "internal": "Внутренние",
    "messenger": "Мессенджеры", "email": "Почта", "recommend": "Рекомендации",
    "saved": "Сохранённые страницы", "undefined": "Не определено",
}

# fetch можно подменить в тестах: fetch(url, data=None, headers=None) -> (status, headers, body_text)
def _fetch(url, data=None, headers=None, timeout=25):
    req = urllib.request.Request(url, data=data, headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, dict(r.headers), r.read().decode("utf-8")
    except urllib.error.HTTPError as e:
        return e.code, dict(e.headers or {}), e.read().decode("utf-8", "replace")


fetch = _fetch


# ---------- периоды ----------
def periods(today=None):
    """Текущая неделя: 7 полных дней до вчера включительно; прошлая — 7 дней до неё."""
    today = today or (dt.datetime.utcnow() + dt.timedelta(hours=3)).date()  # МСК
    end = today - dt.timedelta(days=1)
    start = end - dt.timedelta(days=6)
    prev_end = start - dt.timedelta(days=1)
    prev_start = prev_end - dt.timedelta(days=6)
    return (start, end), (prev_start, prev_end)


# ---------- Метрика ----------
def metrika(params, token):
    url = METRIKA_API + "?" + urllib.parse.urlencode(params)
    status, _, body = fetch(url, headers={"Authorization": "OAuth " + token})
    if status != 200:
        raise RuntimeError(f"Метрика {status}: {body[:200]}")
    return json.loads(body)


def metrika_totals(counter, token, d1, d2):
    metrics = ["ym:s:visits", "ym:s:users", "ym:s:bounceRate", "ym:s:avgVisitDurationSeconds"]
    metrics += [f"ym:s:goal{g}reaches" for g, _ in GOALS]
    data = metrika({"ids": counter, "metrics": ",".join(metrics), "date1": d1.isoformat(),
                    "date2": d2.isoformat(), "accuracy": "full"}, token)
    t = data.get("totals") or [0] * len(metrics)
    res = {"visits": t[0], "users": t[1], "bounce": t[2], "duration": t[3]}
    for i, (g, _) in enumerate(GOALS):
        res[g] = t[4 + i]
    return res


def metrika_sources(counter, token, d1, d2):
    data = metrika({"ids": counter, "dimensions": "ym:s:lastsignTrafficSource",
                    "metrics": f"ym:s:visits,ym:s:goal{LEAD_GOAL}reaches",
                    "date1": d1.isoformat(), "date2": d2.isoformat(),
                    "sort": "-ym:s:visits", "limit": 10, "accuracy": "full"}, token)
    rows = []
    for row in data.get("data", []):
        dim = row["dimensions"][0]
        key = dim.get("id") or ""
        name = SOURCE_NAMES.get(key, dim.get("name") or key)
        rows.append((name, row["metrics"][0], row["metrics"][1]))
    return rows


def metrika_campaign(counter, token, d1, d2, campaign_id):
    """Визиты и заявки по кампании Директа (по номеру) — для подписки Яндекс Бизнеса."""
    data = metrika({"ids": counter, "dimensions": "ym:s:lastsignDirectClickOrder",
                    "metrics": f"ym:s:visits,ym:s:goal{LEAD_GOAL}reaches,ym:s:goal612088396reaches",
                    "date1": d1.isoformat(), "date2": d2.isoformat(), "limit": 50,
                    "accuracy": "full"}, token)
    visits = leads = forms = 0
    for row in data.get("data", []):
        name = str(row["dimensions"][0].get("name") or "") + " " + str(row["dimensions"][0].get("id") or "")
        if str(campaign_id) in name:
            visits += row["metrics"][0]
            leads += row["metrics"][1]
            forms += row["metrics"][2]
    return {"visits": visits, "leads": leads, "forms": forms}


# ---------- Директ ----------
def direct_report(token, d1, d2, client_login=None, attempts=6):
    body = {"params": {
        "SelectionCriteria": {"DateFrom": d1.isoformat(), "DateTo": d2.isoformat()},
        "Goals": [LEAD_GOAL],
        "AttributionModels": ["LSCCD"],
        "FieldNames": ["CampaignName", "Impressions", "Clicks", "Cost", "Conversions"],
        "ReportName": f"kotomatika-weekly-{d1.isoformat()}-{d2.isoformat()}",
        "ReportType": "CAMPAIGN_PERFORMANCE_REPORT",
        "DateRangeType": "CUSTOM_DATE",
        "Format": "TSV",
        "IncludeVAT": "NO",
    }}
    headers = {"Authorization": "Bearer " + token, "Accept-Language": "ru",
               "processingMode": "auto", "returnMoneyInMicros": "false",
               "skipReportHeader": "true", "skipReportSummary": "true",
               "Content-Type": "application/json; charset=utf-8"}
    if client_login:
        headers["Client-Login"] = client_login
    data = json.dumps(body).encode("utf-8")
    for _ in range(attempts):
        status, h, text = fetch(DIRECT_REPORTS_API, data=data, headers=headers)
        if status == 200:
            return parse_tsv(text)
        if status in (201, 202):
            wait = int({k.lower(): v for k, v in h.items()}.get("retryin", "5") or 5)
            time.sleep(min(max(wait, 1), 10))
            continue
        raise RuntimeError(f"Директ {status}: {text[:300]}")
    raise RuntimeError("Директ: отчёт не успел сформироваться, попробуем на следующей неделе")


def parse_tsv(text):
    lines = [l for l in text.strip().splitlines() if l.strip()]
    if not lines:
        return []
    header = lines[0].split("\t")
    rows = []
    for line in lines[1:]:
        cells = dict(zip(header, line.split("\t")))
        conv_key = next((k for k in header if k.startswith("Conversions")), None)
        rows.append({
            "name": cells.get("CampaignName", "—"),
            "impressions": _num(cells.get("Impressions")),
            "clicks": _num(cells.get("Clicks")),
            "cost": _num(cells.get("Cost")),
            "conversions": _num(cells.get(conv_key)) if conv_key else 0,
        })
    return rows


def _num(v):
    try:
        return float(str(v).replace(",", ".")) if v not in (None, "", "--") else 0.0
    except ValueError:
        return 0.0


# ---------- форматирование ----------
def fmt_int(x):
    return f"{int(round(x or 0)):,}".replace(",", " ")


def delta(cur, prev):
    cur, prev = cur or 0, prev or 0
    if prev == 0:
        return "" if cur == 0 else " (новое)"
    p = (cur - prev) / prev * 100
    arrow = "▲" if p > 0 else "▼" if p < 0 else "="
    return f" ({arrow}{abs(p):.0f}%)"


def esc(s):
    return str(s).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def build_message(week, prev_week, cur, prev, sources, business, direct, errors):
    (d1, d2) = week
    lines = [f"<b>📊 Котоматика: неделя {d1:%d.%m}–{d2:%d.%m}</b>",
             "<i>в скобках — изменение к прошлой неделе</i>", ""]
    if cur:
        lines += ["<b>Сайт (Метрика)</b>",
                  f"Визиты: {fmt_int(cur['visits'])}{delta(cur['visits'], prev and prev['visits'])}",
                  f"Посетители: {fmt_int(cur['users'])}{delta(cur['users'], prev and prev['users'])}",
                  f"Отказы: {cur['bounce']:.0f}% · время на сайте: {int(cur['duration']//60)} мин {int(cur['duration']%60)} с",
                  ""]
        lines.append("<b>Цели</b>")
        for g, title in GOALS:
            lines.append(f"{title}: {fmt_int(cur[g])}{delta(cur[g], prev and prev[g])}")
        if cur["visits"]:
            lines.append(f"Конверсия в заявку: {cur[LEAD_GOAL] / cur['visits'] * 100:.1f}%")
        lines.append("")
    if sources:
        lines.append("<b>Откуда пришли</b> (визиты · заявки)")
        for name, v, l in sources:
            lines.append(f"• {esc(name)}: {fmt_int(v)} · {fmt_int(l)}")
        lines.append("")
    if direct is not None:
        lines.append("<b>Яндекс Директ</b>")
        if not direct:
            lines.append("Показов не было (кампания не запущена или нет денег на балансе)")
        for r in direct:
            cpc = r["cost"] / r["clicks"] if r["clicks"] else 0
            cpl = r["cost"] / r["conversions"] if r["conversions"] else 0
            lines.append(f"• {esc(r['name'])}")
            lines.append(f"  показы {fmt_int(r['impressions'])} · клики {fmt_int(r['clicks'])} · "
                         f"расход {fmt_int(r['cost'])} ₽ (без НДС)")
            lines.append(f"  клик {cpc:.0f} ₽ · заявки {fmt_int(r['conversions'])}"
                         + (f" · заявка {cpl:.0f} ₽" if r["conversions"] else ""))
        lines.append("")
    if business is not None:
        lines += ["<b>Подписка Яндекс Бизнеса</b>",
                  f"Визиты: {fmt_int(business['visits'])} · отправки формы: {fmt_int(business['forms'])} · "
                  f"заявки: {fmt_int(business['leads'])}",
                  "<i>расход — в кабинете Бизнеса, API у подписки нет</i>", ""]
    if errors:
        lines.append("⚠️ Не удалось получить: " + "; ".join(esc(e) for e in errors))
    return "\n".join(lines).strip()


def send_telegram(token, chat_id, text):
    data = urllib.parse.urlencode({"chat_id": chat_id, "text": text, "parse_mode": "HTML",
                                   "disable_web_page_preview": "true"}).encode()
    status, _, body = fetch(f"https://api.telegram.org/bot{token}/sendMessage", data=data,
                            headers={"Content-Type": "application/x-www-form-urlencoded"})
    if status != 200:
        raise RuntimeError(f"Telegram {status}: {body[:200]}")


# ---------- точка входа ----------
def run(env=None, today=None):
    env = env or os.environ
    token = env["YANDEX_OAUTH_TOKEN"]
    counter = env.get("METRIKA_COUNTER", "112505956")
    week, prev_week = periods(today)
    errors = []
    cur = prev = sources = business = None
    direct = None
    try:
        cur = metrika_totals(counter, token, *week)
        prev = metrika_totals(counter, token, *prev_week)
        sources = metrika_sources(counter, token, *week)
    except Exception as e:  # noqa: BLE001
        errors.append(f"Метрика ({e})")
    try:
        business = metrika_campaign(counter, token, *week, env.get("BUSINESS_CAMPAIGN", "55794841"))
    except Exception as e:  # noqa: BLE001
        errors.append(f"Бизнес ({e})")
    if env.get("DIRECT_ENABLED", "1") == "1":
        try:
            direct = direct_report(token, *week, client_login=env.get("DIRECT_CLIENT_LOGIN"))
        except Exception as e:  # noqa: BLE001
            errors.append(f"Директ ({e})")
    text = build_message(week, prev_week, cur, prev, sources, business, direct, errors)
    send_telegram(env["TELEGRAM_BOT_TOKEN"], env["TELEGRAM_CHAT_ID"], text)
    return text


def handler(event, context):
    text = run()
    return {"statusCode": 200, "body": json.dumps({"ok": True, "length": len(text)}, ensure_ascii=False)}
