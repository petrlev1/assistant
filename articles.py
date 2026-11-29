"""Статьи блога: информационные запросы («база знаний», «ИИ для бизнеса»).

Тексты лежат в articles/*.md (markdown), метаданные — здесь. Рендер markdown —
docs_renderer.render(), тот же, что в публичной документации.
"""

import json
import os

BLOG_INTRO = (
    "Практика внедрения ИИ в работу с документами: как выбрать систему, "
    "с чего начать пилот и какие документы действительно нужны. Без обещаний "
    "и без «трансформации» — только то, что можно проверить."
)

ARTICLES = {
    "ii-agent-dlya-biznesa": {
 "title": "ИИ-агент для бизнеса: чем отличается от чат-бота | RAGSTONE",
 "description": "Чем ИИ-агент отличается от чат-бота и ассистента, какие агенты уже работают в компаниях, где они окупаются и что нужно для запуска без разработчиков.",
 "h1": "ИИ-агент для бизнеса: чем отличается от чат-бота и где реально работает",
 "date": "2026-11-29",
 "updated": "2026-11-29",
 "minutes": 7,
 "excerpt": "Разбираем разницу между ботом, ассистентом и агентом, три типа агентов, которые уже работают в компаниях, критерии окупаемости и чек-лист запуска.",
 "tags": [
  "ии агенты",
  "чат-боты"
 ],
 "related": [
  "/rag-sistema",
  "/ii-assistent-po-dokumentam",
  "/blog/korporativnaya-baza-znaniy"
 ]
},
    "korporativnaya-baza-znaniy": {
 "title": "Корпоративная база знаний: что это и как выбрать | RAGSTONE",
 "description": "Что такое корпоративная база знаний, когда она окупается, чем отличается от файлового сервера и wiki, и по каким критериям её выбирать.",
 "h1": "Корпоративная база знаний: что это, зачем нужна и как выбрать",
 "date": "2026-11-03",
 "updated": "2026-11-03",
 "minutes": 7,
 "excerpt": "Разбираем, что считать корпоративной базой знаний, чем она отличается от папки с документами и wiki, и по каким семи критериям её выбирать.",
 "tags": [
  "база знаний",
  "выбор системы"
 ],
 "related": [
  "/ii-assistent-po-dokumentam",
  "/rag-152fz",
  "/blog/vnedrenie-ii-assistenta"
 ]
},
    "ii-dlya-biznesa-s-chego-nachat": {
 "title": "ИИ для бизнеса: с чего начать без команды разработчиков | RAGSTONE",
 "description": "Три типа задач, которые ИИ закрывает сегодня, как выбрать первый сценарий, чего ждать не стоит и план внедрения на 30 дней без разработчиков.",
 "h1": "ИИ для бизнеса: с чего начать, если нет команды разработчиков",
 "date": "2026-11-03",
 "updated": "2026-11-03",
 "minutes": 6,
 "excerpt": "Какие задачи ИИ решает в компании сегодня, как выбрать первую, что нужно для запуска и почему интеграции с CRM на старте не нужны.",
 "tags": [
  "ИИ для бизнеса",
  "внедрение"
 ],
 "related": [
  "/rag-sistema",
  "/widget-chat-bota-na-sait",
  "/blog/korporativnaya-baza-znaniy"
 ]
},
    "vnedrenie-ii-assistenta": {
 "title": "Как внедрить ИИ-ассистента по документам за две недели | RAGSTONE",
 "description": "Пошаговый план пилота: документы и доступы в первую неделю, проверка качества и запуск во вторую, метрики результата и что делать после.",
 "h1": "Как внедрить ИИ-ассистента по документам за две недели",
 "date": "2026-11-03",
 "updated": "2026-11-03",
 "minutes": 6,
 "excerpt": "План пилота по дням: какие документы взять, как проверять ответы, какие метрики считать и почему проект проваливается без критерия успеха.",
 "tags": [
  "внедрение",
  "пилот"
 ],
 "related": [
  "/ii-assistent-po-dokumentam",
  "/chat-bot-po-praysu",
  "/blog/ii-dlya-biznesa-s-chego-nachat"
 ]
},
}

ORDER = ["ii-agent-dlya-biznesa", "korporativnaya-baza-znaniy", "ii-dlya-biznesa-s-chego-nachat", "vnedrenie-ii-assistenta"]

# Статьи, которые пишет scripts/daily_article.py, лежат в articles/auto.json:
# их не вписывают в этот файл руками. Подхватываем по mtime на каждом запросе —
# иначе после ежедневной публикации пришлось бы перезапускать веб-сервер.
_BASE_DIR = os.path.dirname(os.path.abspath(__file__))
_AUTO_PATH = os.path.join(_BASE_DIR, "articles", "auto.json")
MANUAL_ORDER = list(ORDER)
_auto_mtime = 0.0


def refresh() -> None:
    """Подхватить новые статьи из articles/auto.json, если файл изменился."""
    global _auto_mtime
    try:
        mtime = os.path.getmtime(_AUTO_PATH)
    except OSError:
        return
    if mtime <= _auto_mtime:
        return
    try:
        with open(_AUTO_PATH, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return
    for slug, meta in (data.get("articles") or {}).items():
        if not isinstance(meta, dict) or "h1" not in meta or "date" not in meta:
            continue
        meta.setdefault("tags", [])
        meta.setdefault("related", [])
        meta.setdefault("minutes", 6)
        meta.setdefault("updated", meta["date"])
        ARTICLES[slug] = meta
    auto_order = [s for s in (data.get("order") or []) if s in ARTICLES]
    ORDER[:] = auto_order + [s for s in MANUAL_ORDER if s not in auto_order]
    _auto_mtime = mtime


refresh()
