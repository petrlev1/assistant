# web_app.py - Веб-интерфейс для RAG-системы (с авторизацией)
from flask import Flask, render_template, request, jsonify, session, redirect, url_for, flash, send_file, send_from_directory, abort, make_response
import threading
import uuid
import logging
import asyncio
import os
import io
import zipfile
import time
import json
import re
import secrets
import shutil
import csv
import base64
import hashlib
import hmac
from datetime import datetime
from rag_core import get_rag_system, get_user_rag, drop_user_rag, RAGSettings, DEFAULT_BASE_PROMPT, build_greeting, parse_price_list, detect_doc_group, _read_text_preview, QA_CORRECTION_FILE, parse_qa_pairs_file, _iter_csv_rows, IMAGE_EXTS, iter_kb_files
from chat_logger import get_chat_logger
from auth_db import init_db, register_user, register_user_by_email, login_user, init_chat_history, save_message, get_history, add_document, get_prompt_context, get_session_start, start_new_chat_session, get_user_greeting, set_user_greeting, get_notify_email, set_notify_email, scope_has_history, get_all_settings, set_settings, delete_document, get_user_documents, clear_chat_history, delete_message, delete_message_pair, get_user_prompt, set_user_prompt, get_price_files, replace_price_items, delete_price_items_for_file, update_document_group, init_query_analytics, save_query_analytics, get_analytics, delete_user, delete_user_analytics, get_all_users_with_stats, set_document_hash
from auth_db import (init_widgets, create_widget, list_user_widgets, update_widget,
                     get_widget, sync_conversations, list_widget_conversations,
                     list_max_conversations, get_max_dialog,
                     count_unread_conversations, set_widget_dialog_mode,
                     widget_conversation_mode, widget_conversation_state,
                     add_widget_dialog_message, add_dialog_message,
                     scope_conversation_mode, scope_dialog_mode_set,
                     get_widget_dialog,
                     delete_widget, widget_consume, get_widget_by_key, get_widget_history,
                     clear_widget_history)
from auth_db import (init_conversations, backfill_conversations,
                     init_max_channels, get_max_channel, get_max_channel_by_hook,
                     list_active_max_channels, save_max_channel, update_max_channel,
                     delete_max_channel, max_consume)
from auth_db import init_leads, save_lead, set_lead_mail_result, list_leads, count_leads, delete_lead
import docs_renderer
import mailer
import max_bot
import site_crawler
import model_catalog
from landing_pages import LANDING_PAGES, ORDER, SOLUTIONS_INTRO
import articles as blog

# Настройка логирования
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

# Инициализация логгера чата
chat_logger = get_chat_logger()

app = Flask(__name__)


def _load_secret_key():
    """Стабильный секретный ключ для сессий: env → файл → новый с сохранением в файл.

    Без этого ключ генерируется заново при каждом старте, и все пользователи
    разлогиниваются после рестарта сервера (нужно снова вводить пароль).
    """
    env_key = os.environ.get('SECRET_KEY')
    if env_key:
        return env_key
    key_file = os.path.join(os.path.dirname(os.path.abspath(__file__)), '.secret_key')
    try:
        with open(key_file, 'r', encoding='utf-8') as f:
            key = f.read().strip()
            if key:
                return key
    except FileNotFoundError:
        pass
    key = os.urandom(24).hex()
    try:
        with open(key_file, 'w', encoding='utf-8') as f:
            f.write(key)
    except OSError:
        pass
    return key


app.secret_key = _load_secret_key()

# === Базовые меры безопасности: rate-limit и CSRF ===

# Простейший in-memory rate-limit для /ask (дорогие вызовы LLM + эмбеддингов).
# Ключ — user_id, окно 60 с, лимит 30 запросов. Человеку хватает, скриптовый спам отсекается.
_rate_lock = threading.Lock()
_rate_hits = {}  # key -> list[float] (таймстемпы)


def _rate_limited(key, limit=30, window=60):
    now = time.time()
    with _rate_lock:
        hits = [t for t in _rate_hits.get(key, []) if now - t < window]
        if len(hits) >= limit:
            _rate_hits[key] = hits
            return True
        hits.append(now)
        _rate_hits[key] = hits
        return False


def _origin_matches_host():
    """True, если Origin (если он есть) совпадает с Host — защита от CSRF.

    Браузер шлёт Origin на кросс-доменных POST (и на fetch). Если он есть и не
    совпадает с нашим хостом — это CSRF из чужого сайта. Отсутствие Origin
    (curl, сервер-к-серверу) пропускаем: CSRF грозит только браузерам.
    """
    origin = request.headers.get('Origin')
    if not origin:
        return True
    try:
        from urllib.parse import urlparse
        o_host = (urlparse(origin).hostname or '').lower()
    except Exception:
        return False
    host = request.host.split(':')[0].split('@')[-1].lower()
    return o_host == host


@app.before_request
def csrf_protect():
    if request.method in ('POST', 'PUT', 'DELETE', 'PATCH'):
        if not _origin_matches_host():
            logger.warning(f"🚫 CSRF отклонён: Origin={request.headers.get('Origin')} Host={request.host}")
            return jsonify({'error': 'Неверный источник запроса'}), 403


@app.after_request
def static_cache_headers(response):
    """Кэш статики: картинки — неделя, CSS/JS — час.

    Flask по умолчанию отдаёт статику с `Cache-Control: no-cache` — браузер
    перепроверяет каждый файл при каждом заходе. Файлы меняются редко, поэтому
    разрешаем кэш; присваивание в headers заменяет исходное значение, а не
    добавляет второе (иначе `no-cache` в ответе побеждает и кэш не работает).
    """
    if request.path.startswith('/static/'):
        max_age = 604800 if request.path.startswith('/static/img/') else 3600
        response.headers['Cache-Control'] = f'public, max-age={max_age}'
    return response

# RAG-система: модель эмбеддингов прогревается в фоне, а база знаний каждого
# пользователя хранится в ОТДЕЛЬНОМ экземпляре RAGCore (изоляция, без гонок
# данных — см. rag_core.get_user_rag). rag_ready = модель загружена, можно отвечать.
rag_ready = False

# Состояние Telegram-бота (общее с run_gui.py)
telegram_bot = None
telegram_thread = None
telegram_running = False


def initialize_rag_system():
    """Прогрев модели эмбеддингов в отдельном потоке (чтобы первый запрос не блокировался)."""
    global rag_ready
    try:
        logger.info("Запуск инициализации RAG-системы...")
        get_rag_system()  # грузит общий синглтон модели эмбеддингов (+ общую БЗ)
        rag_ready = True
        logger.info("RAG-система успешно инициализирована")
    except Exception as e:
        logger.error(f"Ошибка инициализации RAG-системы: {e}")


# === Фоновая переиндексация БЗ (не блокирует HTTP-ответ) ===

_reindex_lock = threading.Lock()
_reindex_needed = {}    # user_id -> True, если во время индексации появились новые файлы
_reindex_running = set()  # user_id, для которых уже крутится фоновый worker


def _reindex_user_async(user_id):
    """Переиндексировать БЗ пользователя в фоне.

    Загрузка/удаление большого прайса или CSV раньше блокировала HTTP-ответ на 1-2 мин
    (пересборка эмбеддингов + BM25). Теперь ответ уходит сразу, а переиндексация
    выполняется в отдельном потоке. Один worker на пользователя: если во время
    индексации подъехали новые файлы - worker делает ещё один проход.
    """
    with _reindex_lock:
        _reindex_needed[user_id] = True
        if user_id in _reindex_running:
            return  # worker уже работает и подхватит новый файл
        _reindex_running.add(user_id)

    def _worker():
        while True:
            try:
                get_user_rag(user_id).load_for_user(user_id)
            except Exception as e:
                logger.error(f"Ошибка фоновой переиндексации пользователя #{user_id}: {e}")
            with _reindex_lock:
                if _reindex_needed.get(user_id):
                    _reindex_needed[user_id] = False
                    continue  # ещё проход — за время индексации добавились файлы
                _reindex_running.discard(user_id)
                break

    threading.Thread(target=_worker, daemon=True).start()
    logger.info(f"🔄 Фоновая переиндексация БЗ пользователя #{user_id} запущена")


_group_backfill_lock = threading.Lock()
_group_backfill_running = set()


def _backfill_doc_groups_async(user_id, pending_docs):
    """Доопределяет doc_group старых документов в фоне (не блокирует /api/documents).

    Раньше это делалось синхронно прямо в ответе: для каждого файла без doc_group
    читалось превью (PDF/Excel) и определялась группа — при большом числе старых
    файлов панель открывалась с задержкой. Теперь ответ уходит сразу (фронт временно
    группирует по имени), а группы по содержимому дописываются в БД к следующему запросу.
    """
    if not pending_docs:
        return
    with _group_backfill_lock:
        if user_id in _group_backfill_running:
            return
        _group_backfill_running.add(user_id)

    def _worker():
        try:
            for d in pending_docs:
                file_path = os.path.join('Database', f'user_{user_id}', d['filename'])
                if not os.path.exists(file_path):
                    continue
                try:
                    preview = _read_text_preview(file_path)
                    group = detect_doc_group(d['filename'], preview, bool(d.get('is_price_list')))
                    update_document_group(d['id'], user_id, group)
                    logger.info(f"🗂️ Группа для {d['filename']}: {group}")
                except Exception as e:
                    logger.error(f"❌ Ошибка бэкфилла группы {d['filename']}: {e}")
        finally:
            with _group_backfill_lock:
                _group_backfill_running.discard(user_id)

    threading.Thread(target=_worker, daemon=True).start()


def init_auth():
    """Инициализация БД аутентификации и истории чата"""
    try:
        init_db()
        init_chat_history()
        init_query_analytics()
        init_widgets()
        init_max_channels()
        init_conversations()
        backfill_conversations()
        logger.info("База данных аутентификации инициализирована")
    except Exception as e:
        logger.error(f"Ошибка инициализации БД аутентификации: {e}")


def _device_id():
    """Идентификатор устройства (браузера) из cookie device_id.

    Каждое устройство получает свой UUID при первом заходе — у каждого
    устройства свой чат, а аналитика остаётся общей на логин.
    """
    did = request.cookies.get('device_id')
    if not did or len(did) > 64:
        did = uuid.uuid4().hex
    return did


def _with_ts(messages):
    """Добавляет сообщениям epoch-метку 'ts' (клиенту нужен разделитель «новый диалог»).

    Дата берётся в серверном времени — так же, как chat_sessions.started_at, поэтому
    сравнение на клиенте не зависит от таймзоны браузера.
    """
    out = []
    for m in messages or []:
        m = dict(m)
        created = m.get('created_at')
        m['ts'] = created.timestamp() if hasattr(created, 'timestamp') else 0
        out.append(m)
    return out


def _chat_context(user_id, device_id, external=False):
    """История диалога для модели (память диалога, вариант B).

    Пусто, если память выключена настройками. external=True — виджет на сайте и MAX:
    там своя область device_id (без наследственной истории владельца 'web') и отдельный
    выключатель: у внешних собеседников — чужие люди, а не владелец базы.
    """
    key = "chat_memory_external" if external else "chat_memory_enabled"
    try:
        st = get_all_settings() or {}
    except Exception as e:
        logger.error(f"Не удалось прочитать настройки памяти диалога: {e}")
        return []
    if not st.get(key, True):
        return []
    try:
        return get_prompt_context(
            user_id, device_id,
            limit=int(st.get("chat_memory_max_messages", 20) or 20),
            max_chars=int(st.get("chat_memory_max_chars", 4000) or 4000),
            ttl_minutes=int(st.get("chat_memory_ttl_minutes", 120) or 0),
        )
    except (TypeError, ValueError) as e:
        logger.error(f"Некорректные настройки памяти диалога: {e}")
        return get_prompt_context(user_id, device_id)


# === Маршруты аутентификации ===

@app.route('/login', methods=['GET', 'POST'])
def login():
    """Страница входа"""
    # Уже вошли в систему — сразу в чат, без повторного ввода пароля
    if request.method == 'GET' and 'user_id' in session:
        return redirect(url_for('chat'))
    if request.method == 'GET':
        return render_template('login.html')

    # Вход по e-mail или по старому логину: форма шлёт одно поле username, адрес почты тоже принимается
    username = (request.form.get('username') or request.form.get('email') or '').strip()
    password = request.form.get('password', '')

    success, result = login_user(username, password)
    if success:
        session['user_id'] = result['id']
        session['username'] = result['username']
        logger.info(f"Пользователь {username} вошёл в систему")
        # Заранее создаём/загружаем базу знаний пользователя (модель уже прогрета)
        if rag_ready:
            get_user_rag(session['user_id'])
        return redirect(url_for('chat'))
    else:
        flash(result, 'error')
        return render_template('login.html')


@app.route('/register', methods=['GET', 'POST'])
def register():
    """Страница регистрации"""
    if request.method == 'GET':
        return render_template('register.html')

    # Регистрация по e-mail: почта — идентификатор входа, имя пользователя создаётся из неё
    email = (request.form.get('email') or request.form.get('username') or '').strip()
    password = request.form.get('password', '')
    confirm = request.form.get('confirm', '')

    if password != confirm:
        flash('Пароли не совпадают', 'error')
        return render_template('register.html')

    success, message = register_user_by_email(email, password)
    if success:
        flash('Регистрация успешна! Теперь вы можете войти.', 'success')
        # Метка нужна, чтобы посчитать цель в Метрике; страница входа её из адреса убирает.
        return redirect(url_for('login', registered=1))
    else:
        flash(message, 'error')
        return render_template('register.html')


@app.route('/logout')
def logout():
    """Выход из системы"""
    username = session.get('username', 'Пользователь')
    session.clear()
    logger.info(f"Пользователь {username} вышел из системы")
    return redirect(url_for('login'))


# === Иконка сайта (favicon) ===
ICON_DIR = os.path.join(app.static_folder, 'img')


@app.route('/favicon.ico')
def favicon():
    """Классический favicon: браузеры и краулеры запрашивают /favicon.ico даже при наличии <link rel="icon">."""
    return send_from_directory(ICON_DIR, 'favicon.ico', mimetype='image/vnd.microsoft.icon')


@app.route('/apple-touch-icon.png')
@app.route('/apple-touch-icon-precomposed.png')
def apple_touch_icon():
    """Иконка для «на главный экран» в Safari/iOS."""
    return send_from_directory(ICON_DIR, 'apple-touch-icon.png', mimetype='image/png')


# === Основные маршруты ===

def _cloud_sso_conf():
    """Адрес облака и общий секрет SSO — из db_config.json (вне git)."""
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'db_config.json')
    try:
        with open(path, encoding='utf-8') as f:
            conf = json.load(f)
    except Exception:
        conf = {}
    return ((conf.get('cloud_url') or 'https://cloud.ragstone.ru').rstrip('/'),
            conf.get('cloud_sso_secret') or '')


@app.route('/cloud')
def cloud_files():
    """«Мои файлы»: одноразовый подписанный токен → облако со своей папкой (без второго пароля).

    Формат токена одинаков с облаком (app/ragusers.py): base64url(json{uid,u,exp,n}).hmac.
    """
    if 'user_id' not in session:
        return redirect(url_for('login'))
    base, secret = _cloud_sso_conf()
    if not secret:
        flash('Переход в облако не настроен: в db_config.json нет cloud_sso_secret', 'error')
        return redirect(url_for('chat'))
    payload = {'uid': int(session['user_id']), 'u': session.get('username') or '',
               'exp': int(time.time()) + 120, 'n': secrets.token_urlsafe(12)}
    b64 = base64.urlsafe_b64encode(
        json.dumps(payload, ensure_ascii=False).encode()).decode().rstrip('=')
    mac = hmac.new(secret.encode(), b64.encode(), hashlib.sha256).hexdigest()
    return redirect(f"{base}/sso?t={b64}.{mac}")


@app.route('/')
def index():
    """Главная страница — презентация продукта (публичная)"""
    return render_template('about.html', logged_in='user_id' in session, username=session.get('username', ''))


@app.route('/chat')
def chat():
    """Страница чата (требуется авторизация)"""
    if 'user_id' not in session:
        return redirect(url_for('login'))
    # Создаём/подгружаем базу знаний текущего пользователя (отдельный изолированный RAGCore).
    # Модель эмбеддингов уже прогрета в фоне; первая загрузка строит эмбеддинги/BM25.
    if rag_ready:
        get_user_rag(session['user_id'])
    # Приветствие: свой текст из настроек виджета/бота, иначе — из персонального
    # промта (бот представляется своей ролью). В кабинете показываем то же, что
    # увидит собеседник: так приветствие удобно проверить до публикации.
    greeting = _preview_greeting(session['user_id'], session.get('username', 'Пользователь'))
    did = _device_id()
    resp = make_response(render_template('index.html', greeting=greeting,
                                         inbox_unread=count_unread_conversations(session['user_id'])))
    resp.set_cookie('device_id', did, max_age=365 * 24 * 3600, samesite='Lax')
    return resp


@app.route('/about')
def about():
    """Старый адрес страницы о системе — постоянный редирект на главную.

    Лендинг и эта страница — один и тот же шаблон, поэтому в индексе должна
    остаться одна страница: /about отдаёт 301 (для поисковиков и старых ссылок
    это сигнал «адрес переехал»), а не вторую копию. Имя функции сохранено,
    чтобы url_for('about') нигде не падал.
    """
    return redirect('/', code=301)


@app.route('/prices')
@app.route('/tariffs')
def prices():
    """Публичная страница с тарифами (для клиентов)"""
    return render_template('prices.html', logged_in='user_id' in session, username=session.get('username', ''))


# === Страницы-решения под поисковые запросы (см. landing_pages.py) ===
@app.route('/resheniya')
def solutions():
    """Индекс решений: один раздел на четыре лендинга, даёт хлебные крошки в JSON-LD."""
    return render_template('solutions.html',
                           solutions=[(slug, LANDING_PAGES[slug]) for slug in ORDER],
                           intro=SOLUTIONS_INTRO,
                           site_base=SITE_BASE_URL,
                           logged_in='user_id' in session,
                           username=session.get('username', ''))


def _landing_view(slug):
    """Фабрика обработчика: замыкание на slug.

    Без фабрики цикл ниже привязал бы все маршруты к последней странице —
    классическая ошибка замыкания в цикле.
    """
    page = LANDING_PAGES[slug]

    def view():
        return render_template('landing_page.html',
                               page=dict(page, slug=slug),
                               solutions=[(s, LANDING_PAGES[s]) for s in ORDER],
                               site_base=SITE_BASE_URL,
                               logged_in='user_id' in session,
                               username=session.get('username', ''))
    view.__name__ = 'landing_' + slug.replace('-', '_')
    return view


for _slug in ORDER:
    app.add_url_rule('/' + _slug, endpoint='landing_' + _slug.replace('-', '_'),
                     view_func=_landing_view(_slug))


# === Блог: статьи под информационные запросы (см. articles.py) ===
_MONTHS_RU = ('января', 'февраля', 'марта', 'апреля', 'мая', 'июня',
              'июля', 'августа', 'сентября', 'октября', 'ноября', 'декабря')


def _ru_date(iso):
    """2026-11-03 → «3 ноября 2026» (для карточек и подзаголовка статьи)."""
    try:
        y, m, d = (int(x) for x in iso.split('-'))
        return f'{d} {_MONTHS_RU[m - 1]} {y}'
    except (ValueError, IndexError):
        return iso


def _related_title(url):
    """Человеческое название для ссылки «что ещё почитать»."""
    static_titles = {'/prices': 'Тарифы', '/docs': 'Документация', '/resheniya': 'Все решения',
                     '/blog': 'Блог'}
    if url in static_titles:
        return static_titles[url]
    if url.startswith('/blog/'):
        blog.refresh()
        slug = url[len('/blog/'):]
        return blog.ARTICLES.get(slug, {}).get('h1', slug)
    slug = url.lstrip('/')
    if slug in LANDING_PAGES:
        return LANDING_PAGES[slug]['h1']
    return url


@app.route('/blog')
def blog_index():
    """Список статей: единственный вход в блог, чтобы не плодить дубли в индексе."""
    blog.refresh()
    items = []
    for slug in blog.ORDER:
        a = dict(blog.ARTICLES[slug])
        a['slug'] = slug
        a['date_ru'] = _ru_date(a['date'])
        items.append(a)
    schema = {
        '@context': 'https://schema.org',
        '@type': 'Blog',
        'name': 'Блог RAGSTONE',
        'url': SITE_BASE_URL + '/blog',
        'inLanguage': 'ru-RU',
        'description': 'Практика внедрения ИИ в работу с документами компании.',
        'blogPost': [{'@type': 'BlogPosting', 'headline': a['h1'],
                      'url': f'{SITE_BASE_URL}/blog/{a["slug"]}',
                      'datePublished': a['date']} for a in items],
    }
    return render_template('blog.html',
                           articles=items,
                           intro=blog.BLOG_INTRO,
                           page_title='Блог RAGSTONE: практика внедрения ИИ в документах',
                           page_description=('Статьи о том, как внедрять ИИ-ассистента по документам: '
                                             'выбор базы знаний, первый сценарий, план пилота на две недели.'),
                           canonical=SITE_BASE_URL + '/blog',
                           site_base=SITE_BASE_URL,
                           schema_json=json.dumps(schema, ensure_ascii=False),
                           logged_in='user_id' in session,
                           username=session.get('username', ''))


@app.route('/blog/<slug>')
def blog_article(slug):
    """Статья из articles/<slug>.md; markdown рендерит docs_renderer (тот же, что в /docs).

    Статьи, которые пишет scripts/daily_article.py, лежат в articles/auto/<slug>.md.
    """
    blog.refresh()
    if slug not in blog.ARTICLES:
        abort(404)
    meta = dict(blog.ARTICLES[slug])
    meta['slug'] = slug
    meta['date_ru'] = _ru_date(meta['date'])
    md_text = None
    for _sub in ('articles', os.path.join('articles', 'auto')):
        try:
            with open(os.path.join(_BASE_DIR, _sub, f'{slug}.md'), 'r', encoding='utf-8') as f:
                md_text = f.read()
            break
        except OSError:
            continue
    if md_text is None:
        abort(404)
    # В markdown первая строка — заголовок статьи; на странице H1 уже есть из шаблона,
    # поэтому снимаем его, чтобы не получать два H1 (поисковики считают это ошибкой).
    md_text = re.sub(r'\A\s*#\s+[^\n]*\n', '', md_text, count=1)
    content_html = docs_renderer.render(md_text)
    related_items = [(u, _related_title(u)) for u in meta.get('related', [])]
    schema = {
        '@context': 'https://schema.org',
        '@graph': [
            {'@type': 'Organization', 'name': 'RAGSTONE', 'url': SITE_BASE_URL},
            {'@type': 'BlogPosting', 'headline': meta['h1'], 'description': meta['description'],
             'url': f'{SITE_BASE_URL}/blog/{slug}', 'inLanguage': 'ru-RU',
             'datePublished': meta['date'], 'dateModified': meta['updated'],
             'author': {'@type': 'Organization', 'name': 'RAGSTONE'},
             'publisher': {'@type': 'Organization', 'name': 'RAGSTONE'},
             'mainEntityOfPage': f'{SITE_BASE_URL}/blog/{slug}'},
            {'@type': 'BreadcrumbList', 'itemListElement': [
                {'@type': 'ListItem', 'position': 1, 'name': 'Главная', 'item': SITE_BASE_URL},
                {'@type': 'ListItem', 'position': 2, 'name': 'Блог', 'item': SITE_BASE_URL + '/blog'},
                {'@type': 'ListItem', 'position': 3, 'name': meta['h1'],
                 'item': f'{SITE_BASE_URL}/blog/{slug}'}]},
        ],
    }
    return render_template('article.html',
                           page=meta,
                           content_html=content_html,
                           related_items=related_items,
                           page_title=meta['title'],
                           page_description=meta['description'],
                           canonical=f'{SITE_BASE_URL}/blog/{slug}',
                           site_base=SITE_BASE_URL,
                           schema_json=json.dumps(schema, ensure_ascii=False),
                           logged_in='user_id' in session,
                           username=session.get('username', ''))


# === Заявки с сайта (форма обратной связи вместо mailto на /prices и лендинге) ===
_LEAD_THANKS = "Заявка отправлена. Спасибо! Ответим в рабочее время."
_LEAD_NAME_MAX = 120
_LEAD_MESSAGE_MAX = 4000
# Два независимых лимита на IP: (сколько, окно в секундах).
# «Попытки» стоят выше «заявок» специально: опечатка в поле или проверка формы не должна
# съедать квоту заявителя и запирать его на час (реальный случай: 5 отказов валидации
# забирали весь часовой лимит, и человек видел «Слишком много заявок»).
_LEAD_SAVED_LIMIT = (10, 3600)
_LEAD_ATTEMPT_LIMIT = (40, 600)
_LEAD_LIMIT_TEXT = ("Слишком много заявок с этого адреса. Подождите немного или напишите "
                    "нам письмом: mail@ragstone.ru")
_LEAD_EMAIL_RE = re.compile(r'^[^@\s]+@[^@\s]+\.[A-Za-z]{2,}$')


def _client_ip():
    """IP посетителя для лимита заявок: сначала X-Forwarded-For (наш Caddy), затем прямое соединение."""
    forwarded = request.headers.get('X-Forwarded-For', '')
    if forwarded:
        return forwarded.split(',')[0].strip()[:64]
    return (request.remote_addr or '')[:64]


def _lead_validate(data):
    """Проверка полей заявки → (поля, ошибки).

    Обязательны: имя, сообщение и ЛЮБОЙ ОДИН контакт (телефон / e-mail / мессенджер).
    Остальные поля проверяются по формату, если заполнены — чтобы письмо не уходило мусором.
    """
    fields, errors = {}, []
    name = str(data.get('name', '') or '').strip()[:200]
    message = str(data.get('message', '') or '').strip()[:6000]
    phone = str(data.get('phone', '') or '').strip()[:80]
    email = str(data.get('email', '') or '').strip()[:200]
    messenger = str(data.get('messenger', '') or '').strip()[:200]

    if len(name) < 2:
        errors.append("Укажите имя")
    elif len(name) > _LEAD_NAME_MAX:
        errors.append(f"Имя: не длиннее {_LEAD_NAME_MAX} символов")
    else:
        fields['name'] = name

    if len(message) < 5:
        errors.append("Напишите сообщение — хотя бы несколько слов")
    elif len(message) > _LEAD_MESSAGE_MAX:
        errors.append(f"Сообщение: не длиннее {_LEAD_MESSAGE_MAX} символов")
    else:
        fields['message'] = message

    if not (phone or email or messenger):
        errors.append("Оставьте хотя бы один контакт: телефон, e-mail или мессенджер")
    if phone:
        if len(phone) > 40 or sum(c.isdigit() for c in phone) < 5:
            errors.append("Телефон: похоже на опечатку — нужно не меньше 5 цифр")
        else:
            fields['phone'] = phone
    if email:
        if not _LEAD_EMAIL_RE.match(email) or len(email) > _LEAD_NAME_MAX:
            errors.append("E-mail: проверьте адрес")
        else:
            fields['email'] = email
    if messenger:
        fields['messenger'] = messenger
    return fields, errors


@app.route('/api/lead', methods=['POST'])
def lead_submit():
    """Заявка с публичной формы: сохраняем в БД, затем отправляем письмо.

    Порядок именно такой: письмо может не уйти (нет SMTP, лимит хоста), но заявка
    клиента уже не потеряна — её видно в /admin → «Заявки».
    """
    data = request.get_json(silent=True) or {}
    # Honeypot: скрытое поле заполняют только боты — отвечаем «успех», ничего не сохраняем
    if str(data.get('company', '') or '').strip():
        logger.warning("🍯 Заявка отклонена: заполнено honeypot-поле")
        return jsonify({'success': True, 'message': _LEAD_THANKS, 'spam': True})

    ip = _client_ip() or 'x'
    if _rate_limited('lead_attempt:%s' % ip, limit=_LEAD_ATTEMPT_LIMIT[0],
                     window=_LEAD_ATTEMPT_LIMIT[1]):
        logger.warning(f"🚧 Заявки: IP {ip} превысил лимит попыток "
                       f"({_LEAD_ATTEMPT_LIMIT[0]} за {_LEAD_ATTEMPT_LIMIT[1]} с)")
        return jsonify({'error': _LEAD_LIMIT_TEXT}), 429

    fields, errors = _lead_validate(data)
    if errors:
        # Отказ валидации квоту заявок НЕ расходует — только лимит попыток
        return jsonify({'error': '; '.join(errors)}), 400

    if _rate_limited('lead_saved:%s' % ip, limit=_LEAD_SAVED_LIMIT[0],
                     window=_LEAD_SAVED_LIMIT[1]):
        logger.warning(f"🚧 Заявки: IP {ip} превысил лимит заявок "
                       f"({_LEAD_SAVED_LIMIT[0]} за {_LEAD_SAVED_LIMIT[1]} с)")
        return jsonify({'error': _LEAD_LIMIT_TEXT}), 429

    source = str(data.get('source', '') or '').strip()[:120]
    page = str(data.get('page', '') or '').strip()[:200]
    ua = (request.headers.get('User-Agent') or '')[:300]
    ok, lead_id = save_lead(fields['name'], fields['message'],
                            phone=fields.get('phone', ''), email=fields.get('email', ''),
                            messenger=fields.get('messenger', ''), source=source, page=page,
                            ip=_client_ip(), user_agent=ua)
    if not ok:
        return jsonify({'error': 'Не удалось сохранить заявку. Попробуйте ещё раз или напишите '
                                 'на mail@ragstone.ru'}), 500

    lead = dict(fields)
    lead.update({'id': lead_id, 'source': source, 'page': page,
                 'created_at': datetime.now().strftime('%d.%m.%Y %H:%M')})
    sent, mail_error = mailer.send_lead_mail(lead)
    set_lead_mail_result(lead_id, sent, mail_error)
    if not sent:
        # Клиенту про письмо не сообщаем: заявка принята и видна админу
        logger.warning(f"📨 Заявка #{lead_id} сохранена, письмо не ушло: {mail_error}")
    return jsonify({'success': True, 'message': _LEAD_THANKS, 'lead_id': lead_id, 'mail_sent': bool(sent)})


# === Пользовательская документация (/docs) ===
# Порядок страниц = порядок в боковом меню раздела. Файлы лежат в docs/*.md.
DOCS_PAGES = [
    ('index', 'Обзор системы'),
    ('quickstart', 'Быстрый старт'),
    ('chat', 'Чат с ассистентом'),
    ('documents', 'Документы и база знаний'),
    ('cloud', 'Облако для файлов'),
    ('site', 'База знаний по ссылке на сайт'),
    ('prices', 'Загрузка прайс-листа'),
    ('prompt', 'Персональный промт'),
    ('analytics', 'Аналитика запросов'),
    ('widget', 'Виджет на сайт'),
    ('max', 'Бот в мессенджере MAX'),
    ('dialogs', 'Диалоги и ответы вручную'),
    ('faq', 'Частые вопросы'),
]
_BASE_DIR = os.path.dirname(os.path.abspath(__file__))
_DOCS_DIR = os.path.join(_BASE_DIR, 'docs')

# Публичный адрес сайта — для canonical, sitemap и robots (лендинг живёт на одном домене).
SITE_BASE_URL = 'https://ragstone.ru'

# Приватные и служебные разделы: индексировать в них нечего, а обход по ним только тратит краулинг.
ROBOTS_DISALLOW = ['/login', '/register', '/logout', '/chat', '/history', '/analytics',
                   '/inbox', '/widgets', '/admin', '/widget/', '/api/', '/ask', '/status']
# Публичные адреса, попадающие под приватный префикс (/chat закрывал бы /chat-bot-po-praysu):
# явный Allow перекрывает Disallow по правилу самого длинного совпадения.
ROBOTS_ALLOW = ['/chat-bot-po-praysu']


def _plain_response(body, content_type='text/plain; charset=utf-8'):
    """Текстовый ответ (robots.txt, sitemap.xml) с явным типом и кэшем на час."""
    resp = make_response(body)
    resp.headers['Content-Type'] = content_type
    resp.headers['Cache-Control'] = 'public, max-age=3600'
    return resp


def _file_lastmod(*parts):
    """Дата изменения файла для sitemap lastmod (сегодняшняя, если файл не найден)."""
    try:
        return datetime.fromtimestamp(os.path.getmtime(os.path.join(_BASE_DIR, *parts))).strftime('%Y-%m-%d')
    except OSError:
        return datetime.now().strftime('%Y-%m-%d')


@app.route('/robots.txt')
def robots_txt():
    """robots.txt: публичные страницы открыты, приватные закрыты, sitemap указан."""
    lines = ['User-agent: *', 'Allow: /']
    lines += [f'Allow: {p}' for p in ROBOTS_ALLOW]
    lines += [f'Disallow: {p}' for p in ROBOTS_DISALLOW]
    lines += ['', f'Sitemap: {SITE_BASE_URL}/sitemap.xml', '']
    return _plain_response('\n'.join(lines))


@app.route('/sitemap.xml')
def sitemap_xml():
    """sitemap.xml: лендинг, тарифы и все разделы публичной документации."""
    blog.refresh()
    entries = [('/', _file_lastmod('templates', 'about.html')),
               ('/prices', _file_lastmod('templates', 'prices.html')),
               ('/resheniya', _file_lastmod('templates', 'solutions.html'))]
    # Лендинги решений: lastmod — дата правки текста (landing_pages.py), а не mtime шаблона.
    for _slug in ORDER:
        entries.append(('/' + _slug, LANDING_PAGES[_slug]['updated']))
    # Блог: статьи обновляются независимо от шаблонов — дата из articles.py.
    entries.append(('/blog', max(blog.ARTICLES[s]['updated'] for s in blog.ORDER)))
    for _slug in blog.ORDER:
        entries.append(('/blog/' + _slug, blog.ARTICLES[_slug]['updated']))
    for slug, _title in DOCS_PAGES:
        url = '/docs' if slug == 'index' else f'/docs/{slug}'
        entries.append((url, _file_lastmod('docs', f'{slug}.md')))
    parts = []
    for url, lastmod in entries:
        parts.append('  <url>\n'
                     f'    <loc>{SITE_BASE_URL}{url}</loc>\n'
                     f'    <lastmod>{lastmod}</lastmod>\n'
                     '    <changefreq>monthly</changefreq>\n'
                     f'    <priority>{"1.0" if url == "/" else "0.7"}</priority>\n'
                     '  </url>')
    xml = ('<?xml version="1.0" encoding="UTF-8"?>\n'
           '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
           + '\n'.join(parts) + '\n</urlset>\n')
    return _plain_response(xml, content_type='application/xml; charset=utf-8')


@app.route('/docs')
@app.route('/docs/<page>')
def docs(page='index'):
    """Пользовательская документация (публичный раздел, без авторизации).

    Контент — markdown-файлы в docs/, рендерятся собственным мини-рендерером
    docs_renderer.py (без внешних зависимостей, одинаково на всех платформах).
    """
    if page not in dict(DOCS_PAGES):
        abort(404)
    doc_path = os.path.join(_DOCS_DIR, f'{page}.md')
    try:
        with open(doc_path, 'r', encoding='utf-8') as f:
            md_text = f.read()
    except OSError:
        abort(404)
    return render_template('docs.html',
                           pages=DOCS_PAGES,
                           current_page=page,
                           page_title=dict(DOCS_PAGES)[page],
                           content_html=docs_renderer.render(md_text),
                           logged_in='user_id' in session,
                           username=session.get('username', ''))


def _rag_provider_model(user_rag):
    """Метка [провайдер | модель] для чат-лога и истории — из СВЕЖИХ настроек.

    ask_model() перечитывает настройки из БД только внутри себя, поэтому чтение
    значений до него давало метку, отставшую на одну смену: админ менял модель и
    провайдера, а в чат-логе и истории реплика помечалась прежней моделью (при этом
    отвечала уже новая). Перечитываем здесь — ask_model() сделает это ещё раз, это
    обычный SELECT из app_settings.
    """
    try:
        user_rag.settings.reload()
    except Exception as e:
        logger.warning(f"Настройки для метки чата не перечитаны: {e}")
    return (user_rag.settings.get("llm_provider", ""),
            user_rag.settings.get("llm_model", ""))


@app.route('/ask', methods=['POST'])
def ask_question():
    """Обработка вопроса от пользователя (требуется авторизация)"""
    if 'user_id' not in session:
        return jsonify({'error': 'Необходима авторизация'}), 401

    # Rate-limit: защита от спама дорогими LLM/эмбеддинг-вызовами (30 запросов/мин на пользователя)
    if _rate_limited(f"ask:{session['user_id']}"):
        return jsonify({'error': 'Слишком много запросов. Подождите немного.'}), 429

    try:
        data = request.get_json()
        question = data.get('question', '').strip()
        user_id = session['user_id']
        user_name = session.get('username', 'Пользователь')

        if not question:
            return jsonify({'error': 'Пустой вопрос'}), 400

        if not rag_ready:
            return jsonify({'answer': 'Система еще инициализируется. Пожалуйста, подождите...'}), 200

        # База знаний конкретного пользователя — отдельный изолированный экземпляр RAGCore
        user_rag = get_user_rag(user_id)

        logger.info(f"Вопрос от {user_name}: {question}")

        # Сохраняем вопрос в историю (свой чат на каждом устройстве)
        device_id = _device_id()
        user_msg_id = save_message(user_id, 'user', question, device_id=device_id)

        # Логирование вопроса в файл чата (с провайдером и моделью)
        provider, model = _rag_provider_model(user_rag)
        chat_logger.log_message(user_name, user_id, question, is_bot=False, provider=provider, model=model)

        # Персональный промт пользователя (если задан — заменит системный промт по умолчанию)
        user_prompt = get_user_prompt(user_id)

        # Память диалога: последние сообщения ЭТОГО устройства (см. chat_memory_* в настройках)
        history = _chat_context(user_id, device_id)

        answer = user_rag.ask_model(question, user_prompt=user_prompt, history=history)
        logger.info("Ответ сгенерирован успешно")

        # Сохраняем ответ в историю
        assistant_msg_id = save_message(user_id, 'assistant', answer, device_id=device_id)

        # Логирование ответа
        chat_logger.log_message("Бот", user_id, answer, is_bot=True, provider=provider, model=model)

        # Сохраняем пару вопрос-ответ в аналитику (переживает очистку чата)
        save_query_analytics(user_id, question, answer)

        resp = jsonify({'answer': answer, 'user_msg_id': user_msg_id, 'assistant_msg_id': assistant_msg_id})
        resp.set_cookie('device_id', device_id, max_age=365 * 24 * 3600, samesite='Lax')
        return resp

    except Exception as e:
        logger.exception(f"Ошибка обработки вопроса: {e}")  # полный traceback в лог
        # Вопрос сохраняется в аналитику даже при ошибке (пустой ответ = кандидат в пробелы базы)
        try:
            if 'user_id' in locals() and 'question' in locals() and question:
                save_query_analytics(user_id, question, None)
        except Exception:
            pass
        return jsonify({'error': 'Внутренняя ошибка при обработке вопроса. Попробуйте ещё раз.'}), 500


@app.route('/history')
def get_chat_history():
    """Получение истории чата текущего пользователя"""
    if 'user_id' not in session:
        return jsonify({'error': 'Необходима авторизация'}), 401

    did = _device_id()
    messages = get_history(session['user_id'], device_id=did)
    started = get_session_start(session['user_id'], did)
    resp = jsonify({'messages': _with_ts(messages),
                    'session_started_at': started.timestamp() if started else 0})
    resp.set_cookie('device_id', did, max_age=365 * 24 * 3600, samesite='Lax')
    return resp


@app.route('/analytics')
def analytics():
    """Страница аналитики запросов — только данные текущего пользователя"""
    if 'user_id' not in session:
        return redirect(url_for('login'))
    stats = get_analytics(session['user_id'])
    return render_template('analytics.html', stats=stats)


@app.route('/api/chat/clear', methods=['POST'])
def clear_chat():
    """Очистка истории чата текущего пользователя"""
    if 'user_id' not in session:
        return jsonify({'error': 'Необходима авторизация'}), 401

    did = _device_id()
    success = clear_chat_history(session['user_id'], device_id=did)
    if success:
        logger.info(f"🗑️ Пользователь {session.get('username')} очистил историю чата (устройство {did[:8]}…)")
        resp = jsonify({'success': True, 'message': 'История чата очищена'})
        resp.set_cookie('device_id', did, max_age=365 * 24 * 3600, samesite='Lax')
        return resp
    else:
        return jsonify({'error': 'Ошибка при очистке истории'}), 500


@app.route('/api/chat/new', methods=['POST'])
def new_chat_dialogue():
    """«Новый диалог»: модель перестаёт видеть прошлые сообщения (они остаются в истории).

    Ничего не удаляется — сдвигается граница, от которой читается контекст диалога.
    """
    if 'user_id' not in session:
        return jsonify({'error': 'Необходима авторизация'}), 401

    did = _device_id()
    if not start_new_chat_session(session['user_id'], did):
        return jsonify({'error': 'Не удалось начать новый диалог'}), 500
    logger.info(f"🆕 Пользователь {session.get('username')} начал новый диалог (устройство {did[:8]}…)")
    resp = jsonify({'success': True})
    resp.set_cookie('device_id', did, max_age=365 * 24 * 3600, samesite='Lax')
    return resp


@app.route('/api/chat/delete/<int:message_id>', methods=['POST'])
def delete_chat_message(message_id):
    """Удаление одного сообщения из истории чата"""
    if 'user_id' not in session:
        return jsonify({'error': 'Необходима авторизация'}), 401

    success = delete_message(message_id, session['user_id'])
    if success:
        logger.info(f"🗑️ Пользователь {session.get('username')} удалил сообщение #{message_id}")
        return jsonify({'success': True, 'message': 'Сообщение удалено'})
    else:
        return jsonify({'error': 'Сообщение не найдено'}), 404


@app.route('/api/chat/delete-pair/<int:message_id>', methods=['POST'])
def delete_chat_message_pair(message_id):
    """Удаление пары: ответ бота + предыдущий вопрос пользователя"""
    if 'user_id' not in session:
        return jsonify({'error': 'Необходима авторизация'}), 401

    success, deleted_ids = delete_message_pair(message_id, session['user_id'])
    if success:
        logger.info(f"🗑️ Пользователь {session.get('username')} удалил пару #{deleted_ids}")
        return jsonify({'success': True, 'deleted_ids': deleted_ids})
    else:
        return jsonify({'error': 'Сообщение не найдено'}), 404


# === Персональный промт пользователя ===

@app.route('/api/prompt', methods=['GET'])
def get_prompt():
    """Получение персонального промта текущего пользователя"""
    if 'user_id' not in session:
        return jsonify({'error': 'Необходима авторизация'}), 401
    prompt = get_user_prompt(session['user_id'])
    return jsonify({
        'prompt': prompt or '',
        'has_custom': bool(prompt),
        'default_prompt': DEFAULT_BASE_PROMPT,
        # Общее приветствие — одно на все виджеты и ботов владельца
        'greeting': get_user_greeting(session['user_id']) or '',
    })


@app.route('/api/prompt', methods=['POST'])
def save_prompt():
    """Сохранение персонального промта текущего пользователя"""
    if 'user_id' not in session:
        return jsonify({'error': 'Необходима авторизация'}), 401

    data = request.get_json(silent=True) or {}
    prompt = (data.get('prompt') or '').strip()

    # Приветствие сохраняем, только если его прислали: сброс промта не трогает текст
    if 'greeting' in data:
        greeting = str(data.get('greeting') or '').strip()
        if len(greeting) > 1000:
            return jsonify({'error': 'Приветствие — не длиннее 1000 символов'}), 400
        set_user_greeting(session['user_id'], greeting)

    if set_user_prompt(session['user_id'], prompt):
        logger.info(f"📝 Пользователь {session.get('username')} сохранил персональный промт ({len(prompt)} симв.)")
        return jsonify({'success': True, 'has_custom': bool(prompt)})
    return jsonify({'error': 'Не удалось сохранить промт'}), 500


@app.route('/status')
def status():
    """Проверка статуса системы"""
    if 'user_id' not in session:
        return jsonify({'initialized': False}), 401
    return jsonify({'initialized': rag_ready})


# === Управление документами пользователя ===

def _file_signature(path):
    """Отпечаток содержимого файла без чтения: «размер:mtime». Меняется при любой правке."""
    try:
        st = os.stat(path)
        return f"{st.st_size}:{int(st.st_mtime)}"
    except OSError:
        return ''


def _sync_user_documents(user_id):
    """Сверка папки БЗ (Database/user_<id>) с таблицей user_documents.

    Папка обходится рекурсивно (iter_kb_files): файл в подпапке регистрируется
    под относительным путём («Каталоги/фильтры.pdf»). Новые файлы добавляются,
    записи без файла удаляются, а изменённое содержимое (размер:mtime не совпал
    с сохранённым отпечатком) помечается как changed — правка файла в облаке,
    на диске Z: или через scp тоже требует переиндексации, хотя имя не менялось.

    Возвращает (added, removed, changed) — списки имён файлов.
    """
    added, removed, changed = [], [], []
    user_db_folder = os.path.join('Database', f'user_{user_id}')
    if not os.path.exists(user_db_folder):
        return added, removed, changed
    files_on_disk = {}
    for p in iter_kb_files(user_db_folder):
        files_on_disk[os.path.relpath(p, user_db_folder).replace(os.sep, '/')] = p
    db_docs = get_user_documents(user_id)
    db_filenames = {d['filename'] for d in db_docs}
    for fname, path in files_on_disk.items():
        if fname not in db_filenames:
            sig = _file_signature(path)
            add_document(user_id, fname, fname, file_hash=sig)
            added.append(fname)
    for doc in db_docs:
        fname = doc['filename']
        if fname not in files_on_disk:
            delete_document(doc['id'], user_id)
            removed.append(fname)
            continue
        sig = _file_signature(files_on_disk[fname])
        if not sig:
            continue
        stored = doc.get('file_hash') or ''
        if not stored:
            # первый проход по старым документам: принимаем текущее состояние за исходное,
            # чтобы не запускать полную переиндексацию всей базы на пустом месте
            set_document_hash(doc['id'], user_id, sig)
        elif sig != stored:
            set_document_hash(doc['id'], user_id, sig)
            changed.append(fname)
    return added, removed, changed


@app.route('/api/internal/kb-sync', methods=['POST'])
def internal_kb_sync():
    """Внутренний вызов из облака (cloud.ragstone.ru): файл в папке БЗ изменился.

    Подпись — HMAC-SHA256 от тела запроса общим секретом (cloud_sso_secret).
    Делает ровно то же, что открытие «Мои документы» в кабинете: сверяет папку
    с таблицей user_documents и запускает фоновую переиндексацию БЗ.
    """
    raw = request.get_data() or b'{}'
    secret = _cloud_sso_conf()[1]
    if not secret:
        return jsonify({'error': 'внутренние вызовы не настроены'}), 403
    expected = hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(request.headers.get('X-Cloud-Signature', ''), expected):
        return jsonify({'error': 'forbidden'}), 403
    try:
        data = json.loads(raw)
        uid = int(data.get('uid') or 0)
    except Exception:
        return jsonify({'error': 'bad request'}), 400
    if uid <= 0:
        return jsonify({'error': 'uid required'}), 400
    added, removed, changed = _sync_user_documents(uid)
    if (added or removed or changed) and rag_ready:
        _reindex_user_async(uid)
    logger.info(f"☁️ облако: БЗ пользователя #{uid} синхронизирована "
                f"(добавлено {len(added)}, удалено {len(removed)}, изменено {len(changed)}; "
                f"причина: {data.get('reason', '—')})")
    return jsonify({'ok': True, 'added': len(added), 'removed': len(removed),
                    'changed': len(changed)})


@app.route('/api/documents')
def get_documents():
    """Список документов текущего пользователя"""
    if 'user_id' not in session:
        return jsonify({'error': 'Необходима авторизация'}), 401

    user_id = session['user_id']

    # Синхронизируем файлы на диске с записями в БД (см. _sync_user_documents)
    added_files, removed_files, changed_files = _sync_user_documents(user_id)
    # Состав базы знаний изменился (файл записал обход сайта, облако или правка на диске) —
    # без переиндексации ассистент не увидит нового содержимого.
    if added_files or removed_files or changed_files:
        logger.info(f"📄 Файлы на диске изменились (добавлено {len(added_files)}, "
                    f"удалено {len(removed_files)}, изменено {len(changed_files)}) — "
                    f"переиндексация БЗ пользователя {user_id}")
        if rag_ready:
            _reindex_user_async(user_id)

    # Возвращаем актуальный список
    docs = get_user_documents(user_id)
    # Пометка прайс-листов: сколько позиций распарсено в price_items для каждого файла
    try:
        price_files = get_price_files(user_id)
        for d in docs:
            d['is_price_list'] = d['filename'] in price_files
            d['price_count'] = price_files.get(d['filename'], 0)
    except Exception as e:
        logger.error(f"Ошибка получения прайсов для списка документов: {e}")
    # Фоновая миграция групп старых документов: doc_group по содержимому дописывается
    # в БД в фоне (не блокирует ответ; фронт временно группирует по имени).
    _backfill_doc_groups_async(user_id, [d for d in docs if not d.get('doc_group')])
    # Пометка: файл можно править текстом прямо из списка (.txt/.csv)
    for d in docs:
        d['can_edit'] = _is_editable(d['filename'])
    # Пометка TXT-файлов, созданных для эмбеддингов (есть одноимённый файл другого формата)
    try:
        stems = {}
        for d in docs:
            stem = os.path.splitext(d['original_name'])[0].lower()
            stems.setdefault(stem, []).append(d)
        for d in docs:
            d['is_rag_helper'] = False
            if d['original_name'].lower().endswith('.txt'):
                stem = os.path.splitext(d['original_name'])[0].lower()
                has_twin = any(x['id'] != d['id'] and not x['original_name'].lower().endswith('.txt')
                               for x in stems.get(stem, []))
                if has_twin:
                    d['is_rag_helper'] = True
                    logger.info(f"🙈 RAG-файл (скрывается по умолчанию): {d['original_name']}")
    except Exception as e:
        logger.error(f"Ошибка пометки RAG-файлов: {e}")
    # TXT-дубликаты наследуют группу основного файла (одноимённый не-txt), чтобы быть в одной группе
    try:
        twin_stems = {}
        for d in docs:
            stem = os.path.splitext(d['original_name'])[0].lower()
            twin_stems.setdefault(stem, []).append(d)
        for d in docs:
            if d.get('is_rag_helper'):
                stem = os.path.splitext(d['original_name'])[0].lower()
                twin = next((x for x in twin_stems.get(stem, [])
                             if x['id'] != d['id'] and not x['original_name'].lower().endswith('.txt')), None)
                if twin and twin.get('doc_group') and d.get('doc_group') != twin['doc_group']:
                    update_document_group(d['id'], user_id, twin['doc_group'])
                    d['doc_group'] = twin['doc_group']
                    logger.info(f"🔗 RAG-файл {d['original_name']} наследует группу основного файла: {twin['doc_group']}")
    except Exception as e:
        logger.error(f"Ошибка наследования группы RAG-файлов: {e}")
    return jsonify({'documents': docs})


@app.route('/api/documents/upload', methods=['POST'])
def upload_document():
    """Загрузка одного или нескольких документов в базу знаний пользователя"""
    if 'user_id' not in session:
        return jsonify({'error': 'Необходима авторизация'}), 401

    # Поддержка нескольких файлов: поле 'files' (список) или одно поле 'file'
    files = request.files.getlist('files')
    if not files and 'file' in request.files:
        files = [request.files['file']]
    files = [f for f in files if f and f.filename]
    if not files:
        return jsonify({'error': 'Файл не выбран'}), 400

    # Проверка расширений. Картинки принимаются как обычные файлы: из них при индексации
    # делается <имя>.txt с распознанным текстом и описанием (rag_core._describe_image).
    allowed_ext = ('.txt', '.pdf', '.docx', '.csv', '.xlsx') + IMAGE_EXTS
    bad_files = [f.filename for f in files if not f.filename.lower().endswith(allowed_ext)]
    if bad_files:
        return jsonify({'error': f'Неподдерживаемый формат: {", ".join(bad_files)}. Разрешены: {", ".join(allowed_ext)}'}), 400

    user_id = session['user_id']
    user_db_folder = os.path.join('Database', f'user_{user_id}')
    os.makedirs(user_db_folder, exist_ok=True)

    # Ручной флажок «Это прайс-лист» (если автодетект не сработал)
    is_price_flag = request.form.get('is_price_list') in ('1', 'true', 'on')

    results = []
    total_price = 0
    any_price = False

    # Существующие документы пользователя — для обновления при повторной загрузке
    existing_docs = get_user_documents(user_id)
    existing_by_name = {d['filename']: d for d in existing_docs}

    for file in files:
        # Защита от path traversal: оставляем только имя файла без пути
        # (os.path.basename отсекает путь на обеих платформах, кириллицу не трогает)
        filename = os.path.basename(file.filename)
        if not filename:
            results.append({'filename': file.filename, 'success': False, 'error': 'Некорректное имя файла'})
            continue
        file_path = os.path.join(user_db_folder, filename)
        file.save(file_path)

        # Повторная загрузка файла с тем же именем = обновление документа, а не дубликат
        old_doc = existing_by_name.get(filename)
        if old_doc is not None:
            delete_document(old_doc['id'], user_id)
            delete_price_items_for_file(user_id, filename)
            existing_by_name.pop(filename, None)
            logger.info(f"♻️ Обновление документа: {filename} (заменяет id {old_doc['id']})")

        # Определяем группу документа (имя файла + превью содержимого)
        preview = _read_text_preview(file_path)
        doc_group = detect_doc_group(filename, preview)
        # Добавляем запись в БД
        success, doc_id = add_document(user_id, filename, filename,
                                       file_hash=_file_signature(file_path), doc_group=doc_group)
        if not success:
            os.remove(file_path)
            results.append({'filename': filename, 'success': False, 'error': 'Ошибка при сохранении в БД'})
            continue

        # Прайс-лист: автоопределение (xlsx/csv) или ручной флажок.
        # Парсер сам решает, похож ли файл на прайс (шапка с ценой+наименованием и есть строки с ценой).
        price_parsed = 0
        is_price_list = False
        if filename.lower().endswith(('.xlsx', '.csv')):
            try:
                price_rows = parse_price_list(file_path)
            except Exception as e:
                logger.error(f"❌ Ошибка разбора прайс-листа {filename}: {e}")
                price_rows = []
            if price_rows:
                is_price_list = True
                price_parsed = len(price_rows)
                replace_price_items(user_id, filename, price_rows)
                logger.info(f"📋 Прайс-лист {filename}: {price_parsed} позиций (user {user_id})")
                update_document_group(doc_id, user_id, '💲 Прайс-листы')
            elif is_price_flag:
                logger.warning(f"⚠️ {filename} помечен как прайс-лист, но парсер не нашёл таблицу с ценой и наименованием")

        total_price += price_parsed
        any_price = any_price or is_price_list
        results.append({'filename': filename, 'success': True, 'is_price_list': is_price_list, 'price_count': price_parsed})
        logger.info(f"📄 Пользователь {session.get('username')} загрузил документ: {filename}")

    # Переиндексация БЗ в фоне — большой прайс/CSV не блокирует HTTP-ответ
    if rag_ready:
        _reindex_user_async(user_id)

    uploaded = sum(1 for r in results if r['success'])
    failed = [r for r in results if not r['success']]
    if uploaded == 0:
        return jsonify({'success': False, 'error': 'Ни один файл не загружен'}), 500

    message = f'Загружено документов: {uploaded}'
    if failed:
        message += f', ошибок: {len(failed)}'
    if any_price:
        message += f'. Прайс-листы: {total_price} позиций'
    return jsonify({'success': True, 'message': message, 'results': results,
                    'is_price_list': any_price, 'price_count': total_price})


# === Импорт сайта в базу знаний (обход по ссылке → TXT + авто-эмбеддинги) ===


def _site_pages_limit():
    """Лимит страниц обхода: app_settings.site_pages_limit, иначе значение по умолчанию.

    Настройка нужна для больших разделов (каталог товаров не влезает в 50 страниц):
    значение берётся из app_settings, но не выше site_crawler.MAX_PAGE_LIMIT.
    """
    value = 0
    try:
        value = int((get_all_settings() or {}).get('site_pages_limit', 0) or 0)
    except Exception as e:
        logger.warning(f"Не удалось прочитать лимит страниц сайта: {e}")
    if value <= 0:
        return site_crawler.DEFAULT_PAGE_LIMIT
    return min(value, site_crawler.MAX_PAGE_LIMIT)


SITE_GROUP_MAX_LEN = 100  # doc_group в user_documents объявлен как VARCHAR(100)


def _site_group_label(domain, section=''):
    """Название группы в «Документах»: домен и раздел, но не длиннее колонки БД.

    У глубоких разделов путь не влезает в VARCHAR(100), и добавление документа
    падало с «value too long for type character varying(100)» — обход завершался,
    не зарегистрировав часть файлов. Хвост пути информативнее начала, поэтому
    обрезаем слева и помечаем многоточием.
    """
    label = f"🌐 {domain}"
    if section:
        label = f"🌐 {domain} · {section}"
    if len(label) <= SITE_GROUP_MAX_LEN:
        return label
    head = f"🌐 {domain} · …"
    keep = SITE_GROUP_MAX_LEN - len(head)
    if keep <= 0:
        return label[:SITE_GROUP_MAX_LEN]
    tail = section[-keep:]
    # Не режем имя раздела посреди слова: если рядом граница пути, берём её.
    if "/" in tail[1:]:
        tail = tail[tail.index("/"):]
    return head + tail


def _site_save_document(user_id, result):
    """Один файл обхода → документ БЗ. Прежний документ с тем же именем заменяется."""
    filename = result['filename']
    os.makedirs(os.path.join('Database', f'user_{user_id}'), exist_ok=True)

    old = next((d for d in get_user_documents(user_id) if d['filename'] == filename), None)
    if old is not None:
        delete_document(old['id'], user_id)
        logger.info(f"♻️ Сайт: документ {filename} обновляется (заменяет id {old['id']})")

    # Группа в «Документах»: у файла сайта — домен, у файла раздела — домен и раздел.
    group = _site_group_label(result['domain'], result.get('section') or '')
    success, doc_id = add_document(user_id, filename, filename,
                                   file_hash=_file_signature(file_path), doc_group=group)
    if not success:
        raise RuntimeError(f'не удалось добавить документ {filename} в базу знаний')

    stats = result.get('stats') or {}
    logger.info(f"🌐 {result['domain']}{result.get('section') or ''}: строк {result['lines']}, "
                f"страниц {stats.get('pages', 0)} "
                f"(новых {stats.get('new', 0)}, изменённых {stats.get('changed', 0)}, "
                f"неизменных {stats.get('unchanged', 0)}, ушло {stats.get('gone', 0)}) "
                f"→ {filename} (doc {doc_id})")
    return doc_id


def _site_crawl_finished(user_id, result):
    """Итог обхода: файл сайта становится документом БЗ + фоновая переиндексация."""
    _site_save_document(user_id, result)
    if rag_ready:
        _reindex_user_async(user_id)


def _site_parts_finished(user_id, results):
    """Итог дробления раздела: каждый подраздел — свой документ, переиндексация одна.

    Перезагрузка базы знаний — это секунды работы, поэтому при десятках файлов её
    делаем один раз в конце, а не после каждого файла.
    """
    for result in results:
        _site_save_document(user_id, result)
    logger.info(f"📄 Файлы сайта: {len(results)}, строк "
                f"{sum(r.get('lines', 0) for r in results)} — переиндексация БЗ "
                f"пользователя {user_id}")
    if rag_ready:
        _reindex_user_async(user_id)


@app.route('/api/site/check', methods=['POST'])
def site_check_changes():
    """Проверка изменений по карте сайта: без обхода страниц, только отчёт.

    Отвечает синхронно: чтение карты — это десяток запросов вместо тысячи страниц,
    поэтому отдельный джоб с прогрессом здесь не нужен.
    """
    if 'user_id' not in session:
        return jsonify({'error': 'Необходима авторизация'}), 401

    data = request.get_json(silent=True) or {}
    url = (data.get('url') or '').strip()
    if not url:
        return jsonify({'error': 'Укажите адрес сайта'}), 400
    if '://' not in url:
        url = 'https://' + url
    respect_robots = bool(data.get('respect_robots', True))

    try:
        report = site_crawler.check_site_changes(session['user_id'], url,
                                                 respect_robots=respect_robots)
    except site_crawler.CrawlError as e:
        return jsonify({'error': str(e)}), 400
    except Exception as e:            # сеть/разбор карты: панель не должна падать
        logger.error(f"🌐 Проверка изменений не удалась для {url}: {e}")
        return jsonify({'error': f'Проверка не удалась: {e}'}), 502

    logger.info(f"🌐 Проверка изменений {report.get('domain')}: адресов в карте "
                f"{report.get('sitemap_urls')}, новых {report.get('new')}, изменённых "
                f"{report.get('changed')}, пропавших {report.get('gone')}, затронуто файлов "
                f"{report.get('files_affected')} из {report.get('files_total')}")
    return jsonify(report)


@app.route('/api/site/crawl', methods=['POST'])
def site_crawl_start():
    """Запуск обхода сайта: ответ сразу, прогресс — GET /api/site/status."""
    if 'user_id' not in session:
        return jsonify({'error': 'Необходима авторизация'}), 401

    data = request.get_json(silent=True) or {}
    url = (data.get('url') or '').strip()
    if not url:
        return jsonify({'error': 'Укажите адрес сайта'}), 400
    if '://' not in url:
        url = 'https://' + url
    try:
        pages = int(data.get('pages') or 0) or _site_pages_limit()
    except (TypeError, ValueError):
        pages = _site_pages_limit()
    respect_robots = bool(data.get('respect_robots', True))
    section = bool(data.get('section', False))          # «Только этот раздел» — свой файл БЗ
    # Дробление больших разделов по подразделам: включаем вместе с режимом раздела
    split = section and bool(data.get('split', True))

    try:
        job = site_crawler.start_job(session['user_id'], url, pages, respect_robots,
                                     section=section, on_finish=_site_crawl_finished,
                                     split=split, on_finish_parts=_site_parts_finished)
    except site_crawler.CrawlError as e:
        return jsonify({'error': str(e)}), 400

    mode = f"только раздел {site_crawler.section_prefix(site_crawler.normalize_url(url))}" \
        if section else "весь сайт"
    logger.info(f"🌐 Пользователь {session.get('username')} запустил обход сайта: {url} "
                f"({mode}, лимит {pages}{', дробление по подразделам' if split else ''})")
    return jsonify({'success': True, 'job': site_crawler.public_job(job)})


@app.route('/api/site/update-changed', methods=['POST'])
def site_update_changed():
    """Обход только тех файлов, которые затронуты по карте сайта.

    Проверка пересчитывается заново (это секунды): список файлов из браузера не
    принимается на веру — отчёт мог устареть, а обход запускается настоящий.
    Дальше это обычный джоб: прогресс в GET /api/site/status, отмена — как у обхода.
    """
    if 'user_id' not in session:
        return jsonify({'error': 'Необходима авторизация'}), 401

    data = request.get_json(silent=True) or {}
    url = (data.get('url') or '').strip()
    if not url:
        return jsonify({'error': 'Укажите адрес сайта'}), 400
    if '://' not in url:
        url = 'https://' + url
    respect_robots = bool(data.get('respect_robots', True))
    only = [str(name) for name in (data.get('filenames') or []) if name]

    try:
        report = site_crawler.check_site_changes(session['user_id'], url,
                                                 respect_robots=respect_robots)
    except site_crawler.CrawlError as e:
        return jsonify({'error': str(e)}), 400
    except Exception as e:
        logger.error(f"🌐 Проверка перед обновлением не удалась для {url}: {e}")
        return jsonify({'error': f'Проверка не удалась: {e}'}), 502

    if not report.get('supported'):
        note = ('Карта сайта без дат обновления (lastmod) — обновить затронутые файлы '
                'нельзя, нужен обычный обход' if report.get('reason') == 'no_lastmod' else
                'В карте сайта нет адресов — обновить затронутые файлы нельзя, нужен обычный обход')
        return jsonify({'error': note}), 409

    affected = [f for f in report.get('files', []) if f.get('new') or f.get('changed') or f.get('gone')]
    if only:
        affected = [f for f in affected if f.get('filename') in set(only)]
    if not affected:
        return jsonify({'success': True, 'started': False,
                        'message': 'Изменений нет — обновлять нечего'})

    plans = site_crawler.plans_for_files(session['user_id'], report['domain'],
                                         [f.get('filename') for f in affected])
    if not plans:
        return jsonify({'error': 'Манифесты затронутых файлов не найдены — нужен обычный обход'}), 404

    # Лимит страниц у файла мог остаться от прежнего обхода и быть меньше, чем нужно
    # сейчас: обход должен охватить и уже собранные страницы, и изменения, иначе часть
    # страниц потеряется молча. Поднимаем лимит под объём и говорим об этом.
    by_file = {f.get('filename'): f for f in affected}
    raised = []
    for plan in plans:
        entry = by_file.get(plan['filename']) or {}
        needed = plan['pages'] + entry.get('new', 0) + entry.get('changed', 0) + entry.get('gone', 0)
        if needed > plan['page_limit']:
            new_limit = min(needed, site_crawler.MAX_PAGE_LIMIT)
            raised.append({'filename': plan['filename'], 'from': plan['page_limit'], 'to': new_limit,
                           'needed': needed, 'capped': new_limit < needed})
            plan['page_limit'] = new_limit

    try:
        job = site_crawler.start_job(session['user_id'], url, respect_robots=respect_robots,
                                     fixed_parts=plans, on_finish=_site_crawl_finished,
                                     on_finish_parts=_site_parts_finished)
    except site_crawler.CrawlError as e:
        return jsonify({'error': str(e)}), 409

    for item in raised:
        logger.info(f"⬆️ {item['filename']}: лимит страниц поднят с {item['from']} до {item['to']} "
                    f"(нужно {item['needed']}{', обрезан потолком' if item['capped'] else ''})")
    logger.info(f"⬆️ Пользователь {session.get('username')} обновляет затронутые файлы "
                f"{report.get('domain')}: {len(plans)} — новых {report.get('new')}, "
                f"изменённых {report.get('changed')}, пропавших {report.get('gone')}")
    return jsonify({'success': True, 'started': True, 'files': [p["filename"] for p in plans],
                    'limits_raised': raised,
                    'new': report.get('new'), 'changed': report.get('changed'),
                    'gone': report.get('gone'), 'job': site_crawler.public_job(job)})


@app.route('/api/site/preview')
def site_preview():
    """Что получится из введённого адреса — до запуска обхода.

    Возвращает имя файла БЗ, режим (весь сайт или раздел) и предупреждения о
    пересечении с уже проиндексированным: если раздел входит в файл всего сайта
    (или родительский раздел), одни и те же страницы окажутся в двух документах,
    и в ответах возможны повторы. Сетевых запросов здесь нет — только расчёт.
    """
    if 'user_id' not in session:
        return jsonify({'error': 'Необходима авторизация'}), 401

    url = (request.args.get('url') or '').strip()
    if not url:
        return jsonify({'ok': False, 'error': 'Укажите адрес сайта'}), 400
    if '://' not in url:
        url = 'https://' + url
    section = str(request.args.get('section', '')).lower() in ('1', 'true', 'on', 'yes')
    # plan=1 — посчитать план дробления (нужен запрос к карте сайта, поэтому только
    # по явному действию: предпросмотр вызывается на каждый ввод символа)
    want_plan = str(request.args.get('plan', '')).lower() in ('1', 'true', 'on', 'yes')

    normalized = site_crawler.normalize_url(url)
    if not normalized:
        return jsonify({'ok': False, 'error': 'Некорректный адрес сайта'}), 400
    try:
        site_crawler.assert_public_url(normalized)
    except site_crawler.CrawlError as e:
        return jsonify({'ok': False, 'error': str(e)}), 400

    domain = site_crawler.domain_of(normalized)
    prefix = site_crawler.section_prefix(normalized) if section else ''
    filename = site_crawler.site_filename(domain, prefix)
    existing = site_crawler.list_manifests(session['user_id'], domain)

    warnings = []
    if section and not prefix:
        warnings.append('Это главная страница сайта: раздел не определяется, обойдётся весь сайт.')
    if prefix:
        for manifest in existing:
            other = manifest.get('prefix') or ''
            if other == prefix:
                warnings.append(f"Раздел уже обходили ({manifest['filename']}): обновление "
                                f"перезапишет этот же файл.")
            elif not other:
                warnings.append(f"Весь сайт уже проиндексирован в {manifest['filename']}: "
                                f"те же страницы попадут и туда, и в файл раздела — в ответах "
                                f"возможны повторы.")
            elif other.startswith(prefix + '/') or prefix.startswith(other + '/'):
                warnings.append(f"Пересекается с уже проиндексированным разделом {other} "
                                f"({manifest['filename']}).")
    else:
        for manifest in existing:
            if manifest.get('prefix'):
                warnings.append(f"Раздел {manifest['prefix']} проиндексирован отдельно "
                                f"({manifest['filename']}): его страницы попадут и в общий файл сайта.")

    plan = None
    if prefix:
        try:
            plan = site_crawler.plan_split(session['user_id'], normalized,
                                           use_cache_only=not want_plan)
        except site_crawler.CrawlError:
            plan = None
        if plan and plan.get('needed'):
            names = ', '.join(f"«{p['prefix']}»" for p in plan['parts'][:3])
            warnings.append(f"Раздел большой ({plan['pages']} страниц по карте сайта): будет разбит "
                            f"на {len(plan['parts'])} подразделов, по файлу на каждый ({names}"
                            f"{' и др.' if len(plan['parts']) > 3 else ''}). В один файл влезает "
                            f"около {plan['page_budget']} страниц — остальное отбрасывается.")
        elif plan and plan.get('reason') == 'unsplittable':
            warnings.append(f"Раздел большой ({plan['pages']} страниц) и не дробится на подразделы: "
                            f"часть страниц в файл не попадёт (потолок {site_crawler.MAX_LINES} строк).")

    return jsonify({'ok': True, 'url': normalized, 'domain': domain, 'section': prefix,
                    'filename': filename, 'mode': 'section' if prefix else 'site',
                    'page_limit': _site_pages_limit(), 'warnings': warnings,
                    'existing': existing, 'split': plan})


@app.route('/api/site/status')
def site_crawl_status():
    """Состояние обхода для строки прогресса в интерфейсе."""
    if 'user_id' not in session:
        return jsonify({'error': 'Необходима авторизация'}), 401
    state = site_crawler.status_json()
    job = state.get('job') or {}
    if job.get('user_id') not in (None, session['user_id']):
        # Обход идёт у другого пользователя: свою строку прогресса ему показывать нечего
        return jsonify({'active': state['active'], 'job': None, 'other_user': True})
    return jsonify(state)


@app.route('/api/site/cancel', methods=['POST'])
def site_crawl_cancel():
    """Отмена обхода: в файл попадает то, что успели обойти."""
    if 'user_id' not in session:
        return jsonify({'error': 'Необходима авторизация'}), 401
    state = site_crawler.get_status()
    job = state.get('job') or {}
    if not state['active'] or job.get('user_id') != session['user_id']:
        return jsonify({'ok': False, 'error': 'Активного обхода нет'}), 409
    site_crawler.cancel()
    logger.info(f"⏹ Пользователь {session.get('username')} отменил обход сайта")
    return jsonify({'ok': True})


@app.route('/api/site/info')
def site_info():
    """Сведения о последнем обходе сайта для документа (кнопка «Обновить с сайта»)."""
    if 'user_id' not in session:
        return jsonify({'error': 'Необходима авторизация'}), 401
    filename = os.path.basename(request.args.get('filename') or '')
    info = site_crawler.info_for_filename(session['user_id'], filename) if filename else None
    if not info:
        return jsonify({'error': 'Сайт для этого файла не найден'}), 404
    return jsonify(info)


# === Исправленные ответы (пары «Вопрос-Ответ» в newdatabase.csv) ===

def _qa_correction_path(user_id):
    """Путь к файлу исправлений пользователя."""
    return os.path.join('Database', f'user_{user_id}', QA_CORRECTION_FILE)


def _qa_norm(text):
    """Нормализация вопроса для сравнения: регистр и лишние пробелы не важны."""
    return ' '.join((text or '').lower().split())


def _write_qa_pairs(file_path, pairs):
    """Атомарная запись пар «Вопрос-Ответ» (utf-8-sig — Excel открывает без кракозябр)."""
    os.makedirs(os.path.dirname(file_path), exist_ok=True)
    tmp_path = file_path + '.tmp'
    with open(tmp_path, 'w', encoding='utf-8-sig', newline='') as f:
        writer = csv.writer(f, delimiter=',', quoting=csv.QUOTE_MINIMAL)
        writer.writerow(['Вопрос', 'Ответ'])
        for q, a in pairs:
            writer.writerow([q, a])
    os.replace(tmp_path, file_path)


def _sync_qa_document_record(user_id, has_pairs):
    """Запись «✅ Исправления» в списке документов: есть пары — есть документ."""
    docs = [d for d in get_user_documents(user_id) if d['filename'] == QA_CORRECTION_FILE]
    if has_pairs and not docs:
        add_document(user_id, QA_CORRECTION_FILE, QA_CORRECTION_FILE, doc_group='✅ Исправления')
    elif not has_pairs:
        for d in docs:
            delete_document(d['id'], user_id)


@app.route('/api/kb/qa-corrections')
def list_qa_corrections():
    """Список исправленных ответов пользователя — для панели «✏️ Исправления»."""
    if 'user_id' not in session:
        return jsonify({'error': 'Необходима авторизация'}), 401
    pairs = parse_qa_pairs_file(_qa_correction_path(session['user_id']))
    items = [
        {'index': i, 'question': q, 'answer': a}
        for i, (q, a) in enumerate(pairs)
    ]
    return jsonify({'items': items, 'count': len(items)})


@app.route('/api/kb/qa-corrections/delete', methods=['POST'])
def delete_qa_correction():
    """Удаление одного исправления из файла newdatabase.csv.

    Тело: {index, question}. Индекс сверяем с вопросом: если файл успели изменить
    в другой вкладке, удалять «не ту» пару не будем.
    """
    if 'user_id' not in session:
        return jsonify({'error': 'Необходима авторизация'}), 401

    data = request.get_json() or {}
    index = data.get('index')
    question = (data.get('question') or '').strip()
    if not isinstance(index, int):
        return jsonify({'error': 'Не указан номер исправления'}), 400

    user_id = session['user_id']
    file_path = _qa_correction_path(user_id)
    pairs = parse_qa_pairs_file(file_path)
    if index < 0 or index >= len(pairs):
        return jsonify({'error': 'Исправление не найдено — обновите список'}), 404
    if question and _qa_norm(pairs[index][0]) != _qa_norm(question):
        return jsonify({'error': 'Список исправлений изменился — обновите панель'}), 409

    removed = pairs.pop(index)
    try:
        if pairs:
            _write_qa_pairs(file_path, pairs)
        elif os.path.exists(file_path):
            os.remove(file_path)   # исправлений не осталось — убираем и файл
    except Exception as e:
        logger.error(f"❌ Ошибка удаления исправления из {file_path}: {e}")
        return jsonify({'error': 'Не удалось удалить исправление'}), 500

    _sync_qa_document_record(user_id, bool(pairs))
    if rag_ready:
        _reindex_user_async(user_id)

    logger.info(f"🗑️ Пользователь {session.get('username')} удалил исправление: {removed[0][:80]}")
    return jsonify({'success': True, 'count': len(pairs),
                    'message': 'Исправление удалено из базы знаний'})


@app.route('/api/kb/qa-correction', methods=['POST'])
def save_qa_correction():
    """Сохранение исправленного ответа в базу знаний (newdatabase.csv).

    Тело: {question, answer}. Тот же вопрос уже исправляли → обновляем ответ,
    иначе добавляем новую пару. После записи — фоновая переиндексация БЗ.
    """
    if 'user_id' not in session:
        return jsonify({'error': 'Необходима авторизация'}), 401

    data = request.get_json() or {}
    question = (data.get('question') or '').strip()
    answer = (data.get('answer') or '').strip()
    if not question or not answer:
        return jsonify({'error': 'Вопрос и ответ не могут быть пустыми'}), 400

    user_id = session['user_id']
    file_path = _qa_correction_path(user_id)

    pairs = parse_qa_pairs_file(file_path)

    norm_q = _qa_norm(question)
    replaced = False
    for p in pairs:
        if _qa_norm(p[0]) == norm_q:
            p[1] = answer
            replaced = True
            break
    if not replaced:
        pairs.append([question, answer])

    try:
        _write_qa_pairs(file_path, pairs)
    except Exception as e:
        logger.error(f"❌ Ошибка записи {file_path}: {e}")
        try:
            tmp_path = file_path + '.tmp'
            if os.path.exists(tmp_path):
                os.remove(tmp_path)
        except OSError:
            pass
        return jsonify({'error': 'Не удалось сохранить исправление'}), 500

    # Запись о документе — для списка «Документы» и ссылки-источника в чате
    _sync_qa_document_record(user_id, True)

    if rag_ready:
        _reindex_user_async(user_id)

    action = 'обновлено' if replaced else 'добавлено'
    logger.info(f"✏️ Пользователь {session.get('username')} {action} исправление: {question[:80]}")
    return jsonify({'success': True, 'message': f'Исправление {action} в базе знаний'})


@app.route('/api/documents/delete/<int:doc_id>', methods=['POST'])
def delete_document_route(doc_id):
    """Удаление документа пользователя"""
    if 'user_id' not in session:
        return jsonify({'error': 'Необходима авторизация'}), 401

    user_id = session['user_id']

    # Получаем информацию о документе
    docs = get_user_documents(user_id)
    doc_info = next((d for d in docs if d['id'] == doc_id), None)

    if not doc_info:
        return jsonify({'error': 'Документ не найден'}), 404

    # Удаляем файл
    try:
        file_path = _doc_path(user_id, doc_info['filename'])
    except ValueError:
        file_path = ''
    if file_path and os.path.exists(file_path):
        os.remove(file_path)
        _prune_empty_dirs(file_path, _docs_dir(user_id))
        logger.info(f"🗑️ Удалён файл: {file_path}")

    # Удаляем запись из БД
    delete_document(doc_id, user_id)
    # Если файл был прайс-листом — удаляем его позиции из price_items
    delete_price_items_for_file(user_id, doc_info['filename'])

    # Переиндексация БЗ в фоне
    if rag_ready:
        _reindex_user_async(user_id)

    logger.info(f"🗑️ Пользователь {session.get('username')} удалил документ: {doc_info['filename']}")
    return jsonify({'success': True, 'message': 'Документ удалён'})


@app.route('/api/documents/download/<int:doc_id>')
def download_document(doc_id):
    """Скачивание документа пользователя"""
    if 'user_id' not in session:
        return jsonify({'error': 'Необходима авторизация'}), 401

    user_id = session['user_id']

    # Получаем информацию о документе
    docs = get_user_documents(user_id)
    doc_info = next((d for d in docs if d['id'] == doc_id), None)

    if not doc_info:
        return jsonify({'error': 'Документ не найден'}), 404

    try:
        file_path = _doc_path(user_id, doc_info['filename'])
    except ValueError:
        return jsonify({'error': 'Файл не найден на диске'}), 404
    if not os.path.exists(file_path):
        return jsonify({'error': 'Файл не найден на диске'}), 404

    logger.info(f"⬇️ Пользователь {session.get('username')} скачал документ: {doc_info['filename']}")
    return send_file(
        file_path,
        as_attachment=True,
        download_name=doc_info['original_name']
    )

@app.route('/api/documents/delete-bulk', methods=['POST'])
def delete_documents_bulk():
    """Удаление нескольких документов пользователя"""
    if 'user_id' not in session:
        return jsonify({'error': 'Необходима авторизация'}), 401

    data = request.get_json(silent=True) or {}
    ids = data.get('ids') or []
    ids = [int(i) for i in ids if str(i).isdigit()]
    if not ids:
        return jsonify({'error': 'Документы не выбраны'}), 400

    user_id = session['user_id']
    docs = get_user_documents(user_id)
    by_id = {d['id']: d for d in docs}

    deleted_names = []
    for doc_id in ids:
        doc_info = by_id.get(doc_id)
        if not doc_info:
            continue
        try:
            file_path = _doc_path(user_id, doc_info['filename'])
        except ValueError:
            file_path = ''
        if file_path and os.path.exists(file_path):
            os.remove(file_path)
            _prune_empty_dirs(file_path, _docs_dir(user_id))
            logger.info(f"🗑️ Удалён файл: {file_path}")
        delete_document(doc_id, user_id)
        delete_price_items_for_file(user_id, doc_info['filename'])
        deleted_names.append(doc_info['filename'])

    if not deleted_names:
        return jsonify({'error': 'Документы не найдены'}), 404

    # Переиндексация БЗ в фоне
    if rag_ready:
        _reindex_user_async(user_id)

    logger.info(f"🗑️ Пользователь {session.get('username')} удалил документы: {', '.join(deleted_names)}")
    return jsonify({'success': True, 'message': f'Удалено документов: {len(deleted_names)}', 'deleted': deleted_names})


@app.route('/api/documents/download-bulk')
def download_documents_bulk():
    """Скачивание нескольких документов одним ZIP-архивом"""
    if 'user_id' not in session:
        return jsonify({'error': 'Необходима авторизация'}), 401

    ids = [int(x) for x in request.args.get('ids', '').split(',') if x.strip().isdigit()]
    if not ids:
        return jsonify({'error': 'Документы не выбраны'}), 400

    user_id = session['user_id']
    docs = get_user_documents(user_id)
    by_id = {d['id']: d for d in docs}

    buf = io.BytesIO()
    used_names = set()
    added = 0
    with zipfile.ZipFile(buf, 'w', zipfile.ZIP_DEFLATED) as zf:
        for doc_id in ids:
            doc_info = by_id.get(doc_id)
            if not doc_info:
                continue
            try:
                file_path = _doc_path(user_id, doc_info['filename'])
            except ValueError:
                continue
            if not os.path.exists(file_path):
                continue
            # Уникализируем имя внутри архива (два файла с одинаковым именем)
            name = doc_info['original_name']
            base, ext = os.path.splitext(name)
            n = 2
            arcname = name
            while arcname in used_names:
                arcname = f'{base} ({n}){ext}'
                n += 1
            used_names.add(arcname)
            zf.write(file_path, arcname=arcname)
            added += 1
            logger.info(f"⬇️ В архив: {doc_info['filename']}")

    if added == 0:
        return jsonify({'error': 'Файлы не найдены на диске'}), 404

    buf.seek(0)
    logger.info(f"⬇️ Пользователь {session.get('username')} скачал архив из {added} документов")
    return send_file(buf, mimetype='application/zip', as_attachment=True, download_name='documents.zip')



@app.route('/api/kb/download/<path:filename>')
def download_kb_file(filename):
    """Скачивание файла из базы знаний по имени (клик по источнику в чате).
    Ищем сначала в папке пользователя, затем в общей базе.
    Если запрошен .txt, а рядом лежит одноимённый файл другого формата
    (например myfile.pdf) — для скачивания отдаём оригинал (приоритет .pdf)."""
    if 'user_id' not in session:
        return jsonify({'error': 'Необходима авторизация'}), 401

    safe_name = os.path.basename(filename)  # защита от path traversal
    if not safe_name:
        return jsonify({'error': 'Неверное имя файла'}), 400

    user_id = session['user_id']
    candidates = [
        os.path.join('Database', f'user_{user_id}'),
        os.path.join('Database'),
    ]

    def _pick_download(folder):
        """Выбирает файл для скачивания из папки: (путь, имя_для_скачивания) или None."""
        if not os.path.isdir(folder):
            return None
        # Если запрошен .txt и в папке есть одноимённый файл другого формата —
        # отдаём оригинал (приоритет .pdf)
        if safe_name.lower().endswith('.txt'):
            stem = os.path.splitext(safe_name)[0].lower()
            siblings = [
                f for f in os.listdir(folder)
                if os.path.isfile(os.path.join(folder, f))
                and os.path.splitext(f)[0].lower() == stem
                and f.lower() != safe_name.lower()
            ]
            if siblings:
                siblings.sort(key=lambda f: (not f.lower().endswith('.pdf'), f.lower()))
                original = siblings[0]
                logger.info(f"📎 Для источника {safe_name} скачивается оригинал: {original}")
                return os.path.join(folder, original), original
        direct = os.path.join(folder, safe_name)
        if os.path.isfile(direct):
            return direct, safe_name
        return None

    for folder in candidates:
        hit = _pick_download(folder)
        if hit:
            file_path, download_name = hit
            logger.info(f"⬇️ Пользователь {session.get('username')} скачал из чата: {download_name}")
            return send_file(file_path, as_attachment=True, download_name=download_name)

    return jsonify({'error': 'Файл не найден'}), 404


# === Telegram-бот ===

def _run_telegram_bot():
    """Запуск Telegram-бота в отдельном потоке"""
    global telegram_bot, telegram_running
    try:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        telegram_bot.run()
    except Exception as e:
        logger.error(f"Ошибка в работе Telegram бота: {e}", exc_info=True)
    finally:
        telegram_running = False


# === Редактирование текстовых документов (TXT/CSV) прямо из списка документов ===
# Правка идёт в тот же файл в Database/user_N/, поэтому id документа не меняется
# (в отличие от повторной загрузки, где старый id удаляется и создаётся новый) —
# ссылки-источники в чате продолжают указывать на тот же документ.

EDITABLE_EXT = ('.txt', '.csv')
MAX_EDIT_BYTES = 1024 * 1024   # 1 МБ: больше textarea в браузере уже не тянет
EDIT_VERSIONS_KEEP = 5         # сколько последних версий файла храним


def _docs_dir(user_id):
    return os.path.join('Database', f'user_{user_id}')


def _versions_dir(user_id):
    """Папка версий файлов — ВНЕ папки пользователя.

    Иначе синхронизация в /api/documents и индексатор (rag_core перебирает файлы
    папки пользователя) могли бы принять версии за отдельные документы.
    """
    return os.path.join('Database', '.versions', f'user_{user_id}')


def _ver_key(filename):
    """Ключ версий документа: подпапки в имени файла версии недопустимы («/» → «__»)."""
    return (filename or '').replace('\\', '/').replace('/', '__')


def _doc_path(user_id, filename):
    """Путь к файлу документа внутри папки БЗ пользователя (защита от '..' и symlink)."""
    base = os.path.realpath(_docs_dir(user_id))
    rel = (filename or '').replace('\\', '/').strip('/')
    p = os.path.realpath(os.path.join(base, *rel.split('/'))) if rel else base
    if p != base and not p.startswith(base + os.sep):
        raise ValueError('путь вне папки документов')
    return p


def _prune_empty_dirs(path, stop):
    """Удалить опустевшие подпапки после удаления файла (stop — корень БЗ, его не трогаем)."""
    stop = os.path.realpath(stop)
    d = os.path.dirname(os.path.realpath(path))
    while d != stop and d.startswith(stop + os.sep):
        try:
            os.rmdir(d)
        except OSError:
            return
        d = os.path.dirname(d)


def _is_editable(filename):
    return filename.lower().endswith(EDITABLE_EXT)


def _get_owned_doc(user_id, doc_id):
    """Документ пользователя по id (None — если нет или он чужой)."""
    for d in get_user_documents(user_id):
        if d['id'] == doc_id:
            return d
    return None


def _detect_encoding(raw):
    """Кодировка текстового файла: utf-8-sig (BOM) → utf-8 → cp1251.

    Тот же порядок, что в rag_core._read_text_preview: файл, который индекс
    читает как UTF-8, редактор не должен перекодировать (иначе кириллица поедет).
    """
    if raw.startswith(b'\xef\xbb\xbf'):
        return 'utf-8-sig'
    for enc in ('utf-8', 'cp1251'):
        try:
            raw.decode(enc)
            return enc
        except UnicodeDecodeError:
            continue
    return 'cp1251'   # не текстовый/смешанный — отдадим с заменами


def _read_text_file(path):
    """Текст файла + параметры для обратной записи (кодировка, переводы строк)."""
    with open(path, 'rb') as f:
        raw = f.read()
    encoding = _detect_encoding(raw)
    try:
        text = raw.decode(encoding)
    except UnicodeDecodeError:
        text = raw.decode(encoding, errors='replace')
    crlf = raw.count(b'\r\n')
    lf = raw.count(b'\n') - crlf
    newline = '\r\n' if crlf > lf else '\n'
    return text, encoding, newline


def _restore_newlines(text, newline):
    """textarea в браузере всегда отдаёт \n — возвращаем родные переводы строк."""
    unified = text.replace('\r\n', '\n').replace('\r', '\n')
    if newline == '\r\n':
        return unified.replace('\n', '\r\n')
    return unified


def _write_text_file(path, text, encoding):
    """Атомарная запись (tmp + os.replace): обрыв не оставит половину файла."""
    tmp_path = path + '.tmp-edit'
    with open(tmp_path, 'wb') as f:
        f.write(text.encode(encoding))
    os.replace(tmp_path, path)


def _doc_etag(path):
    """Метка версии файла — защита от правки в двух вкладках одновременно."""
    st = os.stat(path)
    return f"{st.st_mtime_ns}-{st.st_size}"


def _save_file_version(user_id, filename, keep=EDIT_VERSIONS_KEEP):
    """Копия текущего файла в .versions перед перезаписью; храним последние keep."""
    try:
        src = _doc_path(user_id, filename)
    except ValueError:
        return None
    if not os.path.isfile(src):
        return None
    vdir = _versions_dir(user_id)
    os.makedirs(vdir, exist_ok=True)
    key = _ver_key(filename)
    version = f"{key}.{time.strftime('%Y%m%d-%H%M%S')}"
    dst = os.path.join(vdir, version)
    shutil.copy2(src, dst)
    os.utime(dst, None)   # mtime = момент сохранения (для порядка чистки)
    prefix = key + '.'
    versions = sorted(v for v in os.listdir(vdir)
                      if v.startswith(prefix) and os.path.isfile(os.path.join(vdir, v)))
    for old in versions[:-keep]:
        try:
            os.remove(os.path.join(vdir, old))
        except OSError:
            pass
    return version


def _count_csv_rows(file_path):
    """Сколько строк данных в CSV — для отчёта «N позиций из M строк»."""
    try:
        return sum(1 for row in _iter_csv_rows(file_path) if any(str(c).strip() for c in row))
    except Exception as e:
        logger.error(f"Ошибка подсчёта строк CSV {file_path}: {e}")
        return 0


def _after_text_edit(user_id, doc, filename, file_path):
    """После правки: группа по новому содержимому, ре-парсинг прайса, индексация."""
    info = {'doc_group': doc.get('doc_group') or '', 'is_price_list': False,
            'price_count': 0, 'price_total': 0, 'price_lost': False}
    is_price = False

    if filename.lower().endswith('.csv'):
        try:
            rows = parse_price_list(file_path)
        except Exception as e:
            logger.error(f"❌ Ошибка разбора прайс-листа после правки {filename}: {e}")
            rows = []
        if rows:
            is_price = True
            replace_price_items(user_id, filename, rows)
            info['is_price_list'] = True
            info['price_count'] = len(rows)
            info['price_total'] = _count_csv_rows(file_path)
            update_document_group(doc['id'], user_id, '💲 Прайс-листы')
            info['doc_group'] = '💲 Прайс-листы'
            logger.info(f"📋 Прайс-лист {filename} переразобран после правки: {len(rows)} позиций")
        elif filename in get_price_files(user_id):
            # Таблица сломана правкой: старые позиции устарели — снимаем их из поиска.
            delete_price_items_for_file(user_id, filename)
            info['price_lost'] = True
            logger.warning(f"⚠️ {filename} больше не распознаётся как прайс-лист: позиции сняты")

    if not is_price:
        group = detect_doc_group(filename, _read_text_preview(file_path), False)
        if group != (doc.get('doc_group') or ''):
            update_document_group(doc['id'], user_id, group)
        info['doc_group'] = group

    if rag_ready:
        _reindex_user_async(user_id)
    return info


@app.route('/api/documents/<int:doc_id>/text')
def get_document_text(doc_id):
    """Текст документа для редактора (.txt/.csv, только свои файлы)."""
    if 'user_id' not in session:
        return jsonify({'error': 'Необходима авторизация'}), 401

    user_id = session['user_id']
    doc = _get_owned_doc(user_id, doc_id)
    if not doc:
        return jsonify({'error': 'Документ не найден'}), 404

    filename = (doc['filename'] or '').replace('\\', '/')
    if not _is_editable(filename):
        return jsonify({'error': 'Этот формат нельзя править как текст — только скачать и загрузить заново'}), 400

    try:
        path = _doc_path(user_id, filename)
    except ValueError:
        return jsonify({'error': 'Файл не найден на диске'}), 404
    if not os.path.isfile(path):
        return jsonify({'error': 'Файл не найден на диске'}), 404

    size = os.path.getsize(path)
    if size > MAX_EDIT_BYTES:
        return jsonify({'error': f'Файл больше {MAX_EDIT_BYTES // (1024 * 1024)} МБ — правка в браузере недоступна, скачайте файл',
                        'too_big': True, 'size': size}), 413

    text, encoding, newline = _read_text_file(path)

    # txT-дубль для эмбеддингов: рядом лежит одноимённый файл другого формата,
    # и по ссылке из чата скачается ИМЕННО ОН (см. download_kb_file).
    is_rag_helper = False
    if filename.lower().endswith('.txt'):
        stem = os.path.splitext(filename)[0].lower()
        folder = _docs_dir(user_id)
        is_rag_helper = any(
            f.lower() != filename.lower() and os.path.splitext(f)[0].lower() == stem
            and not f.lower().endswith('.txt') and os.path.isfile(os.path.join(folder, f))
            for f in os.listdir(folder)
        )

    price_files = {}
    try:
        price_files = get_price_files(user_id)
    except Exception as e:
        logger.error(f"Ошибка определения прайс-листов: {e}")

    return jsonify({
        'success': True,
        'id': doc_id,
        'filename': doc['original_name'],
        'text': text,
        'etag': _doc_etag(path),
        'encoding': encoding,
        'newline': 'CRLF' if newline == '\r\n' else 'LF',
        'size': size,
        'is_rag_helper': is_rag_helper,
        'is_price_list': filename in price_files,
        'price_count': price_files.get(filename, 0),
    })


@app.route('/api/documents/<int:doc_id>/save', methods=['POST'])
def save_document_text(doc_id):
    """Сохранение текста из редактора: версия в .versions → запись → переиндексация."""
    if 'user_id' not in session:
        return jsonify({'error': 'Необходима авторизация'}), 401

    user_id = session['user_id']
    data = request.get_json(silent=True) or {}
    text = data.get('text')
    if not isinstance(text, str):
        return jsonify({'error': 'Не передан текст документа'}), 400

    doc = _get_owned_doc(user_id, doc_id)
    if not doc:
        return jsonify({'error': 'Документ не найден'}), 404

    filename = (doc['filename'] or '').replace('\\', '/')
    if not _is_editable(filename):
        return jsonify({'error': 'Этот формат нельзя править как текст'}), 400

    try:
        path = _doc_path(user_id, filename)
    except ValueError:
        return jsonify({'error': 'Файл не найден на диске'}), 404
    if not os.path.isfile(path):
        return jsonify({'error': 'Файл не найден на диске'}), 404

    # Конфликт: файл менялся в другой вкладке/сессии после открытия редактора
    current_etag = _doc_etag(path)
    client_etag = data.get('etag')
    if client_etag and client_etag != current_etag:
        logger.warning(f"⚠️ Конфликт правки {filename} (user {user_id}): {client_etag} != {current_etag}")
        return jsonify({'error': 'Файл уже изменён в другой вкладке или сессии. Перезагрузите текст, чтобы не потерять чужие правки.',
                        'conflict': True, 'etag': current_etag}), 409

    _, encoding, newline = _read_text_file(path)
    payload = _restore_newlines(text, newline)
    try:
        encoded = payload.encode(encoding)
    except UnicodeEncodeError as e:
        bad = payload[e.start:e.end]
        return jsonify({'error': f'Символ «{bad}» нельзя записать в кодировке {encoding}: файл был загружен в ней. '
                                 f'Уберите символ или загрузите файл заново в UTF-8.'}), 400

    if len(encoded) > MAX_EDIT_BYTES:
        return jsonify({'error': f'После правки файл больше {MAX_EDIT_BYTES // (1024 * 1024)} МБ — сохранение отменено'}), 413

    version = _save_file_version(user_id, filename)
    try:
        _write_text_file(path, payload, encoding)
    except OSError as e:
        logger.error(f"❌ Не удалось записать {filename} (user {user_id}): {e}")
        return jsonify({'error': f'Не удалось записать файл: {e}'}), 500

    info = _after_text_edit(user_id, doc, filename, path)
    logger.info(f"✏️ Пользователь {session.get('username')} сохранил правку документа: {filename}")

    message = 'Файл сохранён'
    if info['is_price_list']:
        message += f". Прайс-лист переразобран: распознано {info['price_count']} позиций из {info['price_total']} строк"
    if info['price_lost']:
        message += '. ⚠️ Таблица с ценами больше не распознаётся — прежние позиции сняты из поиска'
    if rag_ready:
        message += '. Индексация базы знаний запущена в фоне'

    return jsonify({'success': True, 'message': message, 'etag': _doc_etag(path),
                    'version': version, 'encoding': encoding, **info})


@app.route('/api/documents/<int:doc_id>/versions')
def list_document_versions(doc_id):
    """Список сохранённых версий файла (последние EDIT_VERSIONS_KEEP)."""
    if 'user_id' not in session:
        return jsonify({'error': 'Необходима авторизация'}), 401

    user_id = session['user_id']
    doc = _get_owned_doc(user_id, doc_id)
    if not doc:
        return jsonify({'error': 'Документ не найден'}), 404

    filename = (doc['filename'] or '').replace('\\', '/')
    if not _is_editable(filename):
        return jsonify({'error': 'Этот формат нельзя править как текст'}), 400

    vdir = _versions_dir(user_id)
    prefix = _ver_key(filename) + '.'
    versions = []
    if os.path.isdir(vdir):
        for v in sorted(os.listdir(vdir), reverse=True):
            vpath = os.path.join(vdir, v)
            if not v.startswith(prefix) or not os.path.isfile(vpath):
                continue
            stamp = v[len(prefix):]
            try:
                saved_at = datetime.strptime(stamp, '%Y%m%d-%H%M%S').strftime('%d.%m.%Y %H:%M:%S')
            except ValueError:
                saved_at = stamp
            versions.append({'version': v, 'saved_at': saved_at, 'size': os.path.getsize(vpath)})
    return jsonify({'success': True, 'versions': versions})


@app.route('/api/documents/<int:doc_id>/versions/restore', methods=['POST'])
def restore_document_version(doc_id):
    """Откат файла к сохранённой версии (текущее состояние тоже сохраняется)."""
    if 'user_id' not in session:
        return jsonify({'error': 'Необходима авторизация'}), 401

    user_id = session['user_id']
    doc = _get_owned_doc(user_id, doc_id)
    if not doc:
        return jsonify({'error': 'Документ не найден'}), 404

    filename = (doc['filename'] or '').replace('\\', '/')
    if not _is_editable(filename):
        return jsonify({'error': 'Этот формат нельзя править как текст'}), 400

    data = request.get_json(silent=True) or {}
    version = os.path.basename(str(data.get('version') or ''))
    vdir = _versions_dir(user_id)
    vpath = os.path.join(vdir, version)
    # Берём только имя из списка версий этого файла: защита от path traversal
    if not version.startswith(_ver_key(filename) + '.') or not os.path.isfile(vpath):
        return jsonify({'error': 'Версия не найдена'}), 404

    try:
        path = _doc_path(user_id, filename)
    except ValueError:
        return jsonify({'error': 'Файл не найден на диске'}), 404
    if not os.path.isfile(path):
        return jsonify({'error': 'Файл не найден на диске'}), 404

    _save_file_version(user_id, filename)   # откат тоже обратим
    shutil.copy2(vpath, path)
    info = _after_text_edit(user_id, doc, filename, path)
    logger.info(f"↩️ Пользователь {session.get('username')} откатил {filename} к версии {version}")

    return jsonify({'success': True, 'message': f'Файл восстановлен из версии {version}',
                    'etag': _doc_etag(path), **info})


@app.route('/telegram/status')
def telegram_status():
    """Статус Telegram-бота"""
    if 'user_id' not in session:
        return jsonify({'running': False, 'has_token': False}), 401
    global telegram_running
    settings = RAGSettings()
    token = (settings.get("telegram_bot_token") or "").strip()
    has_token = bool(token and token != "YOUR_BOT_TOKEN_HERE" and len(token) > 20)
    return jsonify({
        'running': telegram_running,
        'has_token': has_token,
    })


@app.route('/telegram/start', methods=['POST'])
def telegram_start():
    """Запуск Telegram-бота"""
    if 'user_id' not in session:
        return jsonify({'success': False, 'error': 'Необходима авторизация'}), 401

    global telegram_bot, telegram_thread, telegram_running

    if telegram_running:
        return jsonify({'success': True, 'message': 'Бот уже запущен'})

    data = request.get_json(silent=True) or {}
    token = (data.get('token') or "").strip()
    if not token:
        settings = RAGSettings()
        token = (settings.get("telegram_bot_token") or "").strip()

    if not token or token == "YOUR_BOT_TOKEN_HERE" or len(token) < 20:
        return jsonify({'success': False, 'error': 'Введите валидный Telegram Bot Token'}), 400

    try:
        settings = RAGSettings()
        settings.set("telegram_bot_token", token)
        settings.save_settings()

        from telegram_bot import TelegramRAGBot
        telegram_bot = TelegramRAGBot(token)
        telegram_running = True
        telegram_thread = threading.Thread(target=_run_telegram_bot, daemon=True)
        telegram_thread.start()

        return jsonify({'success': True, 'message': 'Бот запущен. Проверьте Telegram.'})
    except Exception as e:
        telegram_running = False
        logger.exception(f"Ошибка запуска Telegram бота: {e}")
        return jsonify({'success': False, 'error': 'Не удалось запустить бота'}), 500


@app.route('/telegram/stop', methods=['POST'])
def telegram_stop():
    """Остановка Telegram-бота"""
    if 'user_id' not in session:
        return jsonify({'success': False, 'error': 'Необходима авторизация'}), 401

    global telegram_bot, telegram_running

    if not telegram_running:
        return jsonify({'success': True, 'message': 'Бот не был запущен'})

    try:
        if telegram_bot:
            telegram_bot.stop()
        telegram_running = False
        return jsonify({'success': True, 'message': 'Бот остановлен'})
    except Exception as e:
        logger.exception(f"Ошибка остановки Telegram бота: {e}")
        return jsonify({'success': False, 'error': 'Не удалось остановить бота'}), 500



# === Админ-панель (скрытая страница /admin — ссылок на неё нигде нет) ===
# Учётка админа НЕ в git: admin_config.json (gitignored, как db_config.json) либо
# переменные окружения ADMIN_USERNAME / ADMIN_PASSWORD. Если ничего не задано —
# вход в админку отключён (все попытки логина отклоняются).
_ADMIN_CONFIG_FILE = "admin_config.json"


def _load_admin_credentials():
    """(username, password) админа: env → admin_config.json → (None, None)."""
    env_user = os.environ.get("ADMIN_USERNAME", "").strip()
    env_pass = os.environ.get("ADMIN_PASSWORD", "")
    if env_user and env_pass:
        return env_user, env_pass
    try:
        with open(_ADMIN_CONFIG_FILE, "r", encoding="utf-8") as f:
            cfg = json.load(f)
        user = (cfg.get("admin_username") or "").strip()
        password = cfg.get("admin_password") or ""
        if user and password:
            return user, password
    except OSError:
        pass
    except ValueError:
        logger.error(f"⚠️ {_ADMIN_CONFIG_FILE} повреждён — вход в админ-панель отключён")
    return None, None


def _scrub_chat_logs(user_id):
    """Вычитка строк пользователя из файловых логов чата (chat_logs/*.log).

    Логи пишутся построчно с пометкой «(ID: N):». Перезапись через временный
    файл + os.replace; при ошибке (файл занят) файл пропускается — best-effort.
    """
    pattern = re.compile(rf"\(ID: {user_id}\):")
    removed = 0
    log_dir = "chat_logs"
    if not os.path.isdir(log_dir):
        return 0
    for fname in sorted(os.listdir(log_dir)):
        if not fname.startswith("chat_") or not fname.endswith(".log"):
            continue
        path = os.path.join(log_dir, fname)
        try:
            with open(path, "r", encoding="utf-8", errors="replace") as f:
                lines = f.readlines()
        except OSError:
            continue
        kept = [ln for ln in lines if not pattern.search(ln)]
        if len(kept) == len(lines):
            continue
        removed += len(lines) - len(kept)
        tmp = path + ".tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                f.writelines(kept)
            os.replace(tmp, path)
        except OSError as e:
            logger.warning(f"⚠️ Не удалось вычистить {fname}: {e} (файл занят?)")
            try:
                os.remove(tmp)
            except OSError:
                pass
    if removed:
        logger.info(f"🧹 Из chat_logs вычищено {removed} строк пользователя #{user_id}")
    return removed


# === Админка: модели LLM и OCR (страница /admin) ===
# Модель векторизации из админки НЕ переключается: она прошита в rag_core
# (_get_embedding_model), её смена требует полной переиндексации всех баз знаний —
# на странице она показывается справочно.
# === Админка: почта для заявок с сайта (форма вместо mailto на /prices и лендинге) ===
# Пароль ящика хранится в app_settings и в браузер не отдаётся: в форме — только
# признак «задан / не задан», пустое поле = «не менять».
_MAIL_SETTINGS_KEYS = ("mail_enabled", "mail_smtp_host", "mail_smtp_port",
                       "mail_smtp_mode", "mail_smtp_user", "mail_from", "mail_to")
_MAIL_PASSWORD_KEY = "mail_smtp_password"


def _admin_mail_view(settings):
    """Значения блока «Почта» для шаблона админки."""
    cfg = mailer.mail_settings(settings)
    return {
        "values": {key: cfg[key] for key in _MAIL_SETTINGS_KEYS},
        "password_set": bool(str(cfg[_MAIL_PASSWORD_KEY] or '').strip()),
        "configured": mailer.is_configured(cfg),
    }


def _admin_mail_updates(data):
    """Проверка JSON блока «Почта» → (updates, errors). Пустой пароль = не менять."""
    updates, errors = {}, []
    host = str(data.get('mail_smtp_host', '') or '').strip()
    if not host or any(c.isspace() for c in host) or len(host) > 120:
        errors.append("SMTP-сервер: укажите хост, например smtp.spaceweb.ru")
    else:
        updates['mail_smtp_host'] = host
    try:
        port = int(str(data.get('mail_smtp_port', '')).strip())
    except (TypeError, ValueError):
        port = None
    if port is None or not 1 <= port <= 65535:
        errors.append("Порт SMTP: целое число 1–65535")
    else:
        updates['mail_smtp_port'] = port
    for key, label in (('mail_from', 'Отправитель'), ('mail_to', 'Получатель')):
        value = str(data.get(key, '') or '').strip()
        if not _LEAD_EMAIL_RE.match(value) or len(value) > 120:
            errors.append(f"{label}: нужен адрес вида name@domain.ru")
        else:
            updates[key] = value
    updates['mail_smtp_user'] = str(data.get('mail_smtp_user', '') or '').strip()[:120]
    password = str(data.get('mail_smtp_password', '') or '')
    if password:
        if any(c.isspace() for c in password) or len(password) < 4:
            errors.append("Пароль ящика: похоже на опечатку (пробел или короче 4 символов)")
        else:
            updates[_MAIL_PASSWORD_KEY] = password
    mode = str(data.get('mail_smtp_mode', '') or '').strip().lower()
    if mode not in ('ssl', 'starttls', 'plain'):
        errors.append("Шифрование: выберите SSL, STARTTLS или «без шифрования»")
    else:
        updates['mail_smtp_mode'] = mode
    updates['mail_enabled'] = bool(data.get('mail_enabled'))
    return updates, errors


_ADMIN_SECRET_KEYS = ("llm_api_key", "llm_provider_api_key", "llm_openrouter_api_key")
_ADMIN_SECRET_LABELS = {
    "llm_api_key": "DashScope (он же для OCR)",
    "llm_provider_api_key": "DeepSeek",
    "llm_openrouter_api_key": "OpenRouter",
}


_ADMIN_BASE_URLS_KEY = "llm_base_urls"


def _parse_base_urls(raw):
    """Значение app_settings → {провайдер: адрес}; мусор, чужие ключи и не-адреса отбрасываются."""
    try:
        data = json.loads(raw) if isinstance(raw, str) else (raw or {})
    except (TypeError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {str(name): str(url).strip().rstrip("/") for name, url in data.items()
            if name in model_catalog.PROVIDERS and str(url).startswith(("http://", "https://"))}


def _admin_base_urls(settings):
    """Адрес каждого провайдера: умолчание каталога ← запомненный ← текущий активный.

    Память адресов нужна админке: раньше при смене провайдера поле адреса оставалось
    прежним, и можно было сохранить адрес чужого провайдера (например, сервера модели
    на Чебе при облачном ключе) — запросы падали с 401. Рантайм (rag_core) по-прежнему
    читает ОДИН активный llm_base_url, поэтому формат настроек не меняется.
    """
    urls = {name: (info or {}).get("base_url", "") for name, info in model_catalog.PROVIDERS.items()}
    urls.update(_parse_base_urls(settings.get(_ADMIN_BASE_URLS_KEY, "")))
    provider = str(settings.get("llm_provider", "") or "")
    current = str(settings.get("llm_base_url", "") or "").strip().rstrip("/")
    if provider in model_catalog.PROVIDERS and current:
        urls[provider] = current      # активная настройка — источник правды для текущего провайдера
    return urls


def _admin_models_view(settings):
    """Данные блока «Модели» для шаблона.

    Значения API-ключей НЕ отдаются в браузер даже админу: страница — это HTTP-ответ,
    секретам в нём не место. Вместо значения — признак «задан / не задан».
    """
    return {
        "values": {k: settings.get(k, "") for k in
                   ("llm_provider", "llm_model", "llm_base_url",
                    "ocr_model", "ocr_base_url", "ocr_dpi",
                    "image_model", "image_max_side", "search_top_k")},
        "flags": {"disable_llm_models": bool(settings.get("disable_llm_models", False)),
                  "ocr_enabled": bool(settings.get("ocr_enabled", False)),
                  "image_enabled": bool(settings.get("image_enabled", True))},
        "key_states": {k: ("задан" if str(settings.get(k, "") or "").strip() else "не задан")
                       for k in _ADMIN_SECRET_KEYS},
        "key_labels": _ADMIN_SECRET_LABELS,
        "providers": model_catalog.provider_names(),
        "catalog": model_catalog.PROVIDERS,
        "base_urls": _admin_base_urls(settings),
        "ocr_models": model_catalog.OCR_MODELS,
        "image_models": model_catalog.IMAGE_MODELS,
        "embedding_model": model_catalog.EMBEDDING_MODEL,
    }


def _admin_settings_updates(data, settings=None):
    """Проверка JSON из админки → (updates, errors).

    ``settings`` — текущие настройки из БД: нужны, чтобы дописать память адресов по
    провайдерам. Без них (settings=None) память просто не обновляется.

    Пустое поле ключа = «не менять»: так админ не затирает ключ случайно, а
    llm_api_key (общий с OCR) остаётся живым при смене LLM-провайдера.
    """
    updates, errors = {}, []
    provider = str(data.get("llm_provider", "") or "").strip()
    if provider not in model_catalog.PROVIDERS:
        errors.append(f"неизвестный провайдер LLM: {provider}")
    else:
        updates["llm_provider"] = provider
    for key, label in (("llm_model", "модель LLM"), ("ocr_model", "OCR-модель")):
        value = str(data.get(key, "") or "").strip()
        if not value:
            errors.append(f"{label} не может быть пустой")
        elif len(value) > 120 or any(c.isspace() for c in value):
            errors.append(f"{label}: недопустимое значение")
        else:
            updates[key] = value
    for key, label in (("llm_base_url", "LLM base_url"), ("ocr_base_url", "OCR base_url")):
        value = str(data.get(key, "") or "").strip().rstrip("/")
        if not value.startswith(("http://", "https://")):
            errors.append(f"{label}: нужен адрес вида https://…")
        else:
            updates[key] = value
    # Память адресов: сохраняем адрес, введённый для ЭТОГО провайдера, чтобы при
    # следующем переключении поле заполнилось само.
    if provider in model_catalog.PROVIDERS and "llm_base_url" in updates:
        remembered = _parse_base_urls((settings or {}).get(_ADMIN_BASE_URLS_KEY, ""))
        remembered[provider] = updates["llm_base_url"]
        updates[_ADMIN_BASE_URLS_KEY] = remembered
    try:
        dpi = int(str(data.get("ocr_dpi", "")).strip())
    except (TypeError, ValueError):
        dpi = None
    if dpi is None or not 50 <= dpi <= 600:
        errors.append("OCR dpi: целое число 50–600")
    else:
        updates["ocr_dpi"] = dpi
    # top-K поиска — ОДНО значение на все модели (облачные и локальные). Больше
    # фрагментов = полнее контекст, но длиннее промпт: у локальной модели на GPU это
    # прямое время обработки промпта перед первым словом ответа.
    # Ключа нет в запросе — значение не трогаем (прежние клиенты шлют без него).
    if "search_top_k" in data:
        try:
            top_k = int(str(data.get("search_top_k", "")).strip())
        except (TypeError, ValueError):
            top_k = None
        if top_k is None or not 1 <= top_k <= 50:
            errors.append("top-K поиска: целое число 1–50")
        else:
            updates["search_top_k"] = top_k
    updates["ocr_enabled"] = bool(data.get("ocr_enabled"))
    # Распознавание изображений: у старых страниц админки этих полей нет — тогда значения
    # НЕ трогаем (иначе сохранение из старого интерфейса тихо выключило бы распознавание).
    if "image_model" in data:
        value = str(data.get("image_model", "") or "").strip()
        if not value:
            errors.append("модель распознавания изображений не может быть пустой")
        elif len(value) > 120 or any(c.isspace() for c in value):
            errors.append("модель распознавания изображений: недопустимое значение")
        else:
            updates["image_model"] = value
    if "image_enabled" in data:
        updates["image_enabled"] = bool(data.get("image_enabled"))
    if "image_max_side" in data:
        try:
            max_side = int(str(data.get("image_max_side", "")).strip())
        except (TypeError, ValueError):
            max_side = None
        if max_side is None or not 200 <= max_side <= 4000:
            errors.append("Сторона изображения: целое число 200–4000 пикселей")
        else:
            updates["image_max_side"] = max_side
    updates["disable_llm_models"] = bool(data.get("disable_llm_models"))
    for key in _ADMIN_SECRET_KEYS:
        value = str(data.get(key, "") or "").strip()
        if not value:      # пусто — ключ не трогаем
            continue
        if len(value) < 8 or any(c.isspace() for c in value):
            errors.append(f"ключ ({_ADMIN_SECRET_LABELS[key]}): похоже на опечатку — "
                          f"короче 8 символов или с пробелом")
            continue
        updates[key] = value
    return updates, errors


@app.route('/admin', methods=['GET', 'POST'])
def admin():
    """Скрытая админ-панель: вход по отдельной учётке + список пользователей.

    Доступ только по прямому URL — ссылок на страницу нигде нет.
    """
    if request.method == 'POST':
        # Rate-limit на попытки входа (10 за 5 минут)
        if _rate_limited("admin_login", limit=10, window=300):
            flash("Слишком много попыток входа. Подождите немного.", 'error')
            return render_template('admin.html', mode='login'), 429
        username = request.form.get('username', '').strip()
        password = request.form.get('password', '')
        admin_user, admin_pass = _load_admin_credentials()
        if (admin_user and admin_pass and username == admin_user
                and secrets.compare_digest(password, admin_pass)):
            session['admin'] = True
            logger.info(f"🔐 Вход в админ-панель: {username}")
            return redirect(url_for('admin'))
        logger.warning(f"🚫 Неудачная попытка входа в админ-панель: {username}")
        flash("Неверное имя пользователя или пароль", 'error')

    if session.get('admin'):
        users = get_all_users_with_stats()
        # Название папки БЗ пользователя на диске (справка для админа; локально)
        for u in users:
            u['kb_folder'] = os.path.join('Database', f"user_{u['id']}")
            u['kb_folder_exists'] = os.path.isdir(u['kb_folder'])
        settings = get_all_settings()
        return render_template('admin.html', mode='dashboard', users=users,
                               models=_admin_models_view(settings),
                               mail=_admin_mail_view(settings),
                               leads=list_leads(200), leads_total=count_leads())
    return render_template('admin.html', mode='login')


@app.route('/admin/logout', methods=['POST'])
def admin_logout():
    """Выход из админ-панели (пользовательская сессия не трогается)."""
    session.pop('admin', None)
    return redirect(url_for('admin'))


@app.route('/admin/api/settings', methods=['POST'])
def admin_save_settings():
    """Сохранение моделей LLM/OCR из админ-панели (только админ).

    Настройки общие для всех пользователей (таблица app_settings). Сразу после
    записи перечитываем их в этом же процессе: веб-сервер применяет новую модель
    со следующего запроса, перезапуск не нужен (ask_model() тоже делает reload()).
    """
    if not session.get('admin'):
        return jsonify({'error': 'Доступ запрещён'}), 403
    data = request.get_json(silent=True) or {}
    updates, errors = _admin_settings_updates(data, get_all_settings())
    if errors:
        return jsonify({'error': '; '.join(errors)}), 400
    if not set_settings(updates):
        return jsonify({'error': 'Не удалось сохранить настройки в БД'}), 500
    try:
        from rag_core import settings as rag_settings
        rag_settings.reload()   # чтобы OCR/LLM в этом процессе увидели новые значения сразу
    except Exception as e:
        logger.error(f"Настройки сохранены, но не перечитаны в процессе: {e}")
    changed = [k for k in updates
               if k not in _ADMIN_SECRET_KEYS and k != _ADMIN_BASE_URLS_KEY]
    secrets = [k for k in updates if k in _ADMIN_SECRET_KEYS]
    logger.info(f"⚙️ Админ изменил настройки моделей: {', '.join(changed)}"
                + (f" (+ключи: {', '.join(secrets)})" if secrets else ""))
    message = "Настройки сохранены и применены"
    if secrets:
        message += " (ключи обновлены, значения не показываются)"
    return jsonify({'success': True, 'message': message, 'changed': changed})


@app.route('/admin/api/mail-settings', methods=['POST'])
def admin_save_mail_settings():
    """Сохранение настроек почты заявок (+ необязательное тестовое письмо)."""
    if not session.get('admin'):
        return jsonify({'error': 'Доступ запрещён'}), 403
    data = request.get_json(silent=True) or {}
    updates, errors = _admin_mail_updates(data)
    if errors:
        return jsonify({'error': '; '.join(errors)}), 400
    if not set_settings(updates):
        return jsonify({'error': 'Не удалось сохранить настройки в БД'}), 500
    changed = [key for key in updates if key != _MAIL_PASSWORD_KEY]
    logger.info("⚙️ Админ изменил настройки почты заявок: " + ", ".join(changed)
                + (" (+пароль ящика)" if _MAIL_PASSWORD_KEY in updates else ""))
    if data.get('send_test'):
        ok, err = mailer.send_test_mail()
        if ok:
            return jsonify({'success': True, 'message': 'Настройки почты сохранены · тестовое письмо отправлено'})
        logger.warning(f"📧 Тестовое письмо не ушло: {err}")
        return jsonify({'success': True, 'warning': f'Настройки сохранены, но тестовое письмо не ушло: {err}'})
    return jsonify({'success': True, 'message': 'Настройки почты сохранены'})


@app.route('/admin/api/lead-delete', methods=['POST'])
def admin_delete_lead():
    """Удаление заявки с сайта (только админ)."""
    if not session.get('admin'):
        return jsonify({'error': 'Доступ запрещён'}), 403
    data = request.get_json(silent=True) or {}
    lead_id = data.get('lead_id')
    if (not isinstance(lead_id, int) or isinstance(lead_id, bool) or lead_id <= 0):
        return jsonify({'error': 'Некорректный запрос'}), 400
    if not delete_lead(lead_id):
        return jsonify({'error': 'Заявка не найдена'}), 404
    logger.info(f"🗑️ Админ удалил заявку с сайта #{lead_id}")
    return jsonify({'success': True, 'message': f"Заявка #{lead_id} удалена"})


@app.route('/admin/api/delete-user', methods=['POST'])
def admin_delete_user():
    """Полное удаление пользователя и всех его данных (только для админа)."""
    if not session.get('admin'):
        return jsonify({'error': 'Доступ запрещён'}), 403
    data = request.get_json(silent=True) or {}
    user_id = data.get('user_id')
    if (not isinstance(user_id, int) or isinstance(user_id, bool)
            or user_id <= 0 or data.get('confirm') is not True):
        return jsonify({'error': 'Некорректный запрос'}), 400

    users = get_all_users_with_stats()
    user = next((u for u in users if u['id'] == user_id), None)
    if not user:
        return jsonify({'error': 'Пользователь не найден'}), 404

    # 1) Выгружаем RAGCore из памяти (эмбеддинги/BM25 — гигабайты RAM)
    drop_user_rag(user_id)
    # 2) БД: каскад ON DELETE CASCADE чистит документы, прайсы, чат, аналитику
    ok, _ = delete_user(user_id)
    if not ok:
        return jsonify({'error': 'Ошибка удаления пользователя из БД'}), 500
    # 3) Файлы пользователя и кэш эмбеддингов на диске
    removed_dirs = []
    for folder in (os.path.join('Database', f'user_{user_id}'),
                   os.path.join('embeddings_cache', f'user_{user_id}')):
        if os.path.isdir(folder):
            shutil.rmtree(folder, ignore_errors=True)
            removed_dirs.append(folder)
    # 4) Вычитка строк пользователя из файловых логов чата
    scrubbed = _scrub_chat_logs(user_id)
    logger.info(f"🗑️ Админ удалил пользователя {user['username']} (#{user_id}): "
                f"папки {removed_dirs}, строк логов: {scrubbed}")
    return jsonify({'success': True,
                    'message': f"Пользователь {user['username']} удалён со всеми данными",
                    'removed_dirs': removed_dirs, 'log_lines_scrubbed': scrubbed})


@app.route('/admin/api/delete-analytics', methods=['POST'])
def admin_delete_analytics():
    """Удаление аналитики запросов пользователя (сам пользователь сохраняется)."""
    if not session.get('admin'):
        return jsonify({'error': 'Доступ запрещён'}), 403
    data = request.get_json(silent=True) or {}
    user_id = data.get('user_id')
    if not isinstance(user_id, int) or isinstance(user_id, bool) or user_id <= 0:
        return jsonify({'error': 'Некорректный запрос'}), 400
    deleted = delete_user_analytics(user_id)
    return jsonify({'success': True, 'deleted': deleted,
                    'message': f'Удалено записей аналитики: {deleted}'})



# ============================================================
# Сайт-виджет: чат-бот для встраивания на сайт клиента
# ============================================================
# Модель: на сайт клиента ставится <script src="https://.../widget.js" data-key="КЛЮЧ">.
# Загрузчик рисует плавающий бабл; по клику открывается iframe на /widget/<key>.
# Вся переписка идёт ВНУТРИ iframe — то есть это same-origin запросы к /api/widget/*:
# не нужны ни CORS, ни third-party cookies (которые режут Safari/Chrome).
# Идентичность посетителя — visitor_id в localStorage iframe; история каждого
# посетителя хранится в chat_history с device_id='wid:<widget>:<visitor>'.
# Ключ виджета = настоящий контроль доступа; allowed_domains — мягкая проверка
# (заявленный родительский Origin): отсекает случайное «скопировали и вставили»,
# но не злоумышленника с curl — поэтому дневной лимит запросов обязателен.

_WIDGET_SOURCES_RE = re.compile(r'\n*Источники:.*$', re.S)
_WIDGET_HEX_RE = re.compile(r'#[0-9a-fA-F]{6}')


def _saved(msg_id, saved_ids):
    """Запомнить id сохранённой реплики (см. saved_ids в _visitor_answer)."""
    if saved_ids is not None and msg_id:
        saved_ids.append(int(msg_id))
    return msg_id


def _visitor_answer(user_id, question, scope, label, bot_label='Бот', strip_sources=True,
                    still_wanted=None, saved_ids=None):
    """Единый путь ответа внешнему собеседнику: виджет на сайте и чат-бот в MAX.

    Диалог изолирован по device_id=scope — у каждого собеседника своя лента,
    без fallback на основной чат владельца ('web').
    still_wanted — необязательная проверка после генерации: пока модель думала,
    диалог могли забрать на себя, и тогда опоздавший ответ бота не сохраняется
    и не отдаётся собеседнику (иначе бот говорит поверх менеджера).
    saved_ids — необязательный список: в него складываются id сохранённых реплик
    (виджету нужно знать, до какого id лента уже показана гостю).
    Возвращает (answer, err): при ошибке answer=None, err — текст для собеседника.
    """
    try:
        # Первый вопрос нового собеседника — владельцу уходит письмо
        _notify_new_dialog(user_id, scope, question, label)
        user_rag = get_user_rag(user_id)
        provider, model = _rag_provider_model(user_rag)
        _saved(save_message(user_id, 'user', question, device_id=scope), saved_ids)
        chat_logger.log_message(label, user_id, question, is_bot=False,
                                provider=provider, model=model)
        history = _chat_context(user_id, scope, external=True)
        answer = user_rag.ask_model(question, user_prompt=get_user_prompt(user_id), history=history)
        if still_wanted is not None and not still_wanted():
            # Диалог перехватили, пока модель думала: ответ бота устарел
            chat_logger.log_message(label, user_id,
                                    '(ответ бота отброшен: диалог взял менеджер)',
                                    is_bot=True, provider=provider, model=model)
            return None, None
        # Внешнему собеседнику источники не показываем (файлы базы — внутренние)
        if strip_sources:
            answer = _WIDGET_SOURCES_RE.sub('', answer or '').strip()
        if not answer:
            answer = 'Не нашёл ответа в базе знаний. Попробуйте переформулировать вопрос.'
        _saved(save_message(user_id, 'assistant', answer, device_id=scope), saved_ids)
        chat_logger.log_message(bot_label, user_id, answer, is_bot=True,
                                provider=provider, model=model)
        # Аналитика общая с владельцем: он видит, что спрашивают собеседники, и пробелы в базе
        save_query_analytics(user_id, question, answer)
        return answer, None
    except Exception as e:
        logger.exception(f"Ошибка ответа собеседнику ({label}): {e}")
        return None, 'Ассистент временно недоступен. Попробуйте ещё раз.'


def _widget_domain_ok(w, site_origin):
    """Мягкая проверка домена: пустой список = разрешено любое размещение.

    Поддерживаются точные хосты (shop.ru) и поддомены (*.shop.ru).
    """
    raw = (w.get('allowed_domains') or '').replace(',', '\n')
    allowed = [d.strip().lower() for d in raw.split('\n') if d.strip()]
    if not allowed:
        return True
    if not site_origin:
        return False
    from urllib.parse import urlparse
    host = (urlparse(str(site_origin)).hostname or '').lower()
    if not host:
        return False
    for d in allowed:
        d = d.replace('https://', '').replace('http://', '').strip('/').lstrip('*.')
        if d and (host == d or host.endswith('.' + d)):
            return True
    return False


def _widget_or_404(key):
    w = get_widget_by_key((key or '').strip())
    if not w or not w.get('active'):
        abort(404)
    return w


def _widget_scope(w, visitor):
    """device_id посетителя виджета: своя изолированная история чата."""
    return ('wid:%s:%s' % (w['id'], visitor))[:64]


def _widget_guard(data):
    """Общие проверки запроса от iframe виджета: (w, visitor, err_response)."""
    key = (data.get('key') or '').strip()
    w = get_widget_by_key(key)
    if not w or not w.get('active'):
        return None, None, (jsonify({'error': 'Виджет не найден.'}), 404)
    visitor = data.get('visitor_id') or ''
    if not re.fullmatch(r'[0-9a-zA-Z_-]{8,64}', visitor):
        return None, None, (jsonify({'error': 'Некорректный посетитель.'}), 400)
    if not _widget_domain_ok(w, data.get('site') or ''):
        return None, None, (jsonify({'error': 'Виджет не настроен для этого сайта.'}), 403)
    return w, visitor, None


# --- Публичные эндпоинты виджета (без логина; доступ = ключ виджета) ---

@app.route('/widget.js')
def widget_loader():
    """JS-загрузчик встраиваемого виджета (ставится на сайт клиента)."""
    try:
        with open(os.path.join(app.static_folder, 'widget.js'), 'r', encoding='utf-8') as f:
            body = f.read()
    except OSError:
        abort(404)
    resp = make_response(body)
    resp.headers['Content-Type'] = 'application/javascript; charset=utf-8'
    resp.headers['Cache-Control'] = 'public, max-age=3600'
    return resp


@app.route('/api/widget/meta')
def widget_meta():
    """Публичная карточка виджета для загрузчика: название и цвет бабла."""
    w = _widget_or_404(request.args.get('key'))
    return jsonify({'name': w['name'], 'color': w.get('theme_color') or '#667eea'})


@app.route('/widget/<key>')
def widget_page(key):
    """Страница чата внутри iframe виджета."""
    w = _widget_or_404(key)
    site = (request.args.get('o') or '')[:200]
    if not _widget_domain_ok(w, site):
        return make_response(
            render_template('widget_frame.html', error='Этот ассистент не настроен для данного сайта.'),
            403)
    # Своё приветствие виджета → общее приветствие владельца → авто из промта
    greeting = _greeting_for(w['user_id'], w.get('greeting'), 'гость')
    resp = make_response(render_template('widget_frame.html', w=w, key=w['key'], site=site, greeting=greeting))
    resp.headers['Cache-Control'] = 'no-store'
    return resp


@app.route('/api/widget/history')
def widget_history_api():
    """История чата конкретного посетителя виджета."""
    w, visitor, err = _widget_guard(request.args)
    if err:
        return err
    scope = _widget_scope(w, visitor)
    started = get_session_start(w['user_id'], scope)
    return jsonify({
        # Гость опрашивает ленту с after_id, чтобы получить ответ менеджера без перезагрузки
        'messages': _with_ts(get_widget_history(w['user_id'], scope,
                                               after_id=request.args.get('after_id', type=int))),
        'session_started_at': started.timestamp() if started else 0,
        'human': widget_conversation_mode(w['user_id'], w['id'], visitor) == 'human',
    })


_MANUAL_WAIT = 'Менеджер уже смотрит ваш вопрос — ответ придёт сюда же.'


def _widget_manual(w, visitor):
    """Бот в этом диалоге молчит: диалог ведёт человек или бот на паузе у виджета.

    Если включён авто-возврат (bot_idle_minutes), гость, написавший после долгой
    тишины, снова получает ответ бота: менеджер мог просто забыть вернуть диалог.
    """
    if w.get('bot_paused'):
        return True
    mode, idle = widget_conversation_state(w['user_id'], w['id'], visitor)
    if mode != 'human':
        return False
    minutes = int(w.get('bot_idle_minutes') or 0)
    if minutes > 0 and idle is not None and idle > minutes * 60:
        set_widget_dialog_mode(w['user_id'], w['id'], visitor, 'bot')
        return False
    return True


def _external_guest_waiting(user_id, scope, question, label, saved_ids=None):
    """Вопрос собеседника в ручном режиме: в ленту диалога, «непрочитано» и аналитика.

    Модель не вызывается и дневные лимиты не тратятся, но вопрос не теряется:
    владелец видит его в панели, аналитика запросов остаётся полной.
    """
    # Новый собеседник — письмо владельцу (в ручном режиме вопрос приходит сразу в панель)
    _notify_new_dialog(user_id, scope, question, label)
    _saved((add_dialog_message(user_id, scope, 'user', question, unread_delta=1) or {}).get('id'),
           saved_ids)
    chat_logger.log_message(label, user_id, question, is_bot=False)
    save_query_analytics(user_id, question, '')


def _widget_guest_waiting(w, visitor, question, saved_ids=None):
    """Вопрос гостя виджета в ручном режиме."""
    _external_guest_waiting(w['user_id'], _widget_scope(w, visitor), question,
                            "Виджет «%s»" % w.get('name', ''), saved_ids=saved_ids)


def _widget_ask_reply(payload, saved_ids):
    """Ответ гостю виджета + id последней записанной реплики.

    last_id — докуда лента уже показана гостю. Клиент рисует свой вопрос и ответ
    сразу, и опрос (`after_id`) без этой отметки вернул бы те же реплики второй
    раз: каждая пара «вопрос-ответ» дублировалась в ленте виджета.
    """
    ids = [int(i) for i in (saved_ids or []) if i]
    payload['last_id'] = max(ids) if ids else 0
    return jsonify(payload)


@app.route('/api/widget/ask', methods=['POST'])
def widget_ask():
    """Вопрос посетителя сайта через виджет (доступ по ключу, без логина)."""
    data = request.get_json(silent=True) or {}
    w, visitor, err = _widget_guard(data)
    if err:
        return err
    question = (data.get('question') or '').strip()[:2000]
    if not question:
        return jsonify({'error': 'Пустой вопрос'}), 400
    # 10 сообщений/мин на посетителя + дневной лимит на виджет (за каждым — платный LLM-вызов)
    if _rate_limited('wg:%s:%s' % (w['key'], visitor), limit=10, window=60):
        return jsonify({'error': 'Слишком много сообщений. Подождите минуту.'}), 429
    saved = []                     # id реплик этой просьбы — уходят гостю как last_id
    # Диалог ведёт человек: модель не зовём, дневной лимит не тратим
    if _widget_manual(w, visitor):
        _widget_guest_waiting(w, visitor, question, saved)
        return _widget_ask_reply({'answer': _MANUAL_WAIT, 'human': True}, saved)
    if not widget_consume(w['id']):
        return _widget_ask_reply({'answer': 'К сожалению, дневной лимит вопросов ассистенту исчерпан. Попробуйте завтра.'}, saved)
    if not rag_ready:
        return _widget_ask_reply({'answer': 'Ассистент ещё просыпается. Попробуйте через минуту...'}, saved)
    answer, err_msg = _visitor_answer(w['user_id'], question, _widget_scope(w, visitor),
                                      "Виджет «%s»" % w['name'], bot_label='Бот (виджет)',
                                      still_wanted=lambda: not _widget_manual(w, visitor),
                                      saved_ids=saved)
    if err_msg:
        logger.error(f"Виджет «{w['name']}»: {err_msg}")
        return _widget_ask_reply({'error': err_msg}, saved), 500
    if answer is None:
        # Диалог перехватили, пока модель думала — ответ бота не отдаём
        return _widget_ask_reply({'answer': _MANUAL_WAIT, 'human': True}, saved)
    return _widget_ask_reply({'answer': answer}, saved)


@app.route('/api/widget/new', methods=['POST'])
def widget_new_dialogue():
    """Посетитель виджета начинает новый диалог: контекст модели очищается, лента остаётся."""
    data = request.get_json(silent=True) or {}
    w, visitor, err = _widget_guard(data)
    if err:
        return err
    ok = start_new_chat_session(w['user_id'], _widget_scope(w, visitor))
    return jsonify({'success': bool(ok)})


@app.route('/api/widget/clear', methods=['POST'])
def widget_clear():
    """Посетитель очищает свою историю чата в виджете."""
    data = request.get_json(silent=True) or {}
    w, visitor, err = _widget_guard(data)
    if err:
        return err
    return jsonify({'success': bool(clear_widget_history(w['user_id'], _widget_scope(w, visitor)))})


# --- Кабинет виджетов (страница /widgets и API — нужен логин владельца) ---

@app.route('/widgets')
def widgets_page():
    if 'user_id' not in session:
        return redirect(url_for('login'))
    return render_template('widgets.html', username=session.get('username', ''))


@app.route('/inbox')
def inbox_page():
    """Диалоги гостей виджета (просмотр; ручные ответы — следующий шаг)."""
    if 'user_id' not in session:
        return redirect(url_for('login'))
    return render_template('inbox.html', username=session.get('username', ''))


def _widget_sanitize_fields(body):
    """Белый список полей + валидация (возвращает (fields, ошибка))."""
    out = {}
    if 'name' in body:
        name = str(body.get('name') or '').strip()[:100]
        if not name:
            return None, 'Название не может быть пустым'
        out['name'] = name
    if 'allowed_domains' in body:
        out['allowed_domains'] = str(body.get('allowed_domains') or '').strip().lower()[:500]
    if 'daily_limit' in body:
        try:
            limit = int(body.get('daily_limit'))
        except (TypeError, ValueError):
            return None, 'Дневной лимит — целое число'
        out['daily_limit'] = max(1, min(limit, 10000))
    if 'theme_color' in body:
        c = str(body.get('theme_color') or '').strip()
        if not _WIDGET_HEX_RE.fullmatch(c):
            return None, 'Цвет должен быть в формате #RRGGBB'
        out['theme_color'] = c
    if 'active' in body:
        out['active'] = bool(body.get('active'))
    if 'bot_paused' in body:
        # Пауза бота: гости пишут как обычно, отвечает человек из панели «Диалоги»
        out['bot_paused'] = bool(body.get('bot_paused'))
    if 'bot_idle_minutes' in body:
        try:
            idle = int(body.get('bot_idle_minutes'))
        except (TypeError, ValueError):
            return None, 'Авто-возврат бота — целое число минут'
        out['bot_idle_minutes'] = max(0, min(idle, 1440))   # 0 = диалог остаётся у человека
    if 'greeting' in body:
        # Приветствие: показывается посетителю при старте бота. Пустая строка —
        # вернуться к авто-приветствию из роли в промте.
        greeting = str(body.get('greeting') or '').strip()
        if len(greeting) > 1000:
            return None, 'Приветствие — не длиннее 1000 символов'
        out['greeting'] = greeting
    return out, None


@app.route('/api/widgets')
def widgets_list():
    if 'user_id' not in session:
        return jsonify({'error': 'Необходима авторизация'}), 401
    return jsonify({'widgets': list_user_widgets(session['user_id'])})


@app.route('/api/inbox/notify')
def inbox_notify_state():
    """Адреса оповещений о новых диалогах + готовность почты платформы."""
    if 'user_id' not in session:
        return jsonify({'error': 'Необходима авторизация'}), 401
    raw = get_notify_email(session['user_id'])
    emails, _ = _parse_notify_emails(raw)
    return jsonify({'email': raw, 'emails': emails or [], 'mail_ready': mailer.mail_ready(),
                    'mail_from': mailer.mail_settings()['mail_from']})


@app.route('/api/inbox/notify', methods=['POST'])
def inbox_notify_save():
    """Сохранение адресов оповещений (пусто = выключить письма)."""
    if 'user_id' not in session:
        return jsonify({'error': 'Необходима авторизация'}), 401
    data = request.get_json(silent=True) or {}
    emails, err = _parse_notify_emails(data.get('email'))
    if err:
        return jsonify({'error': err}), 400
    if not set_notify_email(session['user_id'], data.get('email') or ''):
        return jsonify({'error': 'Не удалось сохранить адреса'}), 500
    if emails:
        logger.info(f"📧 Пользователь {session.get('username')} включил оповещения о диалогах "
                    f"({len(emails)} адрес(а))")
    return jsonify({'success': True, 'emails': emails})


@app.route('/api/inbox/notify/test', methods=['POST'])
def inbox_notify_test():
    """Пробное письмо: проверяем адрес и настройки почты до первого гостя.

    Адрес можно прислать в теле запроса — тогда его не нужно сохранять заранее.
    """
    if 'user_id' not in session:
        return jsonify({'error': 'Необходима авторизация'}), 401
    data = request.get_json(silent=True) or {}
    raw = data.get('email') if data.get('email') is not None else get_notify_email(session['user_id'])
    emails, err = _parse_notify_emails(raw)
    if err:
        return jsonify({'error': err}), 400
    if not emails:
        return jsonify({'error': 'Укажите адрес — иначе письмо некуда отправлять'}), 400
    ok, error = mailer.send_dialog_mail(
        [{'source': 'Проверка оповещений', 'time': datetime.now().strftime('%d.%m.%Y %H:%M'),
          'question': 'Это тестовое письмо из панели «Диалоги». Если вы его видите — оповещения '
                      'о новых диалогах будут приходить на этот адрес.'}], emails)
    if not ok:
        logger.warning(f"📧 Пробное письмо не ушло (пользователь {session.get('user_id')}): {error}")
        return jsonify({'success': False, 'error': error}), 502
    return jsonify({'success': True})


@app.route('/api/widgets/<int:widget_id>/inbox')
def widget_inbox(widget_id):
    """Диалоги гостей виджета для панели оператора (только свои виджеты)."""
    if 'user_id' not in session:
        return jsonify({'error': 'Необходима авторизация'}), 401
    w = get_widget(session['user_id'], widget_id)
    if not w:
        return jsonify({'error': 'Виджет не найден'}), 404
    # Диалог мог появиться после последнего общего бэкфилла (реестр до ветки human
    # в /api/widget/ask пополняется только здесь) — досыпаем именно этот виджет.
    sync_conversations('wid', 'wid:%d:%%' % widget_id)
    dialogs = list_widget_conversations(session['user_id'], widget_id)
    return jsonify({'widget': {'id': w['id'], 'name': w['name']},
                    'dialogs': dialogs,
                    'unread_total': sum(d['unread'] for d in dialogs)})


_VISITOR_RE = re.compile(r'[0-9a-zA-Z_-]{8,64}')
# Собеседник в мессенджере: id MAX короче гостевого visitor, поэтому порог 4
_PEER_RE = re.compile(r'[0-9a-zA-Z_-]{4,64}')


def _dialog_state(data):
    """Состояние диалога из ответа get_widget_dialog — без списка сообщений."""
    return {k: data[k] for k in ('visitor', 'code', 'mode', 'unread',
                                 'operator_user_id', 'total')}


def _owned_widget_visitor(widget_id):
    """Виджет владельца + visitor из тела запроса: (widget, visitor, err_response)."""
    if 'user_id' not in session:
        return None, None, (jsonify({'error': 'Необходима авторизация'}), 401)
    w = get_widget(session['user_id'], widget_id)
    if not w:
        return None, None, (jsonify({'error': 'Виджет не найден'}), 404)
    body = request.get_json(silent=True) or {}
    visitor = (body.get('visitor') or request.args.get('visitor') or '').strip()
    if not _VISITOR_RE.fullmatch(visitor):
        return None, None, (jsonify({'error': 'Некорректный посетитель.'}), 400)
    return w, visitor, None


@app.route('/api/widgets/<int:widget_id>/reply', methods=['POST'])
def widget_reply(widget_id):
    """Ответ менеджера гостю: реплика в ленту диалога ролью operator.

    Ответ человека сам переводит диалог в режим human — иначе бот ответил бы
    поверх менеджера.
    """
    w, visitor, err = _owned_widget_visitor(widget_id)
    if err:
        return err
    body = request.get_json(silent=True) or {}
    text = (body.get('text') or body.get('message') or '').strip()
    if not text:
        return jsonify({'error': 'Пустой ответ'}), 400
    if len(text) > 4000:
        return jsonify({'error': 'Слишком длинный ответ (максимум 4000 символов)'}), 400
    sync_conversations('wid', 'wid:%d:%%' % widget_id)   # гость мог написать после бэкфилла
    data = get_widget_dialog(session['user_id'], widget_id, visitor, limit=1)
    if data is None:
        return jsonify({'error': 'Не удалось прочитать диалог'}), 500
    if not data.get('total'):
        return jsonify({'error': 'Диалог не найден'}), 404
    set_widget_dialog_mode(session['user_id'], widget_id, visitor, 'human',
                           operator_user_id=session['user_id'])
    saved = add_widget_dialog_message(session['user_id'], widget_id, visitor, 'operator', text)
    if not saved:
        return jsonify({'error': 'Не удалось отправить ответ'}), 500
    return jsonify({'success': True, 'message': saved,
                    'dialog': _dialog_state(
                        get_widget_dialog(session['user_id'], widget_id, visitor, limit=1) or {})})


@app.route('/api/widgets/<int:widget_id>/takeover', methods=['POST'])
def widget_takeover(widget_id):
    """Взять диалог на себя — бот в нём замолкает (ветка human — кусок B3)."""
    w, visitor, err = _owned_widget_visitor(widget_id)
    if err:
        return err
    sync_conversations('wid', 'wid:%d:%%' % widget_id)   # гость мог писать после бэкфилла
    ok = set_widget_dialog_mode(session['user_id'], widget_id, visitor, 'human',
                                operator_user_id=session['user_id'])
    if ok is None:
        return jsonify({'error': 'Не удалось переключить режим'}), 500
    if not ok:
        return jsonify({'error': 'Диалог не найден'}), 404
    return jsonify({'success': True, 'dialog': _dialog_state(
        get_widget_dialog(session['user_id'], widget_id, visitor, limit=1) or {})})


@app.route('/api/widgets/<int:widget_id>/release', methods=['POST'])
def widget_release(widget_id):
    """Вернуть диалог боту — он снова отвечает гостю."""
    w, visitor, err = _owned_widget_visitor(widget_id)
    if err:
        return err
    ok = set_widget_dialog_mode(session['user_id'], widget_id, visitor, 'bot')
    if ok is None:
        return jsonify({'error': 'Не удалось переключить режим'}), 500
    if not ok:
        return jsonify({'error': 'Диалог не найден'}), 404
    return jsonify({'success': True, 'dialog': _dialog_state(
        get_widget_dialog(session['user_id'], widget_id, visitor, limit=1) or {})})


@app.route('/api/widgets/<int:widget_id>/dialog')
def widget_dialog(widget_id):
    """Транскрипт одного диалога виджета для панели (владельцу, догрузка after_id)."""
    if 'user_id' not in session:
        return jsonify({'error': 'Необходима авторизация'}), 401
    w = get_widget(session['user_id'], widget_id)
    if not w:
        return jsonify({'error': 'Виджет не найден'}), 404
    visitor = (request.args.get('visitor') or '').strip()
    if not _VISITOR_RE.fullmatch(visitor):
        return jsonify({'error': 'Некорректный посетитель.'}), 400
    data = get_widget_dialog(session['user_id'], widget_id, visitor,
                             after_id=request.args.get('after_id', type=int),
                             limit=request.args.get('limit', type=int) or 50)
    if data is None:
        return jsonify({'error': 'Не удалось прочитать диалог'}), 500
    dialog = _dialog_state(data)
    return jsonify({'dialog': dialog,
                    'messages': _with_ts(data['messages']),
                    'has_more': data['has_more']})


def _owned_max_channel():
    """(канал MAX владельца, ответ-ошибка) для роутов панели оператора."""
    if 'user_id' not in session:
        return None, (jsonify({'error': 'Необходима авторизация'}), 401)
    ch = get_max_channel(session['user_id'])
    if not ch:
        return None, (jsonify({'error': 'MAX-бот не подключён'}), 404)
    return ch, None


def _max_channel_info(ch):
    """Карточка канала для панели: без токена и секрета вебхука."""
    return {'id': ch.get('id'), 'bot_name': ch.get('bot_name') or '',
            'bot_username': ch.get('bot_username') or '',
            'active': bool(ch.get('active')), 'mode': ch.get('mode') or 'webhook',
            'greeting': ch.get('greeting') or '',
            'today_hits': int(ch.get('today_hits') or 0),
            'daily_limit': int(ch.get('daily_limit') or 0)}


@app.route('/api/max/inbox')
def max_inbox():
    """Диалоги собеседников MAX для панели оператора."""
    ch, err = _owned_max_channel()
    if err:
        return err
    sync_conversations('max', 'max:%s:%%' % ch['id'])
    dialogs = list_max_conversations(ch['user_id'], ch['id'])
    return jsonify({'channel': _max_channel_info(ch), 'dialogs': dialogs,
                    'unread_total': sum(int(d.get('unread') or 0) for d in dialogs)})


@app.route('/api/max/dialog')
def max_dialog():
    """Транскрипт диалога в MAX (владельцу, догрузка по after_id)."""
    ch, err = _owned_max_channel()
    if err:
        return err
    peer = (request.args.get('visitor') or '').strip()
    if not _PEER_RE.fullmatch(peer):
        return jsonify({'error': 'Некорректный собеседник.'}), 400
    data = get_max_dialog(ch['user_id'], ch['id'], peer,
                          after_id=request.args.get('after_id', type=int),
                          limit=request.args.get('limit', type=int) or 50)
    if data is None:
        return jsonify({'error': 'Не удалось прочитать диалог'}), 500
    return jsonify({'dialog': _dialog_state(data), 'messages': _with_ts(data['messages']),
                    'has_more': data['has_more']})


@app.route('/api/max/reply', methods=['POST'])
def max_reply():
    """Ответ менеджера собеседнику в MAX: доставка через бота + запись в ленту.

    Сначала доставка, потом запись: если MAX не принял сообщение, в ленте не
    появится ответ, которого собеседник не видел.
    """
    ch, err = _owned_max_channel()
    if err:
        return err
    body = request.get_json(silent=True) or {}
    peer = str(body.get('visitor') or '').strip()
    if not _PEER_RE.fullmatch(peer):
        return jsonify({'error': 'Некорректный собеседник.'}), 400
    text = (body.get('text') or body.get('message') or '').strip()
    if not text:
        return jsonify({'error': 'Пустой ответ'}), 400
    if len(text) > 4000:
        return jsonify({'error': 'Слишком длинный ответ'}), 400
    scope = _max_scope(ch['id'], peer)
    sync_conversations('max', 'max:%s:%%' % ch['id'])
    data = get_max_dialog(ch['user_id'], ch['id'], peer, limit=1)
    if not data or not data['total']:
        return jsonify({'error': 'Диалог не найден'}), 404
    if not _max_send(ch, text, peer):
        return jsonify({'error': 'MAX не принял сообщение — ответ не отправлен'}), 502
    msg = add_dialog_message(ch['user_id'], scope, 'operator', text)
    if msg is None:
        return jsonify({'error': 'Ответ доставлен, но не сохранился в ленте'}), 500
    scope_dialog_mode_set(ch['user_id'], scope, 'human', ch['user_id'])
    fresh = get_max_dialog(ch['user_id'], ch['id'], peer, limit=1)
    return jsonify({'success': True, 'message': msg,
                    'dialog': _dialog_state(fresh) if fresh else {}})


def _max_dialog_action(peer, mode):
    """Переключить режим диалога MAX (общее для takeover/release)."""
    ch, err = _owned_max_channel()
    if err:
        return err
    if not _PEER_RE.fullmatch(peer or ''):
        return jsonify({'error': 'Некорректный собеседник.'}), 400
    scope = _max_scope(ch['id'], peer)
    sync_conversations('max', 'max:%s:%%' % ch['id'])
    data = get_max_dialog(ch['user_id'], ch['id'], peer, limit=1)
    if not data or not data['total']:
        return jsonify({'error': 'Диалог не найден'}), 404
    ok = scope_dialog_mode_set(ch['user_id'], scope, mode,
                               ch['user_id'] if mode == 'human' else None)
    if ok is None:
        return jsonify({'error': 'Не удалось переключить режим'}), 500
    if not ok:
        return jsonify({'error': 'Диалог не найден'}), 404
    fresh = get_max_dialog(ch['user_id'], ch['id'], peer, limit=1)
    return jsonify({'success': True, 'dialog': _dialog_state(fresh) if fresh else {}})


@app.route('/api/max/takeover', methods=['POST'])
def max_takeover():
    """Взять диалог в MAX на себя: бот в нём замолчит."""
    body = request.get_json(silent=True) or {}
    return _max_dialog_action(str(body.get('visitor') or '').strip(), 'human')


@app.route('/api/max/release', methods=['POST'])
def max_release():
    """Вернуть диалог в MAX боту."""
    body = request.get_json(silent=True) or {}
    return _max_dialog_action(str(body.get('visitor') or '').strip(), 'bot')


@app.route('/api/widgets/create', methods=['POST'])
def widgets_create():
    if 'user_id' not in session:
        return jsonify({'error': 'Необходима авторизация'}), 401
    body = request.get_json(silent=True) or {}
    fields, err = _widget_sanitize_fields({'name': body.get('name', ''),
                                          'allowed_domains': body.get('allowed_domains', ''),
                                          'daily_limit': body.get('daily_limit', 200),
                                          'theme_color': body.get('theme_color', '#667eea')})
    if err:
        return jsonify({'error': err}), 400
    ok, w = create_widget(session['user_id'], fields['name'],
                          allowed_domains=fields['allowed_domains'],
                          daily_limit=fields['daily_limit'],
                          theme_color=fields['theme_color'])
    if not ok:
        return jsonify({'error': 'Не удалось создать виджет'}), 500
    return jsonify({'widget': w})


@app.route('/api/widgets/<int:widget_id>', methods=['POST'])
def widgets_update(widget_id):
    if 'user_id' not in session:
        return jsonify({'error': 'Необходима авторизация'}), 401
    body = request.get_json(silent=True) or {}
    fields, err = _widget_sanitize_fields(body)
    if err:
        return jsonify({'error': err}), 400
    if not fields:
        return jsonify({'error': 'Нет изменений'}), 400
    if not update_widget(session['user_id'], widget_id, fields):
        return jsonify({'error': 'Виджет не найден или ошибка сохранения'}), 404
    return jsonify({'success': True})


@app.route('/api/widgets/delete/<int:widget_id>', methods=['POST'])
def widgets_delete(widget_id):
    if 'user_id' not in session:
        return jsonify({'error': 'Необходима авторизация'}), 401
    if not delete_widget(session['user_id'], widget_id):
        return jsonify({'error': 'Виджет не найден'}), 404
    return jsonify({'success': True})



# ============================================================
# Канал MAX: тот же ассистент в мессенджере MAX (max.ru)
# ============================================================
# Личный бот пользователя: токен владелец вводит сам в кабинете (🤖 MAX-бот),
# хранится он в PG (таблица max_channels), а не в файлах проекта.
# События приходят вебхуком POST /max/hook/<hook_key> с секретом в заголовке
# X-Max-Bot-Api-Secret. MAX ждёт ответ 200 в течение 30 секунд и повторяет
# доставку до 10 раз — поэтому обработчик лишь ставит задачу в очередь, считает
# её воркер, а повторные события отсекает дедупликация (max_bot.is_duplicate).
# Переписка каждого собеседника — своя область chat_history:
# device_id='max:<channel_id>:<max_user_id>'; источники файлов наружу не отдаём.
# Если MAX не принял вебхук (нет публичного HTTPS), канал переходит на long
# polling GET /updates — запасной транспорт, документация MAX его для прода не
# рекомендует, поэтому он включается только как резерв.

_max_queue = None
_max_polling = None


def _norm_command(text):
    """Нормализация текстовой команды собеседника («Новый диалог!» → 'новый диалог')."""
    return ' '.join((text or '').strip().lower().rstrip('!.,').split())


# === Оповещения о новых диалогах на e-mail (панель «Диалоги») ===
#
# Адрес (до трёх через запятую) владелец вводит в панели; письмо уходит, когда в
# ленте собеседника появляется первая реплика — то есть пришёл новый гость виджета
# или новый человек в MAX. Дальше разговор писем не шлёт. Отправка — в фоновом
# потоке: SMTP не должен задерживать ответ собеседнику. Частоту ограничиваем
# (NOTIFY_INTERVAL), иначе череда посетителей завалила бы почту.

NOTIFY_INTERVAL = 300          # секунд между письмами одному владельцу (антиспам)
NOTIFY_MAX_ADDRS = 3           # сколько адресов принимаем в панели
_NOTIFY_LAST = {}              # user_id -> время последнего письма (в памяти процесса)


def _parse_notify_emails(raw):
    """Разобрать строку адресов из панели: запятая или точка с запятой, максимум три.

    Возвращает (список адресов, текст ошибки).
    """
    parts = [p.strip() for p in re.split(r'[,;]', str(raw or '')) if p.strip()]
    if len(parts) > NOTIFY_MAX_ADDRS:
        return None, 'Не больше %d адресов — лишние уберите' % NOTIFY_MAX_ADDRS
    for address in parts:
        if not _LEAD_EMAIL_RE.match(address) or len(address) > 120:
            return None, 'Адрес «%s» выглядит некорректно' % address[:60]
    return parts, None


def _run_async(func, *args):
    """Выполнить в фоне (в тестах подменяется на прямой вызов: так проверки детерминированы)."""
    thread = threading.Thread(target=func, args=args, daemon=True)
    thread.start()
    return thread


def _mail_dialog_notice(user_id, source, question):
    """Синхронная отправка письма о новом диалоге (зовётся из фонового потока)."""
    try:
        recipients, err = _parse_notify_emails(get_notify_email(user_id))
        if err or not recipients:
            return
        ok, error = mailer.send_dialog_mail(
            [{'source': source, 'question': (question or '')[:1500],
              'time': datetime.now().strftime('%d.%m.%Y %H:%M')}], recipients)
        if not ok:
            logger.warning(f"📧 Оповещение о диалоге не ушло (пользователь {user_id}): {error}")
    except Exception as e:
        logger.error(f"📧 Сбой оповещения о диалоге: {e}")


def _notify_new_dialog(user_id, scope, question, source):
    """Письмо владельцу о новом собеседнике. Возвращает True, если письмо поставлено в отправку.

    Проверки: у собеседника ещё нет реплик (иначе это продолжение разговора),
    адрес задан и не битый, и с прошлого письма прошло не меньше NOTIFY_INTERVAL.
    """
    try:
        if scope_has_history(user_id, scope):
            return False
        recipients, err = _parse_notify_emails(get_notify_email(user_id))
        if err or not recipients:
            return False
        now = time.time()
        if now - _NOTIFY_LAST.get(user_id, 0) < NOTIFY_INTERVAL:
            logger.info(f"📧 Оповещение для пользователя {user_id} пропущено: не чаще одного "
                        f"письма в {NOTIFY_INTERVAL // 60} мин")
            return False
        _NOTIFY_LAST[user_id] = now
        _run_async(_mail_dialog_notice, user_id, source, question)
        return True
    except Exception as e:
        logger.error(f"📧 Сбой подготовки оповещения: {e}")
        return False


def _greeting_for(user_id, custom, who):
    """Приветствие канала, три уровня: свой текст канала → общее приветствие
    пользователя (одно на все виджеты и ботов) → сборка из роли в промте."""
    text = (custom or '').strip()
    if text:
        return text
    common = (get_user_greeting(user_id) or '').strip()
    if common:
        return common
    return build_greeting(get_user_prompt(user_id), who)


def _preview_greeting(user_id, username):
    """Приветствие тестового чата кабинета — то же, что увидит собеседник.

    У кабинета нет своего канала, поэтому берём приветствие первого (старшего по id)
    виджета владельца, у которого оно задано; если ни у одного не задано — берём
    приветствие MAX-бота; если и его нет — собираем из роли в промте (как раньше).
    """
    widgets = sorted(list_user_widgets(user_id) or [], key=lambda w: w.get('id') or 0)
    for w in widgets:
        if (w.get('greeting') or '').strip():
            return w['greeting'].strip()
    channel = get_max_channel(user_id)
    if channel and (channel.get('greeting') or '').strip():
        return channel['greeting'].strip()
    # Ни своего у каналов, ни общего — авто из роли в промте
    return _greeting_for(user_id, '', username)


def _max_scope(channel_id, max_user_id):
    """Область истории собеседника в MAX: у каждого пользователя своя лента."""
    return ('max:%s:%s' % (channel_id, max_user_id))[:64]


def _public_base_url():
    """Публичный адрес сервиса. Внутренний запрос от Caddy идёт по http,
    поэтому схему берём из X-Forwarded-Proto (иначе считаем https)."""
    proto = (request.headers.get('X-Forwarded-Proto') or 'https').split(',')[0].strip() or 'https'
    host = request.headers.get('X-Forwarded-Host') or request.host
    return '%s://%s' % (proto, host)


def _max_hook_url(channel):
    return _public_base_url() + '/max/hook/' + (channel.get('hook_key') or '')


def _max_send(channel, text, max_user_id):
    """Отправить ответ собеседнику в MAX (длинный текст режется на части)."""
    ok, err = max_bot.send_text(channel.get('token') or '', text, user_id=max_user_id)
    if not ok:
        logger.warning(f"MAX: сообщение не доставлено (канал #{channel.get('id')}): {err}")
    return ok


def _max_handle_update(channel, update):
    """Обработка события MAX (в воркере): вопрос собеседника → ответ из базы знаний."""
    utype = (update.get('update_type') or '').strip()
    message = update.get('message') or {}
    sender = (message.get('sender') or {}).get('user_id')
    text = ((message.get('body') or {}).get('text') or '').strip()
    if not sender:
        return
    if utype == 'bot_started':
        # Своё приветствие канала → общее приветствие владельца → авто из промта
        _max_send(channel, _greeting_for(channel['user_id'], channel.get('greeting'), 'гость'), sender)
        return
    if utype != 'message_created' or not text:
        return
    # Команда «новый диалог»: контекст модели очищается, ответа от LLM не требуется
    if _norm_command(text) in ('/new', '/новый', '/начать', 'новый диалог', 'начать заново'):
        start_new_chat_session(channel['user_id'], _max_scope(channel['id'], sender))
        # Новый диалог начинается так же, как первый: бот здоровается настроенным
        # приветствием. Заодно это единственный способ проверить текст в уже
        # существующем диалоге — событие «бот запущен» MAX второй раз не шлёт.
        _max_send(channel, _greeting_for(channel['user_id'], channel.get('greeting'), 'гость'), sender)
        return
    # 10 сообщений/мин на собеседника (каждый ответ — платный вызов LLM)
    if _rate_limited('mx:%s:%s' % (channel['id'], sender), limit=10, window=60):
        logger.info(f"MAX: слишком часто пишет пользователь {sender} (канал #{channel['id']})")
        return
    # Диалог ведёт человек: бот молчит, вопрос уходит владельцу в панель
    if scope_conversation_mode(channel['user_id'], _max_scope(channel['id'], sender)) == 'human':
        _external_guest_waiting(channel['user_id'], _max_scope(channel['id'], sender), text[:2000],
                                "MAX «%s»" % (channel.get('bot_name') or 'бот'))
        _max_send(channel, _MANUAL_WAIT, sender)
        return
    if not max_consume(channel['id']):
        _max_send(channel, 'К сожалению, дневной лимит ответов ассистента исчерпан. Попробуйте завтра.', sender)
        return
    if not rag_ready:
        _max_send(channel, 'Ассистент ещё просыпается. Попробуйте через минуту...', sender)
        return
    answer, err = _visitor_answer(channel['user_id'], text[:2000], _max_scope(channel['id'], sender),
                                  "MAX «%s»" % (channel.get('bot_name') or 'бот'),
                                  bot_label='Бот (MAX)')
    _max_send(channel, answer or err or 'Не получилось ответить. Попробуйте ещё раз.', sender)


@app.route('/max/hook/<hook_key>', methods=['GET', 'POST'])
def max_webhook(hook_key):
    """Вебхук MAX: принимаем событие, сразу отвечаем 200, обрабатываем в фоне.

    GET поддерживается не для событий: MAX проверяет адрес подписки запросом
    без тела (в логах видно такие проверки), поэтому отвечаем коротким 200.
    """
    channel = get_max_channel_by_hook((hook_key or '').strip())
    if not channel:
        abort(404)
    if not channel.get('active'):
        # Бот выключен владельцем: событие не обрабатываем, но отвечаем 200 —
        # иначе MAX будет повторять доставку до 10 раз (до 8 часов) без пользы.
        logger.info(f"MAX: событие проигнорировано, бот выключен (канал #{channel.get('id')})")
        return jsonify({'ok': True, 'skipped': 'bot_disabled'})
    if request.method == 'GET':
        return jsonify({'ok': True, 'bot': channel.get('bot_username') or ''})
    secret = request.headers.get('X-Max-Bot-Api-Secret', '')
    if not channel.get('hook_secret') or secret != channel['hook_secret']:
        logger.warning(f"MAX: вебхук с неверным секретом отклонён (канал #{channel.get('id')})")
        abort(403)
    update = request.get_json(silent=True) or {}
    if _max_queue is not None:
        _max_queue.put(channel, update)
    return jsonify({'ok': True})


def _max_supervisor():
    """Раз в минуту: держим long polling только у каналов с запасным транспортом."""
    time.sleep(20)
    while True:
        try:
            if _max_polling is not None:
                for channel in list_active_max_channels():
                    if (channel.get('mode') or 'webhook') == 'polling':
                        _max_polling.ensure(channel)
        except Exception as e:
            logger.error(f"MAX: ошибка супервизора каналов: {e}")
        time.sleep(60)


def _max_status(channel):
    """Состояние канала для кабинета (полный токен отдаёт отдельный эндпоинт)."""
    if not channel:
        return {'connected': False}
    token = channel.get('token') or ''
    return {
        'connected': True,
        'bot_name': channel.get('bot_name') or '',
        'bot_username': channel.get('bot_username') or '',
        'bot_user_id': channel.get('bot_user_id'),
        'mode': channel.get('mode') or 'webhook',
        'active': bool(channel.get('active')),
        'daily_limit': channel.get('daily_limit') or 0,
        'greeting': channel.get('greeting') or '',
        'today_hits': channel.get('today_hits') or 0,
        'total_requests': channel.get('total_requests') or 0,
        'last_used_at': str(channel.get('last_used_at') or ''),
        'token_masked': (token[:6] + chr(8230) + token[-4:]) if len(token) > 12 else chr(8230),
        'hook_url': _max_hook_url(channel),
        'bot_url': ('https://max.ru/' + channel['bot_username']) if channel.get('bot_username') else '',
    }


@app.route('/api/max')
def max_status_api():
    """Состояние подключения MAX для кабинета."""
    if 'user_id' not in session:
        return jsonify({'error': 'Необходима авторизация'}), 401
    return jsonify(_max_status(get_max_channel(session['user_id'])))


@app.route('/api/max/token')
def max_token_api():
    """Полный токен своего бота — по явному запросу кабинета (кнопка «показать»)."""
    if 'user_id' not in session:
        return jsonify({'error': 'Необходима авторизация'}), 401
    channel = get_max_channel(session['user_id'])
    if not channel:
        return jsonify({'error': 'Бот не подключён'}), 404
    return jsonify({'token': channel.get('token') or ''})


@app.route('/api/max/connect', methods=['POST'])
def max_connect():
    """Подключение личного MAX-бота: проверка токена, подписка на вебхук, сохранение."""
    if 'user_id' not in session:
        return jsonify({'error': 'Необходима авторизация'}), 401
    user_id = session['user_id']
    body = request.get_json(silent=True) or {}
    channel = get_max_channel(user_id)
    token = (body.get('token') or '').strip()
    if not token and channel:
        token = channel.get('token') or ''      # пустое поле = оставляем текущий токен
    if not token:
        return jsonify({'error': 'Вставьте токен бота: MAX для партнёров → Чат-боты → ⋮ → Настройки'}), 400
    ok, me = max_bot.get_me(token)
    if not ok:
        return jsonify({'error': 'MAX не принял токен: %s' % (me.get('error') or 'неизвестная ошибка')}), 400
    hook_key = (channel or {}).get('hook_key') or secrets.token_urlsafe(16)
    hook_secret = (channel or {}).get('hook_secret') or secrets.token_urlsafe(24)
    limit = (channel or {}).get('daily_limit') or 200
    ok_save, saved = save_max_channel(user_id, token, me.get('user_id'), me.get('name') or '',
                                      me.get('username') or '', hook_key, hook_secret, limit)
    if not ok_save or not saved:
        return jsonify({'error': 'Не удалось сохранить подключение'}), 500
    hook_url = _public_base_url() + '/max/hook/' + hook_key
    ok_hook, sub = max_bot.subscribe(token, hook_url, hook_secret)
    update_max_channel(user_id, {'mode': 'webhook' if ok_hook else 'polling', 'active': True})
    if _max_polling is not None:
        if ok_hook:
            _max_polling.stop(saved['id'])
        else:
            _max_polling.ensure(dict(saved, mode='polling'))
    result = _max_status(get_max_channel(user_id))
    if ok_hook:
        result['message'] = 'Бот подключён: %s (@%s)' % (result['bot_name'], result['bot_username'])
    else:
        result['warning'] = ('MAX не принял вебхук (%s) — включён режим опроса (long polling). '
                             'Для вебхука нужен публичный HTTPS-адрес на порту 443.'
                             % (sub.get('error') or 'ошибка подписки'))
    return jsonify(result)


def _max_sanitize_fields(body):
    """Белый список полей канала из кабинета."""
    out = {}
    if 'daily_limit' in body:
        try:
            out['daily_limit'] = max(1, min(int(body.get('daily_limit')), 10000))
        except (TypeError, ValueError):
            return None, 'Дневной лимит — целое число'
    if 'active' in body:
        out['active'] = bool(body.get('active'))
    if 'greeting' in body:
        # Приветствие бота: уходит собеседнику при старте бота в MAX
        greeting = str(body.get('greeting') or '').strip()
        if len(greeting) > 1000:
            return None, 'Приветствие — не длиннее 1000 символов'
        out['greeting'] = greeting
    return out, None


@app.route('/api/max/update', methods=['POST'])
def max_update():
    """Настройки канала: дневной лимит и включение бота."""
    if 'user_id' not in session:
        return jsonify({'error': 'Необходима авторизация'}), 401
    body = request.get_json(silent=True) or {}
    fields, err = _max_sanitize_fields(body)
    if err:
        return jsonify({'error': err}), 400
    if not fields:
        return jsonify({'error': 'Нет изменений'}), 400
    if not update_max_channel(session['user_id'], fields):
        return jsonify({'error': 'Бот не подключён'}), 404
    return jsonify({'success': True})


@app.route('/api/max/disconnect', methods=['POST'])
def max_disconnect():
    """Отключение: снимаем подписку MAX и удаляем подключение."""
    if 'user_id' not in session:
        return jsonify({'error': 'Необходима авторизация'}), 401
    channel = get_max_channel(session['user_id'])
    if not channel:
        return jsonify({'error': 'Бот не подключён'}), 404
    try:
        max_bot.unsubscribe(channel.get('token') or '', _max_hook_url(channel))
    except Exception as e:
        logger.warning(f"MAX: не удалось снять подписку: {e}")
    if _max_polling is not None:
        _max_polling.stop(channel['id'])
    delete_max_channel(session['user_id'])
    return jsonify({'success': True})


def create_app():
    """Создание Flask приложения"""
    # Инициализируем БД аутентификации
    init_auth()

    # Канал MAX: очередь ответов (вебхук только принимает события) + резервный опрос
    global _max_queue, _max_polling
    _max_queue = max_bot.UpdateQueue(_max_handle_update)
    _max_queue.start()
    _max_polling = max_bot.PollingManager(_max_handle_update)
    threading.Thread(target=_max_supervisor, daemon=True).start()

    # Запускаем инициализацию RAG-системы в отдельном потоке
    init_thread = threading.Thread(target=initialize_rag_system, daemon=True)
    init_thread.start()

    return app
