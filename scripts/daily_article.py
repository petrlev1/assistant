#!/usr/bin/env python3
"""Ежедневная статья в блог RAGSTONE по спросу из Вордстата.

Тема — самая частая фраза из снимка `data/wordstat.json`, под которую в блоге
ещё нет статьи. Текст пишет Hermes (127.0.0.1:8642), факты — только из FACTS
ниже. Статья ложится в `articles/auto/<slug>.md`, метаданные — в
`articles/auto.json`; `articles.py` подхватывает их по mtime, поэтому
веб-сервер перезапускать не нужно. В конце — git commit + push.

Запуск (на сервере, из каталога проекта):

    ./venv/bin/python scripts/daily_article.py --dry-run   # только показать
    ./venv/bin/python scripts/daily_article.py             # опубликовать

Что скрипт НЕ делает: не трогает ручные статьи из `articles/*.md`, не правит
`articles.py`, не перезапускает сервисы.
"""

from __future__ import annotations

import argparse
import json
import os
import random
import re
import subprocess
import sys
import time
from datetime import datetime, time as dt_time, timedelta, timezone
from pathlib import Path

import httpx

MOSCOW = timezone(timedelta(hours=3))  # статьи датируются по Москве, сервер живёт в UTC
# Окно выпуска: статьи выходят между 13:00 и 03:00 МСК, по две в сутки — слоты
# выбираются случайно, поэтому публикации не выглядят как «ровно 09:00 каждый
# день», а один пропущенный тик не теряет выпуск.
WINDOW_START_HOUR = 13
WINDOW_END_HOUR = 3
DAILY_RELEASES = 2  # сколько статей должно выйти за одно окно
PROJECT_DIR = Path(__file__).resolve().parents[1]
SNAPSHOT = PROJECT_DIR / "data" / "wordstat.json"
STATE = PROJECT_DIR / "data" / "article_state.json"
AUTO_DIR = PROJECT_DIR / "articles" / "auto"
AUTO_JSON = PROJECT_DIR / "articles" / "auto.json"
LOG_DIR = PROJECT_DIR / "logs"

HERMES_API = "http://127.0.0.1:8642/v1/chat/completions"
MODEL = "hermes-agent"

# Факты о продукте: всё, что модель имеет право утверждать. Цены — только те,
# что опубликованы на сайте; любые другие цифры (экономия, проценты, сроки)
# запрещены, иначе статья врёт.
FACTS = """\
RAGSTONE — корпоративная RAG-платформа: документы компании превращаются в
чат-бота, который отвечает по базе знаний и показывает источник ответа.

Возможности:
- форматы: PDF (включая сканы), Word, Excel, CSV, TXT, картинки; OCR сканов;
- гибридный поиск: семантические эмбеддинги + лексический BM25 (понимает и
  перефразированный вопрос, и точный артикул);
- база знаний из сайта: указывается адрес, система обходит страницы; при
  обновлении сверяет карту сайта и переиндексирует только изменившиеся страницы;
- каждый ответ — со ссылкой на документ-первоисточник;
- у каждого пользователя или компании отдельная база знаний;
- настраивается характер бота: роль, стиль, приветствие, персональный промпт;
- история диалогов, аналитика запросов (топ вопросов, вопросы без ответа);
- точки входа: виджет на сайт, мессенджеры MAX и Telegram, API, CRM;
- облако файлов в комплекте: 1 ГБ на пользователя, поиск по содержимому,
  загруженный файл сразу попадает в базу знаний;
- развёртывание: облако сервиса, сервер компании или локально на ПК (пилот);
- есть вариант под 152-ФЗ, когда документы не должны покидать контур компании;
- цены и тарифы в статьях не называются вообще: вместо них ссылка на /prices;
- стек: PostgreSQL для метаданных, файловое хранилище, любая LLM — облачная
  или локальная на сервере клиента.

Запрещено придумывать: проценты экономии, сроки внедрения в днях, число
клиентов, сравнения с конкурентами по названиям. Цены, суммы и тарифы
запрещены полностью — вместо цифр всегда ссылка на страницу тарифов."""

# Куда можно вести внутренние ссылки (всё остальное — 404 или чужая страница).
ALLOWED_LINKS = {
    "/rag-sistema", "/ii-assistent-po-dokumentam", "/rag-152fz",
    "/chat-bot-po-praysu", "/ii-assistent-otdel-prodazh", "/widget-chat-bota-na-sait",
    "/prices", "/resheniya", "/docs", "/docs/prices", "/docs/widget", "/docs/chat",
    "/blog", "/blog/ii-agent-dlya-biznesa", "/blog/korporativnaya-baza-znaniy",
    "/blog/ii-dlya-biznesa-s-chego-nachat", "/blog/vnedrenie-ii-assistenta",
}

# Фразы, которые не годятся в тему: обучение, вакансии, скачивание, мусор
# из чужих тематик (rag n bone man — это музыка, а не RAG).
NOISE = re.compile(
    r"курс|обучен|школ|вакан|скачать|торрент|бесплатн(ый|ая)? (софт|программ)|"
    r"^rag$|rag (n|bone|men|man|human)|хоррор|песн|аккорд|"
    r"что такое (сон|любовь)|гдз|егэ|решу",
    re.I,
)
STOP_WORDS = {
    "и", "в", "во", "на", "с", "со", "для", "по", "как", "что", "это", "не",
    "а", "или", "без", "при", "из", "к", "ко", "у", "о", "об", "от", "до",
    "же", "ли", "бы", "чем", "кто", "где", "когда", "то", "все", "всё", "его",
    "её", "их", "мы", "вы", "он", "она", "они", "мой", "свой", "весь", "сам",
}


def log(message: str) -> None:
    print(f"[{datetime.now(MOSCOW).strftime('%H:%M:%S')}] {message}", flush=True)


def load_env() -> dict[str, str]:
    """Ключ API Hermes лежит в ~/.hermes/.env, а не в репозитории."""
    env: dict[str, str] = {}
    path = Path.home() / ".hermes" / ".env"
    if path.exists():
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            env[key.strip()] = value.strip().strip('"').strip("'")
    if not env.get("API_SERVER_KEY"):
        env["API_SERVER_KEY"] = os.environ.get("API_SERVER_KEY", "")
    return env


def call_hermes(system: str, prompt: str, timeout: int = 600) -> tuple[str, dict]:
    key = load_env().get("API_SERVER_KEY", "")
    if not key:
        raise RuntimeError("нет API_SERVER_KEY в ~/.hermes/.env")
    payload = {
        "model": MODEL,
        "messages": [{"role": "system", "content": system},
                     {"role": "user", "content": prompt}],
        "temperature": 0.6,
        "stream": False,
    }
    started = time.time()
    with httpx.Client(timeout=timeout) as client:
        response = client.post(HERMES_API, json=payload,
                               headers={"Authorization": f"Bearer {key}"})
        response.raise_for_status()
        data = response.json()
    content = (data.get("choices") or [{}])[0].get("message", {}).get("content") or ""
    usage = data.get("usage") or {}
    log(f"Hermes ответил за {time.time() - started:.0f} с, токены: "
        f"{usage.get('prompt_tokens', '?')} вход / {usage.get('completion_tokens', '?')} выход")
    return content, usage


def parse_json_response(content: str) -> dict:
    content = (content or "").strip()
    content = re.sub(r"^```(?:json)?\s*", "", content)
    content = re.sub(r"\s*```$", "", content)
    start = content.find("{")
    end = content.rfind("}")
    if start < 0 or end <= start:
        raise ValueError("в ответе нет JSON-объекта")
    return json.loads(content[start:end + 1], strict=False)


TRANSLIT = {
    "а": "a", "б": "b", "в": "v", "г": "g", "д": "d", "е": "e", "ё": "e",
    "ж": "zh", "з": "z", "и": "i", "й": "y", "к": "k", "л": "l", "м": "m",
    "н": "n", "о": "o", "п": "p", "р": "r", "с": "s", "т": "t", "у": "u",
    "ф": "f", "х": "h", "ц": "ts", "ч": "ch", "ш": "sh", "щ": "sch",
    "ъ": "", "ы": "y", "ь": "", "э": "e", "ю": "yu", "я": "ya",
}


def slugify(text: str) -> str:
    text = text.lower()
    text = re.sub(r"[-–—]+", " ", text)
    text = text.replace("ии", "ii")
    out = "".join(TRANSLIT.get(ch, ch) for ch in text)
    out = re.sub(r"[^a-z0-9]+", "-", out).strip("-")
    return out[:70].strip("-")


def load_snapshot() -> dict:
    with open(SNAPSHOT, encoding="utf-8") as f:
        return json.load(f)


def load_state() -> dict:
    if not STATE.exists():
        return {"used": []}
    try:
        with open(STATE, encoding="utf-8") as f:
            state = json.load(f)
        state.setdefault("used", [])
        return state
    except (OSError, ValueError):
        return {"used": []}


def save_state(state: dict) -> None:
    STATE.parent.mkdir(parents=True, exist_ok=True)
    with open(STATE, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=1)


def load_auto() -> dict:
    if not AUTO_JSON.exists():
        return {"articles": {}, "order": []}
    try:
        with open(AUTO_JSON, encoding="utf-8") as f:
            data = json.load(f)
        data.setdefault("articles", {})
        data.setdefault("order", [])
        return data
    except (OSError, ValueError):
        return {"articles": {}, "order": []}


def existing_titles() -> list[str]:
    """Заголовки уже опубликованных статей — и ручных, и автоматических."""
    sys.path.insert(0, str(PROJECT_DIR))
    import articles as blog  # noqa: PLC0415 — модуль проекта рядом

    blog.refresh()
    auto = load_auto()
    titles = [str(meta.get("h1", "")) for meta in blog.ARTICLES.values()]
    titles += [str(meta.get("h1", "")) for meta in auto["articles"].values()]
    return [t for t in titles if t]


def content_words(text: str) -> set[str]:
    """Значимые слова в грубой нормализации: «агенты» и «агент» — одно слово."""
    words = re.findall(r"[а-яёa-z0-9]+", text.lower().replace("ии-", "ии "))
    return {w[:5] for w in words if w not in STOP_WORDS and len(w) > 2}


def covered(phrase: str, titles: list[str], used: list[dict]) -> bool:
    """Тема уже закрыта статьёй или была использована раньше?"""
    if phrase.lower() in {str(u.get("phrase", "")).lower() for u in used}:
        return True
    words = content_words(phrase)
    if not words:
        return True
    for title in titles:
        if words <= content_words(title):
            return True
    return False


def pick_topic(snapshot: dict, state: dict) -> tuple[str, str, int] | None:
    """Самая частая фраза, под которую ещё нет статьи: (фраза, кластер, объём).

    Сначала курированная очередь data/topics.json (фразы из снимка + углы,
    нужные продукту). Если файла нет — разбираем снимок Вордстата напрямую.
    """
    titles = existing_titles()
    queue = load_topics()
    if queue:
        queue.sort(key=lambda item: -int(item.get("volume") or 0))
        for item in queue:
            phrase = str(item.get("phrase") or "").strip()
            if not phrase or covered(phrase, titles, state["used"]):
                continue
            return phrase, str(item.get("cluster") or "manual"), int(item.get("volume") or 0)
        return None
    clusters = snapshot.get("clusters") or {}
    rows: list[tuple[int, str, str]] = []
    for key, cluster in clusters.items():
        for phrase, volume in cluster.get("phrases", []):
            phrase = str(phrase).strip()
            if not phrase or NOISE.search(phrase):
                continue
            if phrase.lower() in {str(u.get("phrase", "")).lower() for u in state["used"]}:
                continue
            rows.append((int(volume), phrase, key))
    rows.sort(key=lambda row: -row[0])
    for volume, phrase, key in rows:
        if covered(phrase, titles, state["used"]):
            continue
        return phrase, key, volume
    return None


def cycle_of(now: datetime) -> str:
    """Дата начала окна, к которому относится момент now (окно переходит через полночь)."""
    day = now.date() if now.hour >= WINDOW_START_HOUR else (now - timedelta(days=1)).date()
    return day.isoformat()


def window_end(now: datetime) -> datetime:
    """Конец окна выпуска: 03:00 МСК следующего дня после его начала."""
    day = now.date() if now.hour >= WINDOW_START_HOUR else (now - timedelta(days=1)).date()
    return datetime.combine(day + timedelta(days=1), dt_time(WINDOW_END_HOUR, 0), MOSCOW)


def cycle_releases(state: dict, cycle: str) -> list[str]:
    """Слаги выпусков окна: старые state хранят строку, новые — список."""
    value = state.get("cycles", {}).get(cycle)
    if not value:
        return []
    return [value] if isinstance(value, str) else list(value)


def seed_cycles(state: dict) -> None:
    """Что уже вышло — из auto.json: старые выпуски писались без поля cycle."""
    cycles = state.setdefault("cycles", {})
    for slug, meta in load_auto()["articles"].items():
        key = str(meta.get("cycle") or meta.get("date") or "")
        if not key:
            continue
        known = cycle_releases(state, key)
        if slug not in known:
            known.append(slug)
        cycles[key] = known


def gate(state: dict, now: datetime, force: bool) -> tuple[bool, str]:
    """Публиковать сейчас? Возвращает (решение, причина)."""
    cycle = cycle_of(now)
    seed_cycles(state)
    done = cycle_releases(state, cycle)
    if force:
        return True, "принудительный выпуск"
    if len(done) >= DAILY_RELEASES:
        return False, f"выпуски {cycle} уже вышли: {len(done)} из {DAILY_RELEASES}"
    need = DAILY_RELEASES - len(done)
    slots = max(1, int((window_end(now) - now).total_seconds() // 3600))
    chance = min(1.0, need / slots)
    if random.random() >= chance:
        return False, f"слот не выпал (в окне осталось {slots} ч, нужно ещё {need})"
    return True, f"слот выпал (в окне осталось {slots} ч, нужно ещё {need})"


def load_topics() -> list[dict]:
    path = PROJECT_DIR / "data" / "topics.json"
    try:
        with open(path, encoding="utf-8") as f:
            return list(json.load(f).get("topics") or [])
    except (OSError, ValueError):
        return []


def build_prompt(topic: str, cluster: str, volume: int, titles: list[str],
                 angle: str = "") -> str:
    cluster_titles = {
        "agents": "ИИ-агенты", "knowledge": "базы знаний", "rag": "RAG-системы",
        "chatbot": "чат-боты", "assistants": "ИИ-ассистенты",
        "implementation": "внедрение ИИ", "business": "нейросети для бизнеса",
    }
    known = "\n".join(f"- {t}" for t in titles[:12])
    angle_block = f"\nРакурс статьи: {angle}." if angle else ""
    return f"""Напиши статью для блога компании RAGSTONE (ragstone.ru/blog).

Тема: «{topic}» — кластер «{cluster_titles.get(cluster, cluster)}», по Вордстату
{volume} запросов в месяц. Люди ищут именно такую формулировку, поэтому она
должна читаться в H1 и в лиде, но без «SEO-воды».{angle_block}

Уже опубликовано (не повторяй эти темы и не пересказывай их):
{known}

ФАКТЫ, которыми можно пользоваться:
{FACTS}

Требования к тексту:
1. h1 — 45–90 символов, по-русски, без кликбейта и без «в современном мире».
2. body — Markdown, 3800–6500 символов, 5–7 разделов `##`, без `#` и `###`,
   короткие абзацы по 2–4 предложения. Таблица допустима одна.
3. Практика важнее теории: критерии выбора, чек-листы, ошибки, примеры задач.
4. 2–3 внутренние ссылки строго из списка: {', '.join(sorted(ALLOWED_LINKS))}.
5. Заголовок статьи (title) — для `<title>`, 50–70 символов, в конце « | RAGSTONE».
6. description — 140–165 символов, для мета-тега.
7. excerpt — 150–200 символов, для карточки в блоге.
8. tags — 2 короткие метки по-русски.
9. Не придумывай цифры, проценты, сроки и кейсы. Цены, суммы и тарифы не
   упоминай вообще: вместо них — ссылка на страницу тарифов /prices. Не
   сравнивай с конкурентами по названиям.
10. Не вставляй CTA-блок и не пиши «попробуйте бесплатно» — это делает шаблон.

Верни ТОЛЬКО валидный JSON:
{{"title": "...", "description": "...", "h1": "...", "excerpt": "...",
  "tags": ["...", "..."], "minutes": 6, "body": "# ...\\n\\n..."}}"""


SYSTEM = (
    "Ты редактор блога RAGSTONE — российской корпоративной RAG-платформы. "
    "Пишешь практичные статьи для руководителей и ИТ-специалистов малого и "
    "среднего бизнеса: без маркетингового шума, без выдуманных цифр, простым "
    "русским языком. Ты знаешь, что RAG — это поиск по документам, а потом "
    "ответ модели на основе найденного, и не путаешь его с дообучением."
)


NEXT_LINKS = {
    "knowledge": [("/blog/korporativnaya-baza-znaniy", "что такое корпоративная база знаний"),
                  ("/ii-assistent-po-dokumentam", "ИИ-ассистент по документам компании")],
    "agents": [("/rag-sistema", "RAG-система для компании"),
               ("/blog/ii-agent-dlya-biznesa", "чем ИИ-агент отличается от чат-бота")],
    "rag": [("/rag-sistema", "RAG-система для компании"),
            ("/rag-152fz", "ассистент без облака, под 152-ФЗ")],
    "chatbot": [("/chat-bot-po-praysu", "чат-бот по прайсу и регламентам"),
                ("/widget-chat-bota-na-sait", "виджет чат-бота на сайт")],
    "assistants": [("/ii-assistent-po-dokumentam", "ИИ-ассистент по документам компании"),
                   ("/blog/ii-agent-dlya-biznesa", "чем агент отличается от чат-бота")],
    "implementation": [("/prices", "тарифы и что входит"),
                       ("/blog/vnedrenie-ii-assistenta", "как проходит внедрение ассистента")],
    "business": [("/rag-sistema", "RAG-система для компании"),
                 ("/blog/ii-dlya-biznesa-s-chego-nachat", "с чего начать с ИИ в бизнесе")],
    "manual": [("/rag-sistema", "RAG-система для компании"),
               ("/ii-assistent-po-dokumentam", "ИИ-ассистент по документам компании")],
}


def normalize_body(article: dict, cluster: str) -> None:
    """Довести тело до требований: H1 первой строкой и 2–3 внутренние ссылки.

    Модель не всегда ставит `# Заголовок` и почти всегда забывает ссылки —
    проще дособрать это кодом, чем гонять второй дорогой вызов ради формальностей.
    """
    body = str(article.get("body") or "").strip()
    h1 = str(article.get("h1") or "").strip()
    if not re.match(r"^# ", body):
        body = f"# {h1}\n\n{body}"
    if "/prices" not in body:
        body = body.rstrip() + (
            "\n\nТарифы и условия размещения — на странице [тарифов](/prices)."
        )
    if len(re.findall(r"\]\((/[^)\s]+)\)", body)) < 2:
        pairs = NEXT_LINKS.get(cluster) or NEXT_LINKS["manual"]
        extra = " ".join(f"[{title}]({url})" for url, title in pairs[:2])
        body = body.rstrip() + "\n\n## Что дальше\n\n" + extra + "."
    article["body"] = body


def validate(article: dict, topic: str) -> list[str]:
    problems: list[str] = []
    body = str(article.get("body") or "")
    h1 = str(article.get("h1") or "")
    title = str(article.get("title") or "")
    description = str(article.get("description") or "")
    if not 3500 <= len(body) <= 7500:
        problems.append(f"длина текста {len(body)} вне 3500–7500")
    if not 40 <= len(h1) <= 95:
        problems.append(f"h1 {len(h1)} символов вне 40–95")
    if not 45 <= len(title) <= 80:
        problems.append(f"title {len(title)} символов вне 45–80")
    if not 130 <= len(description) <= 175:
        problems.append(f"description {len(description)} символов вне 130–175")
    sections = len(re.findall(r"^## ", body, re.M))
    if not 4 <= sections <= 8:
        problems.append(f"разделов ## {sections}, нужно 4–8")
    if re.search(r"^### ", body, re.M):
        problems.append("в теле есть ### — разрешены только ##")
    if len(re.findall(r"^# ", body, re.M)) != 1:
        problems.append("в теле должен быть ровно один # (H1 статьи)")
    links = re.findall(r"\]\((/[^)\s]+)\)", body)
    allowed = set(ALLOWED_LINKS) | {f"/blog/{slug}" for slug in load_auto()["articles"]}
    bad = [link for link in links if link not in allowed]
    if bad:
        problems.append("ссылки вне белого списка: " + ", ".join(bad))
    if not 2 <= len(links) <= 5:
        problems.append(f"внутренних ссылок {len(links)}, нужно 2–5")
    low = body.lower()
    for word in ("долларов", "usd", "$"):
        if word in low:
            problems.append(f"в тексте есть «{word}» — валюту и цены провайдеров не пишем")
            break
    if re.search(r"₽|руб\.|рублей|(?<!\d)4 ?900|90 ?000|тыс\.? ?руб", body):
        problems.append("в тексте цена — в статьях цен нет, только ссылка на /prices")
    # Выдуманные метрики: «на 40%», «в 3 раза быстрее», «экономия 30%».
    if re.search(r"\d+\s?%|на \d+\s*(процент|раз)|в \d+\s*раз[а]? (быстрее|дешевле)", low):
        problems.append("в тексте выдуманная метрика (проценты/«в N раз»)")
    if re.search(r"экономи(я|ю) \d", low):
        problems.append("в тексте выдуманная экономия в цифрах")
    if "попробуйте бесплатно" in low:
        problems.append("CTA-блок делает шаблон, в тексте его быть не должно")
    if len(topic.split()) > 1 and topic.lower().split()[0] not in (h1 + " " + body).lower():
        problems.append("главное слово темы не попало в текст")
    return problems


def write_article(article: dict, slug: str, topic: str, cluster: str, volume: int,
                   cycle: str = "") -> None:
    AUTO_DIR.mkdir(parents=True, exist_ok=True)
    today = datetime.now(MOSCOW).date().isoformat()
    body = str(article["body"]).replace("\r\n", "\n").strip() + "\n"
    (AUTO_DIR / f"{slug}.md").write_text(body.replace("\n", "\r\n"), encoding="utf-8")

    auto = load_auto()
    auto["articles"][slug] = {
        "title": article["title"].strip(),
        "description": article["description"].strip(),
        "h1": article["h1"].strip(),
        "date": today,
        "updated": today,
        "minutes": int(article.get("minutes") or 6),
        "excerpt": article["excerpt"].strip(),
        "tags": list(article.get("tags") or [])[:3],
        "related": [link for link in re.findall(r"\]\((/blog/[^)\s]+)\)", article["body"])][:3],
        "topic": topic,
        "cluster": cluster,
        "volume": volume,
        "cycle": cycle or today,
    }
    auto["order"] = [slug] + [s for s in auto["order"] if s != slug]
    AUTO_JSON.write_text(json.dumps(auto, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")


def git_publish(slug: str, topic: str) -> None:
    def run(*args: str, check: bool = True) -> subprocess.CompletedProcess:
        return subprocess.run(args, cwd=PROJECT_DIR, capture_output=True, text=True, check=check)

    pull = run("git", "pull", "--ff-only", "-q", check=False)
    if pull.returncode != 0:
        raise RuntimeError(f"git pull не прошёл: {pull.stderr.strip()[:300]}")
    run("git", "add", f"articles/auto/{slug}.md", "articles/auto.json", "data/article_state.json")
    message = f"Блог: статья «{topic}» (ежедневный выпуск по спросу Вордстата)"
    run("git", "commit", "-q", "-m", message)
    run("git", "push", "-q", "origin", "HEAD")
    log("опубликовано: " + run("git", "log", "--oneline", "-1").stdout.strip())


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--dry-run", action="store_true", help="сгенерировать, но не писать и не коммитить")
    parser.add_argument("--no-push", action="store_true", help="записать файлы, но не коммитить")
    parser.add_argument("--topic", help="взять конкретную фразу вместо очереди")
    parser.add_argument("--force", action="store_true",
                        help="опубликовать сейчас, минуя окно и проверку «уже вышло»")
    args = parser.parse_args(argv)

    LOG_DIR.mkdir(exist_ok=True)
    snapshot = load_snapshot()
    state = load_state()

    now = datetime.now(MOSCOW)
    publish, reason = gate(state, now, args.force)
    log(f"выпуск {cycle_of(now)}: {reason}")
    if not publish:
        return 0

    if args.topic:
        topic, cluster, volume = args.topic, "manual", 0
    else:
        picked = pick_topic(snapshot, state)
        if not picked:
            log("очередь тем пуста — все фразы из снимка уже закрыты статьями")
            return 0
        topic, cluster, volume = picked
    log(f"тема: «{topic}» (кластер {cluster}, {volume} запросов/мес)")

    titles = existing_titles()
    angle = next((str(item.get("angle") or "") for item in load_topics()
                  if str(item.get("phrase") or "").strip().lower() == topic.lower()), "")
    prompt = build_prompt(topic, cluster, volume, titles, angle)
    content, _usage = call_hermes(SYSTEM, prompt)
    article = parse_json_response(content)

    normalize_body(article, cluster)
    problems = validate(article, topic)
    if problems:
        log("статья не прошла проверку: " + "; ".join(problems))
        if args.dry_run:
            print(content[:4000])
        return 1

    slug = slugify(topic)
    taken = set(load_auto()["articles"])
    sys.path.insert(0, str(PROJECT_DIR))
    import articles as blog  # noqa: PLC0415 — модуль проекта рядом
    taken |= set(blog.ARTICLES)
    while slug in taken or (AUTO_DIR / f"{slug}.md").exists() or (PROJECT_DIR / "articles" / f"{slug}.md").exists():
        slug += "-2"
    log(f"готово: «{article['h1']}», {len(article['body'])} знаков, slug {slug}")

    if args.dry_run:
        print("\n" + article["body"][:1500] + "\n…")
        return 0

    write_article(article, slug, topic, cluster, volume, cycle_of(now))
    releases = cycle_releases(state, cycle_of(now))
    releases.append(slug)
    state.setdefault("cycles", {})[cycle_of(now)] = releases
    state["used"].append({
        "phrase": topic, "cluster": cluster, "volume": volume,
        "slug": slug, "date": datetime.now(MOSCOW).date().isoformat(),
    })
    save_state(state)

    if args.no_push:
        log("файлы записаны, коммит отключён (--no-push)")
        return 0
    git_publish(slug, topic)

    # Анонс в MAX: сбой мессенджера не должен отменять уже опубликованную статью.
    try:
        sys.path.insert(0, str(PROJECT_DIR / "scripts"))
        import max_publish  # noqa: PLC0415 — модуль лежит рядом
        meta = load_auto()["articles"].get(slug) or {}
        body = (AUTO_DIR / f"{slug}.md").read_text(encoding="utf-8")
        ok, info = max_publish.publish(meta, slug, body)
        log("MAX: анонс отправлен" if ok else f"MAX: анонс не ушёл ({info})")
    except Exception as exc:  # noqa: BLE001
        log(f"MAX: ошибка {type(exc).__name__}: {exc}")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:  # noqa: BLE001 — cron должен видеть причину в логе
        import traceback
        log(f"ОШИБКА: {type(exc).__name__}: {exc}")
        traceback.print_exc()
        sys.exit(1)
