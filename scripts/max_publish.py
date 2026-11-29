#!/usr/bin/env python3
"""Анонс статьи блога в MAX (max.ru) через Bot API.

Зачем отдельный модуль: MAX требует корневой сертификат Минцифры и держит
лимит 2 сообщения в секунду — это уже решено в `max_bot.py` приложения, поэтому
здесь только сборка текста и выбор получателя. Токен в файлы и в git не
пишется: берётся из переменной окружения MAX_BOT_TOKEN или из таблицы
`max_channels` (тот же бот, что отвечает пользователям в MAX).

Получатель — `data/max_chat.json`: {"chat_id": <id>, "enabled": true}.
ID чата не секрет, поэтому он в репозитории; токена там нет.

Запуск вручную:

    ./venv/bin/python scripts/max_publish.py --dry-run          # показать текст
    ./venv/bin/python scripts/max_publish.py --slug <slug>      # отправить
    ./venv/bin/python scripts/max_publish.py --slug <slug> --text "..."

Из ежедневного конвейера вызывается сам: daily_article.py после публикации.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from datetime import datetime
from pathlib import Path

PROJECT_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_DIR))

SITE = "https://ragstone.ru"
CONFIG = PROJECT_DIR / "data" / "max_chat.json"
AUTO_JSON = PROJECT_DIR / "articles" / "auto.json"
BOT_USERNAME = "se14349416_bot"
TEXT_LIMIT = 3500          # лимит MAX 4000, оставляем запас


def log(message: str) -> None:
    print(f"[{datetime.now().strftime('%H:%M:%S')}] MAX: {message}", flush=True)


def load_token() -> str:
    """Токен бота: переменная окружения, иначе строка из max_channels."""
    token = (os.environ.get("MAX_BOT_TOKEN") or "").strip()
    if token:
        return token
    cfg_path = PROJECT_DIR / "db_config.json"
    if not cfg_path.exists():
        return ""
    try:
        import psycopg2  # noqa: PLC0415 — нужен только здесь

        cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
        conn = psycopg2.connect(
            host=cfg["db_host"], port=cfg["db_port"], dbname=cfg["db_name"],
            user=cfg["db_user"], password=cfg["db_password"], connect_timeout=5,
        )
        try:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT token FROM max_channels WHERE bot_username = %s AND active LIMIT 1",
                    (BOT_USERNAME,),
                )
                row = cur.fetchone()
        finally:
            conn.close()
        return (row[0] if row else "") or ""
    except Exception as exc:  # noqa: BLE001 — без токена просто не публикуем
        log(f"токен не получен: {type(exc).__name__}")
        return ""


def load_config() -> dict:
    if not CONFIG.exists():
        return {}
    try:
        return json.loads(CONFIG.read_text(encoding="utf-8"))
    except ValueError:
        return {}


def short_text(body: str, limit: int = 2400, max_paragraphs: int = 5) -> str:
    """Лид и первый раздел статьи — анонс, который читают в мессенджере.

    Берём абзацы до второго заголовка `##`, выбрасываем таблицы: в MAX они
    превращаются в кашу из палок, а ссылок и так хватает в самой статье.
    """
    text = body.replace("\r\n", "\n").strip()
    paragraphs: list[str] = []
    buf: list[str] = []
    sections = 0

    def flush() -> None:
        para = " ".join(
            line.strip() for line in buf
            if line.strip() and not line.strip().startswith("|")
        ).strip()
        buf.clear()
        if para:
            paragraphs.append(para)

    for line in text.split("\n"):
        stripped = line.strip()
        if stripped.startswith("## "):
            flush()
            sections += 1
            if sections > 1:      # первый раздел закончился
                break
            continue
        if stripped.startswith("# "):   # H1 уходит в заголовок поста
            continue
        if not stripped:
            flush()
            continue
        buf.append(line)
    flush()

    chosen: list[str] = []
    total = 0
    for para in paragraphs:
        if len(chosen) >= max_paragraphs or total + len(para) > limit:
            break
        chosen.append(para)
        total += len(para)
    return "\n\n".join(chosen) or text[:limit]


def build_message(meta: dict, slug: str, body: str) -> str:
    url = f"{SITE}/blog/{slug}"
    title = str(meta.get("h1") or meta.get("title") or "").strip()
    text = f"{title}\n\n{short_text(body)}\n\nЧитать статью: {url}"
    return text[:TEXT_LIMIT]


def mark_posted(slug: str, when: str) -> None:
    """Запомнить факт анонса в articles/auto.json (slug -> max_posted_at)."""
    try:
        auto = json.loads(AUTO_JSON.read_text(encoding="utf-8"))
        meta = auto["articles"].get(slug)
        if meta is None:
            return
        meta["max_posted_at"] = when
        AUTO_JSON.write_text(json.dumps(auto, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    except Exception as exc:  # noqa: BLE001 — отметка не важнее самого поста
        log(f"не удалось записать отметку об анонсе: {type(exc).__name__}")


def publish(meta: dict, slug: str, body: str, dry_run: bool = False,
            force: bool = False) -> tuple[bool, str]:
    """Отправить анонс. Возвращает (успех, текст или причина отказа)."""
    text = build_message(meta, slug, body)
    if dry_run:
        return True, text

    # Один пост в день: статью анонсируем ровно один раз, даже если конвейер
    # перезапустят или статью перезапишут.
    if meta.get("max_posted_at") and not force:
        return False, f"анонс этой статьи уже уходил {meta['max_posted_at']}"

    cfg = load_config()
    if not cfg.get("enabled", True):
        return False, "публикация в MAX выключена в data/max_chat.json"
    chat_id = cfg.get("chat_id")
    if not chat_id:
        return False, "в data/max_chat.json нет chat_id"

    token = load_token()
    if not token:
        return False, "нет токена бота (MAX_BOT_TOKEN или max_channels)"

    try:
        import max_bot  # noqa: PLC0415 — модуль приложения
    except Exception as exc:  # noqa: BLE001
        return False, f"max_bot недоступен: {type(exc).__name__}: {exc}"

    ok, err = max_bot.send_text(token, text, chat_id=chat_id)
    if ok:
        mark_posted(slug, datetime.now().strftime("%Y-%m-%d %H:%M"))
    return (True, text) if ok else (False, str(err or "не отправлено"))


def _last_article() -> tuple[dict, str, str]:
    auto = json.loads(AUTO_JSON.read_text(encoding="utf-8"))
    slug = auto["order"][0]
    meta = auto["articles"][slug]
    body = (PROJECT_DIR / "articles" / "auto" / f"{slug}.md").read_text(encoding="utf-8")
    return meta, slug, body


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Анонс статьи блога в MAX")
    parser.add_argument("--slug", help="slug статьи (по умолчанию — последняя)")
    parser.add_argument("--dry-run", action="store_true", help="напечатать текст, ничего не отправлять")
    parser.add_argument("--force", action="store_true", help="отправить, даже если анонс уже уходил")
    parser.add_argument("--text", help="отправить произвольный текст вместо анонса")
    args = parser.parse_args(argv)

    if args.text:
        cfg, token = load_config(), load_token()
        if not token or not cfg.get("chat_id"):
            log("не настроено: нет токена или chat_id")
            return 1
        if args.dry_run:
            print(args.text)
            return 0
        import max_bot  # noqa: PLC0415

        ok, err = max_bot.send_text(token, args.text, chat_id=cfg["chat_id"])
        log("отправлено" if ok else f"ошибка: {err}")
        return 0 if ok else 1

    if args.slug:
        auto = json.loads(AUTO_JSON.read_text(encoding="utf-8"))
        meta = auto["articles"].get(args.slug)
        if not meta:
            log(f"статья {args.slug} не найдена в articles/auto.json")
            return 1
        body = (PROJECT_DIR / "articles" / "auto" / f"{args.slug}.md").read_text(encoding="utf-8")
        slug = args.slug
    else:
        meta, slug, body = _last_article()

    ok, info = publish(meta, slug, body, dry_run=args.dry_run, force=args.force)
    if args.dry_run:
        print(info)
        return 0
    log(f"«{meta.get('h1')}» → {'отправлено' if ok else 'не отправлено: ' + info}")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
