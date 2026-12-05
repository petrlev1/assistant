# auth_db.py - Модуль аутентификации пользователей через PostgreSQL
import psycopg2
import psycopg2.extras
from werkzeug.security import generate_password_hash, check_password_hash
import logging
import json
import re
import os
import secrets

logger = logging.getLogger(__name__)

# Параметры подключения к PostgreSQL. Пароль и отличия платформ НЕ хранятся в коде
# (чтобы не попадать в git), а берутся из db_config.json (gitignored) или переменных
# окружения. Несекретные значения по умолчанию оставлены здесь для удобства.
_DB_DEFAULTS = {
    "host": "localhost",
    "port": 5432,
    "dbname": "rag_system",
    "user": "postgres",
    "password": "",
}

# Файл с параметрами подключения к БД (gitignored; содержит ТОЛЬКО db_* —
# все остальные настройки хранятся в таблице app_settings).
_DB_CONFIG_FILE = "db_config.json"

# Устаревший файл настроек: используется ТОЛЬКО для одноразовой миграции
# (см. _ensure_db_config_file / init_app_settings) — приложение его не читает.
_LEGACY_SETTINGS_FILE = "rag_settings.json"

# Ключи db_config.json -> параметры psycopg2
_DB_SETTINGS_KEYS = {
    "db_host": "host",
    "db_port": "port",
    "db_name": "dbname",
    "db_user": "user",
    "db_password": "password",
}

# Переменные окружения -> параметры psycopg2 (приоритет над файлом)
_DB_ENV_KEYS = {
    "PGHOST": "host",
    "PGPORT": "port",
    "PGDATABASE": "dbname",
    "PGUSER": "user",
    "PGPASSWORD": "password",
}


def _load_legacy_settings():
    """Чтение устаревшего rag_settings.json (только для одноразовой миграции)."""
    try:
        with open(_LEGACY_SETTINGS_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def _ensure_db_config_file():
    """Одноразовая миграция: если db_config.json отсутствует, а в устаревшем
    rag_settings.json есть db_* — создать db_config.json из них (бесшовный переход
    на сервере после git pull; локально файл уже создан)."""
    if os.path.exists(_DB_CONFIG_FILE):
        return
    legacy = _load_legacy_settings()
    db_cfg = {skey: v for skey, v in legacy.items() if skey in _DB_SETTINGS_KEYS and v not in (None, "")}
    if not db_cfg:
        return
    try:
        tmp = _DB_CONFIG_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(db_cfg, f, indent=4, ensure_ascii=False)
        os.replace(tmp, _DB_CONFIG_FILE)
        logger.warning("⚠️ db_config.json создан из устаревшего rag_settings.json (ключи db_*)")
    except Exception as e:
        logger.error(f"Не удалось создать db_config.json: {e}")


def _get_db_config():
    """Эффективные параметры подключения: defaults <- db_config.json
    <- (устаревший rag_settings.json, только если db_config.json нет) <- env."""
    cfg = dict(_DB_DEFAULTS)
    config_file = _DB_CONFIG_FILE if os.path.exists(_DB_CONFIG_FILE) else _LEGACY_SETTINGS_FILE
    try:
        with open(config_file, "r", encoding="utf-8") as f:
            s = json.load(f)
        for skey, ckey in _DB_SETTINGS_KEYS.items():
            v = s.get(skey)
            if v not in (None, ""):
                cfg[ckey] = v
    except Exception:
        pass  # файла нет или битый — остаются defaults/env
    for ekey, ckey in _DB_ENV_KEYS.items():
        v = os.environ.get(ekey)
        if v:
            cfg[ckey] = v
    try:
        cfg["port"] = int(cfg["port"])
    except (TypeError, ValueError):
        cfg["port"] = 5432
    return cfg


def get_db_connection():
    """Создание подключения к PostgreSQL"""
    try:
        conn = psycopg2.connect(**_get_db_config())
        return conn
    except psycopg2.OperationalError as e:
        logger.error(f"Ошибка подключения к PostgreSQL: {e}")
        raise


def init_db():
    """Инициализация базы данных: создание таблицы пользователей"""
    try:
        # Одноразовая миграция: db_config.json из устаревшего rag_settings.json (если нет)
        _ensure_db_config_file()

        # Сначала подключаемся к БД postgres, чтобы создать rag_system если её нет
        dbcfg = _get_db_config()
        conn = psycopg2.connect(
            host=dbcfg["host"],
            port=dbcfg["port"],
            dbname="postgres",
            user=dbcfg["user"],
            password=dbcfg["password"],
        )
        conn.autocommit = True
        cur = conn.cursor()
        cur.execute(
            "SELECT 1 FROM pg_database WHERE datname = %s",
            (dbcfg["dbname"],),
        )
        if not cur.fetchone():
            cur.execute(f'CREATE DATABASE "{dbcfg["dbname"]}"')
            logger.info(f"База данных {dbcfg['dbname']} создана")
        cur.close()
        conn.close()

        # Теперь подключаемся к rag_system и создаём таблицу users
        conn = get_db_connection()
        cur = conn.cursor()
        cur.execute("""
            CREATE TABLE IF NOT EXISTS users (
                id SERIAL PRIMARY KEY,
                username VARCHAR(50) UNIQUE NOT NULL,
                password_hash VARCHAR(255) NOT NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        # Миграция: колонка персонального промта пользователя (пусто = системный промт по умолчанию)
        cur.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS base_prompt TEXT")
        # Общее приветствие: одно на все виджеты и ботов пользователя (пусто = из роли в промте)
        cur.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS greeting TEXT")
        # Адреса оповещений о новых диалогах (панель «Диалоги»); пусто = оповещения выключены
        cur.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS notify_email VARCHAR(200) DEFAULT ''")
        # E-mail пользователя — идентификатор входа (регистрация по почте); у старых аккаунтов NULL
        cur.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS email VARCHAR(200)")
        cur.execute("CREATE UNIQUE INDEX IF NOT EXISTS users_email_lower_key "
                    "ON users (lower(email)) WHERE email IS NOT NULL AND email <> ''")
        conn.commit()
        cur.close()
        conn.close()
        logger.info("Таблица users инициализирована")

        # Инициализация таблицы документов пользователей
        init_user_documents()

        # Инициализация таблицы прайс-листов
        init_price_items()

        # Инициализация таблицы настроек (app_settings) + одноразовый перенос из rag_settings.json
        init_app_settings()

        # Инициализация таблицы заявок с сайта (форма на /prices и лендинге)
        init_leads()

        return True
    except Exception as e:
        logger.error(f"Ошибка инициализации БД: {e}")
        return False


def init_app_settings():
    """Таблица app_settings (ключ-значение; значения JSON-сериализованы).
    Если таблица пуста и есть устаревший rag_settings.json — одноразовый перенос
    всех настроек (кроме db_*) в БД. Вызывается из init_db()."""
    try:
        conn = get_db_connection()
        cur = conn.cursor()
        cur.execute("""
            CREATE TABLE IF NOT EXISTS app_settings (
                key VARCHAR(100) PRIMARY KEY,
                value TEXT NOT NULL,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        cur.execute("SELECT COUNT(*) FROM app_settings")
        if cur.fetchone()[0] == 0:
            legacy = {k: v for k, v in _load_legacy_settings().items() if k not in _DB_SETTINGS_KEYS}
            if legacy:
                for key, value in legacy.items():
                    cur.execute(
                        "INSERT INTO app_settings (key, value) VALUES (%s, %s)",
                        (key, json.dumps(value, ensure_ascii=False)),
                    )
                logger.warning(
                    f"⚙️ Настройки перенесены из rag_settings.json в app_settings ({len(legacy)} ключей)"
                )
        conn.commit()
        cur.close()
        conn.close()
        return True
    except Exception as e:
        logger.error(f"Ошибка инициализации app_settings: {e}")
        return False


def get_all_settings():
    """Все настройки из app_settings (значения JSON-десериализованы).
    При ошибке БД возвращает {} — вызывающий код подставляет defaults."""
    try:
        conn = get_db_connection()
        cur = conn.cursor()
        cur.execute("SELECT key, value FROM app_settings")
        rows = cur.fetchall()
        cur.close()
        conn.close()
        result = {}
        for key, raw in rows:
            try:
                result[key] = json.loads(raw)
            except Exception:
                result[key] = raw  # не JSON — храним как строку
        return result
    except Exception as e:
        logger.error(f"Ошибка чтения настроек из БД: {e}")
        return {}


def set_settings(mapping):
    """Сохранение набора настроек в app_settings (UPSERT по ключам)."""
    if not mapping:
        return True
    try:
        conn = get_db_connection()
        cur = conn.cursor()
        for key, value in mapping.items():
            cur.execute(
                """INSERT INTO app_settings (key, value, updated_at)
                   VALUES (%s, %s, NOW())
                   ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, updated_at = NOW()""",
                (key, json.dumps(value, ensure_ascii=False)),
            )
        conn.commit()
        cur.close()
        conn.close()
        return True
    except Exception as e:
        logger.error(f"Ошибка сохранения настроек в БД: {e}")
        return False


def register_user(username, password):
    """Регистрация нового пользователя"""
    if not username or not password:
        return False, "Имя пользователя и пароль обязательны"

    if len(username) < 3:
        return False, "Имя пользователя должно быть не менее 3 символов"

    if len(password) < 4:
        return False, "Пароль должен быть не менее 4 символов"

    try:
        conn = get_db_connection()
        cur = conn.cursor()

        # Проверяем, существует ли пользователь
        cur.execute("SELECT id FROM users WHERE username = %s", (username,))
        if cur.fetchone():
            cur.close()
            conn.close()
            return False, "Пользователь с таким именем уже существует"

        # Хэшируем пароль и создаём пользователя
        password_hash = generate_password_hash(password)
        cur.execute(
            "INSERT INTO users (username, password_hash) VALUES (%s, %s)",
            (username, password_hash),
        )
        conn.commit()
        cur.close()
        conn.close()
        logger.info(f"Пользователь {username} зарегистрирован")
        return True, "Регистрация успешна"
    except Exception as e:
        logger.error(f"Ошибка регистрации: {e}")
        return False, f"Ошибка регистрации: {str(e)}"


_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[A-Za-z]{2,}$")


def _username_from_email(email):
    """Отображаемое имя из e-mail: часть до @, только буквы/цифры/._- (до 40 симв.)."""
    local = (email or "").split("@")[0]
    local = re.sub(r"[^A-Za-z0-9._-]", "", local).strip("._-")
    return (local or "user")[:40]


def register_user_by_email(email, password):
    """Регистрация по e-mail: почта — идентификатор входа, username — короткое имя для интерфейса."""
    email = (email or "").strip().lower()
    if not email or not _EMAIL_RE.match(email):
        return False, "Укажите корректный e-mail (например, name@example.com)"
    if len(email) > 200:
        return False, "E-mail слишком длинный (максимум 200 символов)"
    if not password or len(password) < 4:
        return False, "Пароль должен быть не менее 4 символов"

    try:
        conn = get_db_connection()
        cur = conn.cursor()

        cur.execute("SELECT id FROM users WHERE lower(email) = %s", (email,))
        if cur.fetchone():
            cur.close()
            conn.close()
            return False, "Пользователь с таким e-mail уже зарегистрирован"

        # username уникален в схеме: берём локальную часть адреса, при занятости — суффикс
        base_name = _username_from_email(email)
        username = base_name
        n = 1
        while True:
            cur.execute("SELECT id FROM users WHERE username = %s", (username,))
            if not cur.fetchone():
                break
            n += 1
            username = f"{base_name}{n}"

        password_hash = generate_password_hash(password)
        cur.execute(
            "INSERT INTO users (username, email, password_hash) VALUES (%s, %s, %s)",
            (username, email, password_hash),
        )
        conn.commit()
        cur.close()
        conn.close()
        logger.info(f"Пользователь {username} ({email}) зарегистрирован")
        return True, "Регистрация успешна"
    except Exception as e:
        logger.error(f"Ошибка регистрации по e-mail: {e}")
        return False, f"Ошибка регистрации: {str(e)}"


def login_user(email, password):
    """Проверка e-mail и пароля. Вход по e-mail; логин-имя принимают только старые аккаунты без почты."""
    email = (email or "").strip()
    if not email or not password:
        return False, "E-mail и пароль обязательны"

    try:
        conn = get_db_connection()
        cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
        cur.execute("SELECT * FROM users WHERE lower(email) = lower(%s) LIMIT 1", (email,))
        user = cur.fetchone()
        # Сквозной вход для старых аккаунтов без почты (email NULL): только они принимают логин-имя
        if not user:
            cur.execute(
                "SELECT * FROM users WHERE username = %s AND (email IS NULL OR email = '') LIMIT 1",
                (email,),
            )
            user = cur.fetchone()
        cur.close()
        conn.close()

        if user and check_password_hash(user["password_hash"], password):
            logger.info(f"Пользователь {user['username']} ({email}) успешно вошёл")
            return True, user
        else:
            return False, "Неверный e-mail или пароль"
    except Exception as e:
        logger.error(f"Ошибка входа: {e}")
        return False, f"Ошибка входа: {str(e)}"


def get_all_users():
    """Получение списка всех зарегистрированных пользователей"""
    try:
        conn = get_db_connection()
        cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
        cur.execute("SELECT id, username, created_at FROM users ORDER BY id")
        users = cur.fetchall()
        cur.close()
        conn.close()
        return [dict(u) for u in users]
    except Exception as e:
        logger.error(f"Ошибка получения списка пользователей: {e}")
        return []


def get_user_prompt(user_id):
    """Получение персонального промта пользователя (None/'' = системный промт по умолчанию)"""
    try:
        conn = get_db_connection()
        cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
        cur.execute("SELECT base_prompt FROM users WHERE id = %s", (user_id,))
        row = cur.fetchone()
        cur.close()
        conn.close()
        if not row:
            return None
        return row["base_prompt"] or None
    except Exception as e:
        logger.error(f"Ошибка получения промта пользователя: {e}")
        return None


def set_user_prompt(user_id, prompt):
    """Сохранение персонального промта пользователя (None/'' = сброс к системному промту)"""
    try:
        conn = get_db_connection()
        cur = conn.cursor()
        cur.execute(
            "UPDATE users SET base_prompt = %s WHERE id = %s",
            (prompt or None, user_id),
        )
        conn.commit()
        cur.close()
        conn.close()
        return True
    except Exception as e:
        logger.error(f"Ошибка сохранения промта пользователя: {e}")
        return False


def get_notify_email(user_id):
    """Адреса оповещений о новых диалогах (строка как её ввёл владелец, '' = выключено)."""
    try:
        conn = get_db_connection()
        cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
        cur.execute("SELECT notify_email FROM users WHERE id = %s", (user_id,))
        row = cur.fetchone()
        cur.close()
        conn.close()
        if not row:
            return ''
        return (row["notify_email"] or '').strip()
    except Exception as e:
        logger.error(f"Ошибка чтения адресов оповещений: {e}")
        return ''


def set_notify_email(user_id, value):
    """Сохранение адресов оповещений (пустая строка выключает письма)."""
    try:
        conn = get_db_connection()
        cur = conn.cursor()
        cur.execute("UPDATE users SET notify_email = %s WHERE id = %s",
                    ((value or '').strip()[:200], user_id))
        conn.commit()
        cur.close()
        conn.close()
        return True
    except Exception as e:
        logger.error(f"Ошибка сохранения адресов оповещений: {e}")
        return False


def scope_has_history(user_id, scope):
    """Есть ли у собеседника хоть одна реплика.

    По ней отличаем нового собеседника (→ письмо владельцу) от продолжения
    разговора. Дешёвая проверка: SELECT 1 ... LIMIT 1 по индексу device_id.
    """
    if not scope:
        return False
    try:
        conn = get_db_connection()
        cur = conn.cursor()
        cur.execute("SELECT 1 FROM chat_history WHERE user_id = %s AND device_id = %s LIMIT 1",
                    (user_id, scope))
        found = cur.fetchone() is not None
        cur.close()
        conn.close()
        return found
    except Exception as e:
        logger.error(f"Ошибка проверки истории собеседника: {e}")
        # Ошибка чтения не должна выключать оповещения: собеседника считаем новым
        return False


def get_user_greeting(user_id):
    """Общее приветствие пользователя — одно на все его виджеты и ботов.

    Пусто/None = своего текста нет, приветствие собирается из роли в промте.
    """
    try:
        conn = get_db_connection()
        cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
        cur.execute("SELECT greeting FROM users WHERE id = %s", (user_id,))
        row = cur.fetchone()
        cur.close()
        conn.close()
        if not row:
            return None
        return (row["greeting"] or '').strip() or None
    except Exception as e:
        logger.error(f"Ошибка получения общего приветствия: {e}")
        return None


def set_user_greeting(user_id, text):
    """Сохранение общего приветствия (пустая строка = вернуть авто из промта)."""
    try:
        conn = get_db_connection()
        cur = conn.cursor()
        cur.execute("UPDATE users SET greeting = %s WHERE id = %s",
                    ((text or '').strip(), user_id))
        conn.commit()
        cur.close()
        conn.close()
        return True
    except Exception as e:
        logger.error(f"Ошибка сохранения общего приветствия: {e}")
        return False


# === Управление документами пользователей ===

def init_user_documents():
    """Создание таблицы документов пользователей"""
    try:
        conn = get_db_connection()
        cur = conn.cursor()
        cur.execute("""
            CREATE TABLE IF NOT EXISTS user_documents (
                id SERIAL PRIMARY KEY,
                user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                filename VARCHAR(255) NOT NULL,
                original_name VARCHAR(255) NOT NULL,
                file_hash VARCHAR(64),
                doc_group VARCHAR(100) DEFAULT '',
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        # Миграция: doc_group для уже существующих таблиц (CREATE IF NOT EXISTS не добавит колонку)
        cur.execute("ALTER TABLE user_documents ADD COLUMN IF NOT EXISTS doc_group VARCHAR(100) DEFAULT ''")
        cur.execute("""
            CREATE INDEX IF NOT EXISTS idx_user_documents_user
            ON user_documents (user_id)
        """)
        conn.commit()
        cur.close()
        conn.close()
        logger.info("Таблица user_documents инициализирована")
        return True
    except Exception as e:
        logger.error(f"Ошибка инициализации user_documents: {e}")
        return False


def add_document(user_id, filename, original_name, file_hash=None, doc_group=''):
    """Добавление записи о документе пользователя"""
    try:
        conn = get_db_connection()
        cur = conn.cursor()
        cur.execute(
            "INSERT INTO user_documents (user_id, filename, original_name, file_hash, doc_group) VALUES (%s, %s, %s, %s, %s) RETURNING id",
            (user_id, filename, original_name, file_hash, doc_group),
        )
        doc_id = cur.fetchone()[0]
        conn.commit()
        cur.close()
        conn.close()
        logger.info(f"Документ {original_name} добавлен пользователю {user_id}")
        return True, doc_id
    except Exception as e:
        logger.error(f"Ошибка добавления документа: {e}")
        return False, None


def delete_document(doc_id, user_id):
    """Удаление записи о документе (только для своего user_id)"""
    try:
        conn = get_db_connection()
        cur = conn.cursor()
        cur.execute(
            "DELETE FROM user_documents WHERE id = %s AND user_id = %s",
            (doc_id, user_id),
        )
        deleted = cur.rowcount
        conn.commit()
        cur.close()
        conn.close()
        return deleted > 0
    except Exception as e:
        logger.error(f"Ошибка удаления документа: {e}")
        return False


def get_user_documents(user_id):
    """Получение списка документов пользователя"""
    try:
        conn = get_db_connection()
        cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
        cur.execute(
            "SELECT id, filename, original_name, doc_group, file_hash, created_at FROM user_documents WHERE user_id = %s ORDER BY created_at DESC",
            (user_id,),
        )
        docs = cur.fetchall()
        cur.close()
        conn.close()
        return [dict(d) for d in docs]
    except Exception as e:
        logger.error(f"Ошибка получения документов: {e}")
        return []


def set_document_hash(doc_id, user_id, file_hash):
    """Отпечаток содержимого файла (размер:mtime) — чтобы замечать правки без переименования."""
    try:
        conn = get_db_connection()
        cur = conn.cursor()
        cur.execute("UPDATE user_documents SET file_hash = %s WHERE id = %s AND user_id = %s",
                    (file_hash, doc_id, user_id))
        conn.commit()
        cur.close()
        conn.close()
        return True
    except Exception as e:
        logger.error(f"Ошибка обновления отпечатка документа: {e}")
        return False


def update_document_group(doc_id, user_id, doc_group):
    """Обновление группы документа (для ленивого бэкфилла старых файлов)"""
    try:
        conn = get_db_connection()
        cur = conn.cursor()
        cur.execute(
            "UPDATE user_documents SET doc_group = %s WHERE id = %s AND user_id = %s",
            (doc_group, doc_id, user_id),
        )
        conn.commit()
        cur.close()
        conn.close()
        return True
    except Exception as e:
        logger.error(f"Ошибка обновления группы документа: {e}")
        return False


# === Прайс-листы ===

def init_price_items():
    """Создание таблицы позиций прайс-листов"""
    try:
        conn = get_db_connection()
        cur = conn.cursor()
        cur.execute("""
            CREATE TABLE IF NOT EXISTS price_items (
                id SERIAL PRIMARY KEY,
                user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                filename VARCHAR(255) NOT NULL,
                article VARCHAR(255) DEFAULT '',
                name TEXT NOT NULL,
                price NUMERIC(14, 2),
                unit VARCHAR(50) DEFAULT '',
                raw TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        cur.execute("CREATE INDEX IF NOT EXISTS idx_price_items_user ON price_items (user_id)")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_price_items_file ON price_items (user_id, filename)")
        conn.commit()
        cur.close()
        conn.close()
        logger.info("Таблица price_items инициализирована")
        return True
    except Exception as e:
        logger.error(f"Ошибка инициализации price_items: {e}")
        return False


def replace_price_items(user_id, filename, rows):
    """Полная замена позиций прайс-листа для файла (повторная загрузка = свежий прайс).
    rows: список dict {article, name, price, unit, raw}"""
    try:
        conn = get_db_connection()
        cur = conn.cursor()
        cur.execute(
            "DELETE FROM price_items WHERE user_id = %s AND filename = %s",
            (user_id, filename),
        )
        cur.executemany(
            "INSERT INTO price_items (user_id, filename, article, name, price, unit, raw) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s)",
            [
                (
                    user_id,
                    filename,
                    row.get("article") or "",
                    row.get("name") or "",
                    row.get("price"),
                    row.get("unit") or "",
                    json.dumps(row.get("raw", {}), ensure_ascii=False),
                )
                for row in rows
            ],
        )
        conn.commit()
        cur.close()
        conn.close()
        logger.info(f"📋 Прайс-лист {filename}: заменено {len(rows)} позиций (user {user_id})")
        return True
    except Exception as e:
        logger.error(f"Ошибка замены прайс-листа {filename}: {e}")
        return False


def get_price_files(user_id):
    """Словарь filename → число позиций для всех прайсов пользователя"""
    try:
        conn = get_db_connection()
        cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
        cur.execute(
            "SELECT filename, COUNT(*) AS cnt FROM price_items WHERE user_id = %s GROUP BY filename",
            (user_id,),
        )
        rows = cur.fetchall()
        cur.close()
        conn.close()
        return {r["filename"]: r["cnt"] for r in rows}
    except Exception as e:
        logger.error(f"Ошибка получения прайсов: {e}")
        return {}


def delete_price_items_for_file(user_id, filename):
    """Удаление всех позиций прайса при удалении документа"""
    try:
        conn = get_db_connection()
        cur = conn.cursor()
        cur.execute(
            "DELETE FROM price_items WHERE user_id = %s AND filename = %s",
            (user_id, filename),
        )
        deleted = cur.rowcount
        conn.commit()
        cur.close()
        conn.close()
        if deleted:
            logger.info(f"🗑️ Удалено {deleted} позиций прайса {filename} (user {user_id})")
        return True
    except Exception as e:
        logger.error(f"Ошибка удаления прайса {filename}: {e}")
        return False


# Стоп-слова ценового запроса: вырезаются перед поиском по артикулу/наименованию
_PRICE_STOP_WORDS = (
    "сколько стоит", "сколько", "цена", "цены", "цену", "стоит", "стоят", "стоимость",
    "на", "за", "по", "артикул", "артикулу", "арт", "прайс", "прайсу", "прайс-лист",
    "рублей", "рубля", "рубль", "руб", "р.", "руб.", "₽", "скажи", "подскажи",
    "мне", "пожалуйста", "товар", "товара", "позиция", "какой", "какая", "какие",
)


def _normalize_price_query(query):
    """Убирает стоп-слова, пунктуацию и лишние пробелы из ценового запроса.
    Сохраняет кириллицу, цифры, дефисы (артикулы вида ТЧ-2000) и × (размеры 2000×2000)."""
    q = query.lower()
    for word in _PRICE_STOP_WORDS:
        q = q.replace(word, " ")
    # Пунктуация → пробел (кроме дефиса внутри артикула и × в размерах)
    q = re.sub(r"[^\w\s×хx\-]", " ", q, flags=re.UNICODE)
    q = re.sub(r"\s+", " ", q).strip()
    return q


def search_price_items(user_id, query, limit=5):
    """Точный поиск по прайс-листу: артикул → полное совпадение фразы в наименовании →
    все значимые слова наименования. Возвращает список dict {id, filename, article, name, price, unit}"""
    try:
        clean = _normalize_price_query(query)
        if not clean:
            return []
        conn = get_db_connection()
        cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
        like = f"%{clean}%"
        # 1) По артикулу (точное совпадение — первым)
        cur.execute(
            "SELECT id, filename, article, name, price, unit FROM price_items "
            "WHERE user_id = %s AND article <> '' AND article ILIKE %s "
            "ORDER BY (article ILIKE %s) DESC, name LIMIT %s",
            (user_id, like, clean, limit),
        )
        rows = [dict(r) for r in cur.fetchall()]
        # 2) Полная фраза в наименовании
        if not rows:
            cur.execute(
                "SELECT id, filename, article, name, price, unit FROM price_items "
                "WHERE user_id = %s AND name ILIKE %s "
                "ORDER BY (name ILIKE %s) DESC, length(name) LIMIT %s",
                (user_id, like, clean, limit),
            )
            rows = [dict(r) for r in cur.fetchall()]
        # 3) Все значимые слова запроса (AND по токенам ≥3 символов)
        if not rows and len(clean) > 3:
            tokens = [t for t in re.split(r"\s+", clean) if len(t) >= 3]
            if tokens:
                cond = " AND ".join(["name ILIKE %s"] * len(tokens))
                params = [user_id] + [f"%{t}%" for t in tokens] + [limit]
                cur.execute(
                    f"SELECT id, filename, article, name, price, unit FROM price_items "
                    f"WHERE user_id = %s AND ({cond}) ORDER BY length(name) LIMIT %s",
                    params,
                )
                rows = [dict(r) for r in cur.fetchall()]
        cur.close()
        conn.close()
        return rows
    except Exception as e:
        logger.error(f"Ошибка поиска по прайсу: {e}")
        return []


# === История чата ===

def init_chat_history():
    """Создание таблицы истории чата"""
    try:
        conn = get_db_connection()
        cur = conn.cursor()
        cur.execute("""
            CREATE TABLE IF NOT EXISTS chat_history (
                id SERIAL PRIMARY KEY,
                user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                role VARCHAR(10) NOT NULL,
                message TEXT NOT NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        # Миграция: колонка устройства — у каждого устройства (браузера) свой чат.
        # Старые записи получают метку 'web' и показываются, пока нет своей истории.
        cur.execute("ALTER TABLE chat_history ADD COLUMN IF NOT EXISTS device_id VARCHAR(64) DEFAULT 'web'")
        # Индекс для быстрой загрузки истории по пользователю
        cur.execute("""
            CREATE INDEX IF NOT EXISTS idx_chat_history_user
            ON chat_history (user_id, created_at)
        """)
        # Индекс для быстрой загрузки истории по пользователю и устройству
        cur.execute("""
            CREATE INDEX IF NOT EXISTS idx_chat_history_device
            ON chat_history (user_id, device_id, created_at)
        """)
        # Границы диалога: кнопка «Новый диалог» поднимает started_at, и модель
        # перестаёт видеть сообщения до этой метки (история в чате остаётся целиком).
        cur.execute("""
            CREATE TABLE IF NOT EXISTS chat_sessions (
                user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                device_id VARCHAR(64) NOT NULL,
                started_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (user_id, device_id)
            )
        """)
        conn.commit()
        cur.close()
        conn.close()
        logger.info("Таблица chat_history инициализирована")
        return True
    except Exception as e:
        logger.error(f"Ошибка инициализации chat_history: {e}")
        return False

def init_query_analytics():
    """Создание таблицы аналитики запросов (кнопка «Удалить весь чат» её не очищает)"""
    try:
        conn = get_db_connection()
        cur = conn.cursor()
        cur.execute("""
            CREATE TABLE IF NOT EXISTS query_analytics (
                id SERIAL PRIMARY KEY,
                user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                question TEXT NOT NULL,
                answer TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        # Индекс для быстрой выборки аналитики по пользователю
        cur.execute("""
            CREATE INDEX IF NOT EXISTS idx_query_analytics_user
            ON query_analytics (user_id, created_at)
        """)
        conn.commit()
        cur.close()
        conn.close()
        logger.info("Таблица query_analytics инициализирована")
        return True
    except Exception as e:
        logger.error(f"Ошибка инициализации query_analytics: {e}")
        return False



def save_message(user_id, role, message, device_id='web'):
    """Сохранение сообщения в историю чата, возвращает id сообщения.
    device_id — идентификатор устройства (браузера); у каждого устройства свой чат."""
    if not user_id or not message:
        return None
    try:
        conn = get_db_connection()
        cur = conn.cursor()
        cur.execute(
            "INSERT INTO chat_history (user_id, role, message, device_id) VALUES (%s, %s, %s, %s) RETURNING id",
            (user_id, role, message, device_id),
        )
        msg_id = cur.fetchone()[0]
        conn.commit()
        cur.close()
        conn.close()
        return msg_id
    except Exception as e:
        logger.error(f"Ошибка сохранения сообщения: {e}")
        return None


def save_query_analytics(user_id, question, answer=None):
    """Сохранение пары вопрос-ответ в аналитику (не удаляется при очистке чата)"""
    if not user_id or not question:
        return None
    try:
        conn = get_db_connection()
        cur = conn.cursor()
        cur.execute(
            "INSERT INTO query_analytics (user_id, question, answer) VALUES (%s, %s, %s)",
            (user_id, question, answer),
        )
        conn.commit()
        cur.close()
        conn.close()
        return True
    except Exception as e:
        logger.error(f"Ошибка сохранения аналитики запроса: {e}")
        return None


def get_history(user_id, limit=50, device_id='web'):
    """Загрузка истории чата пользователя для конкретного устройства.

    Пока у пользователя нет записей со своих устройств (device_id != 'web'),
    показывается «наследственная» история (device_id='web') — данные не теряются.
    """
    try:
        conn = get_db_connection()
        cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
        cur.execute(
            "SELECT id, role, message, created_at FROM chat_history "
            "WHERE user_id = %s AND (device_id = %s OR (device_id = 'web' AND NOT EXISTS ("
            "    SELECT 1 FROM chat_history c2 WHERE c2.user_id = %s AND c2.device_id <> 'web'"
            "))) ORDER BY created_at ASC LIMIT %s",
            (user_id, device_id, user_id, limit),
        )
        messages = cur.fetchall()
        cur.close()
        conn.close()
        return [dict(m) for m in messages]
    except Exception as e:
        logger.error(f"Ошибка загрузки истории: {e}")
        return []


def get_session_start(user_id, device_id='web'):
    """Начало текущего диалога для (пользователя, устройства).

    None — пользователь ещё не нажимал «Новый диалог»: границей считается вся история.
    """
    if not user_id or not device_id:
        return None
    try:
        conn = get_db_connection()
        cur = conn.cursor()
        cur.execute(
            "SELECT started_at FROM chat_sessions WHERE user_id = %s AND device_id = %s",
            (user_id, device_id),
        )
        row = cur.fetchone()
        cur.close()
        conn.close()
        return row[0] if row else None
    except Exception as e:
        logger.error(f"Ошибка чтения границы диалога: {e}")
        return None


def start_new_chat_session(user_id, device_id='web'):
    """«Новый диалог»: модель начинает с чистого листа, история остаётся для показа.

    Сообщения не удаляются — сдвигается только граница, от которой читается контекст.
    """
    if not user_id or not device_id:
        return False
    try:
        conn = get_db_connection()
        cur = conn.cursor()
        cur.execute(
            "INSERT INTO chat_sessions (user_id, device_id, started_at) VALUES (%s, %s, CURRENT_TIMESTAMP) "
            "ON CONFLICT (user_id, device_id) DO UPDATE SET started_at = CURRENT_TIMESTAMP",
            (user_id, device_id),
        )
        conn.commit()
        cur.close()
        conn.close()
        logger.info(f"🆕 Пользователь #{user_id}: начат новый диалог (устройство {device_id})")
        return True
    except Exception as e:
        logger.error(f"Ошибка начала нового диалога: {e}")
        return False


def get_prompt_context(user_id, device_id, limit=20, max_chars=4000, ttl_minutes=120):
    """Сообщения, которые отдаём модели как контекст диалога (это НЕ показ истории).

    Правила (вариант B):
      * только своя область device_id — без наследственной истории 'web' (иначе
        посетитель виджета увидел бы чужой диалог в промпте);
      * только после метки «Новый диалог» (chat_sessions.started_at);
      * последние `limit` сообщений;
      * не старше `ttl_minutes` от самого свежего сообщения — старая переписка не тянется;
      * бюджет `max_chars` символов: при переполнении отбрасываем самые старые.

    Возвращает [{'role','message'}] в хронологическом порядке.
    """
    if not user_id or not device_id:
        return []
    ttl = int(ttl_minutes or 0)
    if ttl <= 0:                     # 0 = без ограничения по времени (не рекомендовано)
        ttl = 52560000               # ~100 лет: тот же SQL, просто условие не срабатывает
    try:
        conn = get_db_connection()
        cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
        cur.execute("""
            WITH scope AS (
                SELECT role, message, created_at FROM chat_history
                WHERE user_id = %s AND device_id = %s
                  AND created_at >= COALESCE(
                      (SELECT started_at FROM chat_sessions WHERE user_id = %s AND device_id = %s),
                      TIMESTAMP '1970-01-01')
                ORDER BY created_at DESC
                LIMIT %s
            )
            SELECT role, message FROM scope
            WHERE created_at >= (SELECT max(created_at) FROM scope) - (%s * INTERVAL '1 minute')
            ORDER BY created_at ASC
        """, (user_id, device_id, user_id, device_id, int(limit or 20), ttl))
        rows = [dict(r) for r in cur.fetchall()]
        cur.close()
        conn.close()
    except Exception as e:
        logger.error(f"Ошибка загрузки контекста диалога: {e}")
        return []

    # Бюджет по символам: идём от свежих к старым, лишнее (старое) отбрасываем
    out, total = [], 0
    for row in reversed(rows):
        text = row.get('message') or ''
        if out and total + len(text) > max_chars:
            break
        out.append({'role': row['role'], 'message': text})
        total += len(text)
    out.reverse()
    return out


def clear_chat_history(user_id, device_id=None):
    """Очистка истории чата: для конкретного устройства (device_id) или всей, если не задан"""
    if not user_id:
        return False
    try:
        conn = get_db_connection()
        cur = conn.cursor()
        if device_id:
            cur.execute(
                "DELETE FROM chat_history WHERE user_id = %s AND device_id = %s",
                (user_id, device_id),
            )
            log_note = f"устройства {device_id}"
        else:
            cur.execute("DELETE FROM chat_history WHERE user_id = %s", (user_id,))
            log_note = "всех устройств"
        deleted = cur.rowcount
        conn.commit()
        cur.close()
        conn.close()
        logger.info(f"🗑️ История чата пользователя #{user_id} очищена ({log_note}, удалено {deleted} записей)")
        return True
    except Exception as e:
        logger.error(f"Ошибка очистки истории чата: {e}")
        return False


def delete_message(message_id, user_id):
    """Удаление одного сообщения из истории чата"""
    if not message_id or not user_id:
        return False
    try:
        conn = get_db_connection()
        cur = conn.cursor()
        cur.execute(
            "DELETE FROM chat_history WHERE id = %s AND user_id = %s",
            (message_id, user_id),
        )
        deleted = cur.rowcount
        conn.commit()
        cur.close()
        conn.close()
        if deleted > 0:
            logger.info(f"🗑️ Удалено сообщение #{message_id} пользователя #{user_id}")
            return True
        return False
    except Exception as e:
        logger.error(f"Ошибка удаления сообщения: {e}")
        return False


def delete_message_pair(assistant_id, user_id):
    """Удаление пары сообщений: ответ бота и предыдущий вопрос пользователя"""
    if not assistant_id or not user_id:
        return False
    try:
        conn = get_db_connection()
        cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)

        # Получаем сообщение бота
        cur.execute(
            "SELECT id, role, created_at FROM chat_history WHERE id = %s AND user_id = %s",
            (assistant_id, user_id),
        )
        assistant_msg = cur.fetchone()
        if not assistant_msg or assistant_msg['role'] != 'assistant':
            cur.close()
            conn.close()
            return False

        # Ищем предыдущее сообщение пользователя
        cur.execute(
            "SELECT id FROM chat_history WHERE user_id = %s AND role = 'user' "
            "AND created_at < %s ORDER BY created_at DESC LIMIT 1",
            (user_id, assistant_msg['created_at']),
        )
        user_msg = cur.fetchone()

        # Удаляем оба сообщения
        ids_to_delete = [assistant_id]
        if user_msg:
            ids_to_delete.append(user_msg['id'])

        cur.execute(
            "DELETE FROM chat_history WHERE id = ANY(%s) AND user_id = %s",
            (ids_to_delete, user_id),
        )
        deleted = cur.rowcount
        conn.commit()
        cur.close()
        conn.close()
        logger.info(f"🗑️ Удалена пара сообщений #{ids_to_delete} пользователя #{user_id} (удалено {deleted})")
        return True, ids_to_delete
    except Exception as e:
        logger.error(f"Ошибка удаления пары сообщений: {e}")
        return False, []

def get_analytics(user_id):
    """Аналитика запросов текущего пользователя (только свои данные)"""
    empty = {
        "total": 0,
        "top_questions": [],
        "activity": [],
        "unanswered": [],
        "recent": [],
    }
    if not user_id:
        return empty
    try:
        conn = get_db_connection()
        cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)

        cur.execute("SELECT COUNT(*) AS c FROM query_analytics WHERE user_id = %s", (user_id,))
        total = cur.fetchone()["c"]

        cur.execute(
            "SELECT question, COUNT(*) AS c FROM query_analytics "
            "WHERE user_id = %s GROUP BY question ORDER BY c DESC LIMIT 10",
            (user_id,),
        )
        top_questions = [dict(r) for r in cur.fetchall()]

        cur.execute(
            "SELECT DATE(created_at) AS d, COUNT(*) AS c FROM query_analytics "
            "WHERE user_id = %s GROUP BY DATE(created_at) ORDER BY d DESC LIMIT 30",
            (user_id,),
        )
        activity = [dict(r) for r in cur.fetchall()]
        activity.reverse()

        cur.execute(
            "SELECT question, created_at FROM query_analytics "
            "WHERE user_id = %s AND (answer IS NULL OR BTRIM(answer) = '') "
            "ORDER BY created_at DESC LIMIT 20",
            (user_id,),
        )
        unanswered = [dict(r) for r in cur.fetchall()]

        cur.execute(
            "SELECT question, answer, created_at FROM query_analytics "
            "WHERE user_id = %s ORDER BY created_at DESC LIMIT 10",
            (user_id,),
        )
        recent = [dict(r) for r in cur.fetchall()]

        cur.close()
        conn.close()
        return {
            "total": total,
            "top_questions": top_questions,
            "activity": activity,
            "unanswered": unanswered,
            "recent": recent,
        }
    except Exception as e:
        logger.error(f"Ошибка получения аналитики: {e}")
        return empty
# === Админ-панель: удаление пользователей и аналитики ===

def delete_user(user_id):
    """Полное удаление пользователя из БД.

    Все дочерние таблицы (user_documents, price_items, chat_history,
    query_analytics) имеют ON DELETE CASCADE — каскад чистит их автоматически.
    """
    if not user_id:
        return False, 0
    try:
        conn = get_db_connection()
        cur = conn.cursor()
        cur.execute("DELETE FROM users WHERE id = %s", (user_id,))
        deleted = cur.rowcount
        conn.commit()
        cur.close()
        conn.close()
        if deleted:
            logger.info(f"🗑️ Пользователь #{user_id} удалён из БД (каскад: документы/прайсы/чат/аналитика)")
        return deleted > 0, deleted
    except Exception as e:
        logger.error(f"Ошибка удаления пользователя #{user_id}: {e}")
        return False, 0


def delete_user_analytics(user_id):
    """Удаление аналитики запросов пользователя (только query_analytics)."""
    if not user_id:
        return 0
    try:
        conn = get_db_connection()
        cur = conn.cursor()
        cur.execute("DELETE FROM query_analytics WHERE user_id = %s", (user_id,))
        deleted = cur.rowcount
        conn.commit()
        cur.close()
        conn.close()
        logger.info(f"🗑️ Аналитика пользователя #{user_id}: удалено {deleted} записей")
        return deleted
    except Exception as e:
        logger.error(f"Ошибка удаления аналитики пользователя #{user_id}: {e}")
        return 0



# ============================================================
# Сайт-виджеты: чат-бот для встраивания на сайт клиента
# ============================================================

def init_widgets():
    """Таблицы виджетов: настройки (widgets) + счётчик дневных обращений (widget_hits)."""
    try:
        conn = get_db_connection()
        cur = conn.cursor()
        cur.execute("""
            CREATE TABLE IF NOT EXISTS widgets (
                id SERIAL PRIMARY KEY,
                user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                name VARCHAR(100) NOT NULL,
                key VARCHAR(64) UNIQUE NOT NULL,
                allowed_domains TEXT DEFAULT '',
                theme_color VARCHAR(9) DEFAULT '#667eea',
                daily_limit INTEGER DEFAULT 200,
                active BOOLEAN DEFAULT TRUE,
                bot_paused BOOLEAN DEFAULT FALSE,
                bot_idle_minutes INTEGER DEFAULT 0,
                greeting TEXT DEFAULT '',
                total_requests INTEGER DEFAULT 0,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                last_used_at TIMESTAMP
            )
        """)
        # Виджеты, созданные до появления паузы бота, догоняем отдельной колонкой
        cur.execute("ALTER TABLE widgets ADD COLUMN IF NOT EXISTS bot_paused BOOLEAN DEFAULT FALSE")
        cur.execute("ALTER TABLE widgets ADD COLUMN IF NOT EXISTS bot_idle_minutes INTEGER DEFAULT 0")
        # Приветствие виджета: свой текст вместо авто-приветствия из роли в промте
        cur.execute("ALTER TABLE widgets ADD COLUMN IF NOT EXISTS greeting TEXT DEFAULT ''")
        # Счётчик обращений по дням: дневной лимит снимается атомарно (widget_consume)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS widget_hits (
                widget_id INTEGER NOT NULL REFERENCES widgets(id) ON DELETE CASCADE,
                day DATE NOT NULL,
                hits INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (widget_id, day)
            )
        """)
        conn.commit()
        cur.close()
        conn.close()
        logger.info("Таблицы виджетов инициализированы")
        return True
    except Exception as e:
        logger.error(f"Ошибка инициализации widgets: {e}")
        return False


def create_widget(user_id, name, allowed_domains='', daily_limit=200, theme_color='#667eea'):
    """Создать виджет. Возвращает (ok, строка-виджет с ключом)."""
    try:
        key = secrets.token_urlsafe(16)
        conn = get_db_connection()
        cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
        cur.execute(
            "INSERT INTO widgets (user_id, name, key, allowed_domains, theme_color, daily_limit) "
            "VALUES (%s, %s, %s, %s, %s, %s) RETURNING *",
            (user_id, name, key, (allowed_domains or '').strip().lower(), theme_color, int(daily_limit)),
        )
        row = dict(cur.fetchone())
        conn.commit()
        cur.close()
        conn.close()
        logger.info(f"Создан виджет «{name}» (#{row['id']}) для пользователя {user_id}")
        return True, row
    except Exception as e:
        logger.error(f"Ошибка создания виджета: {e}")
        return False, None


def get_widget_by_key(key):
    """Виджет по публичному ключу."""
    if not key or len(key) > 64:
        return None
    try:
        conn = get_db_connection()
        cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
        cur.execute("SELECT * FROM widgets WHERE key = %s", (key,))
        row = cur.fetchone()
        cur.close()
        conn.close()
        return dict(row) if row else None
    except Exception as e:
        logger.error(f"Ошибка получения виджета: {e}")
        return None


def add_dialog_message(user_id, scope, role, message, unread_delta=0):
    """Записать реплику в диалог по его области (wid:… / max:… / tg:…).

    Состояние диалога обновляется в той же транзакции и создаётся, если записи ещё
    нет (собеседник мог написать раньше, чем отработал бэкфилл); «непрочитано»
    растёт на unread_delta; реплика оператора переводит диалог в режим human —
    иначе бот ответил бы поверх менеджера. Возвращает запись реплики или None.
    """
    try:
        conn = get_db_connection()
        cur = conn.cursor()
        cur.execute(
            "INSERT INTO chat_history (user_id, role, message, device_id) "
            "VALUES (%s, %s, %s, %s) RETURNING id, created_at",
            (user_id, role, message, scope),
        )
        msg_id, created = cur.fetchone()
        cur.execute("""
            INSERT INTO conversations
                (channel, owner_user_id, conv_key, mode, last_message_at, last_role,
                 unread_for_owner, operator_user_id)
            VALUES (%(channel)s, %(uid)s, %(scope)s, 'bot', %(ts)s, %(role)s,
                    GREATEST(%(delta)s, 0), NULL)
            ON CONFLICT (conv_key) DO UPDATE
               SET last_message_at = EXCLUDED.last_message_at,
                   last_role = EXCLUDED.last_role,
                   unread_for_owner = GREATEST(conversations.unread_for_owner + %(delta)s, 0),
                   mode = CASE WHEN EXCLUDED.last_role = 'operator'
                               THEN 'human' ELSE conversations.mode END,
                   operator_user_id = CASE WHEN EXCLUDED.last_role = 'operator'
                                           THEN %(uid)s
                                           ELSE conversations.operator_user_id END
             WHERE conversations.owner_user_id = EXCLUDED.owner_user_id
        """, {'channel': _SCOPE_TABLES.get(scope.split(':', 1)[0], (None, 'widget'))[1][:16],
              'uid': user_id,
              'scope': scope, 'ts': created, 'role': role, 'delta': int(unread_delta or 0)})
        conn.commit()
        cur.close()
        conn.close()
        return {'id': msg_id, 'role': role, 'message': message,
                'ts': created.timestamp() if hasattr(created, 'timestamp') else 0}
    except Exception as e:
        logger.error(f"Ошибка записи реплики в диалог {scope}: {e}")
        return None


def add_widget_dialog_message(user_id, widget_id, visitor, role, message, unread_delta=0):
    """Реплика в диалоге виджета (role: user|assistant|operator)."""
    scope = 'wid:%d:%s' % (int(widget_id or 0), visitor or '')
    return add_dialog_message(user_id, scope, role, message, unread_delta=unread_delta)


def widget_conversation_state(user_id, widget_id, visitor):
    """Состояние диалога виджета: (mode, секунд с последней реплики или None).

    Нет записи в реестре — ('bot', None): диалог ещё никто не вёл.
    """
    scope = 'wid:%d:%s' % (int(widget_id or 0), visitor or '')
    try:
        conn = get_db_connection()
        cur = conn.cursor()
        # Простой считает сама СУБД: и часы одни, и пояса сходятся
        cur.execute("SELECT mode, EXTRACT(EPOCH FROM (CURRENT_TIMESTAMP - last_message_at)) "
                    "FROM conversations WHERE conv_key = %s AND owner_user_id = %s",
                    (scope, user_id))
        row = cur.fetchone()
        cur.close()
        conn.close()
        if not row:
            return 'bot', None
        idle = max(0.0, float(row[1])) if row[1] is not None else None
        return (row[0] or 'bot'), idle
    except Exception as e:
        logger.error(f"Ошибка чтения состояния диалога виджета #{widget_id}: {e}")
        return 'bot', None


def scope_conversation_mode(user_id, scope):
    """Режим диалога по его области (wid:… / max:…): 'human', если ведёт человек.

    Ошибка чтения возвращает 'bot' — лучше ответ бота, чем молчание из-за сбоя БД.
    """
    try:
        conn = get_db_connection()
        cur = conn.cursor()
        cur.execute("SELECT mode FROM conversations WHERE conv_key = %s AND owner_user_id = %s",
                    (scope, user_id))
        row = cur.fetchone()
        cur.close()
        conn.close()
        return (row[0] if row else 'bot') or 'bot'
    except Exception as e:
        logger.error(f"Ошибка чтения режима диалога {scope}: {e}")
        return 'bot'


def widget_conversation_mode(user_id, widget_id, visitor):
    """Режим диалога виджета: 'human', если владелец взял его на себя."""
    return scope_conversation_mode(user_id, 'wid:%d:%s' % (int(widget_id or 0), visitor or ''))


def scope_dialog_mode_set(user_id, scope, mode, operator_user_id=None):
    """Перевести диалог в режим bot|human по его области (wid:… / max:…).

    Владение проверяет вызывающий (виджет или канал уже проверены на
    принадлежность), здесь дополнительно страхуемся условием owner_user_id.
    Взятие на себя снимает непрочитанное: оператор диалог уже увидел.
    True — переключено, False — диалога нет в реестре, None — ошибка БД.
    """
    if mode not in ('bot', 'human'):
        return None
    try:
        conn = get_db_connection()
        cur = conn.cursor()
        cur.execute("""
            UPDATE conversations
               SET mode = %s,
                   operator_user_id = %s,
                   unread_for_owner = CASE WHEN %s = 'human' THEN 0 ELSE unread_for_owner END
             WHERE conv_key = %s AND owner_user_id = %s
        """, (mode, (operator_user_id if mode == 'human' else None), mode, scope, user_id))
        changed = cur.rowcount > 0
        conn.commit()
        cur.close()
        conn.close()
        return changed
    except Exception as e:
        logger.error(f"Ошибка смены режима диалога {scope}: {e}")
        return None


def set_widget_dialog_mode(user_id, widget_id, visitor, mode, operator_user_id=None):
    """Перевести диалог виджета в режим bot|human."""
    return scope_dialog_mode_set(user_id, 'wid:%d:%s' % (int(widget_id or 0), visitor or ''),
                                 mode, operator_user_id)


def count_unread_conversations(user_id):
    """Сколько реплик гостей ждут владельца — бейдж у кнопки «Диалоги» в кабинете."""
    try:
        conn = get_db_connection()
        cur = conn.cursor()
        cur.execute("SELECT COALESCE(sum(unread_for_owner), 0) FROM conversations "
                    "WHERE owner_user_id = %s", (user_id,))
        total = int(cur.fetchone()[0] or 0)
        cur.close()
        conn.close()
        return total
    except Exception as e:
        logger.error(f"Ошибка счётчика непрочитанного: {e}")
        return 0


def get_widget(user_id, widget_id):
    """Виджет владельца по id (None — виджета нет или он чужой)."""
    try:
        conn = get_db_connection()
        cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
        cur.execute("SELECT * FROM widgets WHERE id = %s AND user_id = %s",
                    (widget_id, user_id))
        row = cur.fetchone()
        cur.close()
        conn.close()
        return dict(row) if row else None
    except Exception as e:
        logger.error(f"Ошибка получения виджета #{widget_id}: {e}")
        return None


def list_user_widgets(user_id):
    """Все виджеты пользователя + счётчик обращений за сегодня."""
    try:
        conn = get_db_connection()
        cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
        cur.execute("""
            SELECT w.*, COALESCE(h.hits, 0) AS today_hits
            FROM widgets w
            LEFT JOIN widget_hits h ON h.widget_id = w.id AND h.day = CURRENT_DATE
            WHERE w.user_id = %s
            ORDER BY w.created_at DESC
        """, (user_id,))
        rows = [dict(r) for r in cur.fetchall()]
        cur.close()
        conn.close()
        return rows
    except Exception as e:
        logger.error(f"Ошибка списка виджетов: {e}")
        return []


_WIDGET_COLS = {'name', 'allowed_domains', 'daily_limit', 'theme_color', 'active',
                'bot_paused', 'bot_idle_minutes', 'greeting'}


def update_widget(user_id, widget_id, fields):
    """Точечное обновление виджета (только своего и только белых колонок)."""
    fields = {k: v for k, v in fields.items() if k in _WIDGET_COLS}
    if not fields:
        return False
    try:
        sets = ', '.join(f"{k} = %s" for k in fields)
        vals = list(fields.values()) + [widget_id, user_id]
        conn = get_db_connection()
        cur = conn.cursor()
        cur.execute(f"UPDATE widgets SET {sets} WHERE id = %s AND user_id = %s", vals)
        changed = cur.rowcount > 0
        conn.commit()
        cur.close()
        conn.close()
        return changed
    except Exception as e:
        logger.error(f"Ошибка обновления виджета: {e}")
        return False


def delete_widget(user_id, widget_id):
    """Удаление своего виджета (обращения каскадно удаляются)."""
    try:
        conn = get_db_connection()
        cur = conn.cursor()
        cur.execute("DELETE FROM widgets WHERE id = %s AND user_id = %s", (widget_id, user_id))
        deleted = cur.rowcount > 0
        conn.commit()
        cur.close()
        conn.close()
        return deleted
    except Exception as e:
        logger.error(f"Ошибка удаления виджета: {e}")
        return False


def widget_consume(widget_id):
    """Атомарно снять единицу дневного лимита. True — запрос разрешён, False — лимит исчерпан."""
    try:
        conn = get_db_connection()
        cur = conn.cursor()
        cur.execute("""
            INSERT INTO widget_hits (widget_id, day, hits)
            VALUES (%s, CURRENT_DATE, 1)
            ON CONFLICT (widget_id, day) DO UPDATE
                SET hits = widget_hits.hits + 1
            WHERE widget_hits.hits < (SELECT daily_limit FROM widgets WHERE widgets.id = %s)
        """, (widget_id, widget_id))
        consumed = cur.rowcount > 0
        if consumed:
            cur.execute(
                "UPDATE widgets SET total_requests = total_requests + 1, last_used_at = CURRENT_TIMESTAMP WHERE id = %s",
                (widget_id,),
            )
        conn.commit()
        cur.close()
        conn.close()
        return consumed
    except Exception as e:
        logger.error(f"Ошибка учёта обращений виджета: {e}")
        return False


def get_widget_history(user_id, device_scope, limit=100, after_id=None):
    """История чата одного посетителя виджета (строго своя область, без fallback на 'web').

    after_id — отдать только сообщения новее указанного id (гость опрашивает ленту,
    чтобы увидеть ответ менеджера, не перезагружая страницу).
    """
    try:
        conn = get_db_connection()
        cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
        if after_id is not None:
            cur.execute(
                "SELECT id, role, message, created_at FROM chat_history "
                "WHERE user_id = %s AND device_id = %s AND id > %s ORDER BY id ASC LIMIT %s",
                (user_id, device_scope, int(after_id), limit),
            )
        else:
            cur.execute(
                "SELECT id, role, message, created_at FROM chat_history "
                "WHERE user_id = %s AND device_id = %s ORDER BY created_at ASC LIMIT %s",
                (user_id, device_scope, limit),
            )
        messages = [dict(m) for m in cur.fetchall()]
        cur.close()
        conn.close()
        return messages
    except Exception as e:
        logger.error(f"Ошибка загрузки истории виджета: {e}")
        return []


def clear_widget_history(user_id, device_scope):
    """Очистка истории чата одного посетителя виджета."""
    try:
        conn = get_db_connection()
        cur = conn.cursor()
        cur.execute("DELETE FROM chat_history WHERE user_id = %s AND device_id = %s", (user_id, device_scope))
        conn.commit()
        cur.close()
        conn.close()
        return True
    except Exception as e:
        logger.error(f"Ошибка очистки истории виджета: {e}")
        return False


def get_all_users_with_stats():
    """Список всех пользователей со счётчиками данных (для админ-панели)."""
    try:
        conn = get_db_connection()
        cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
        cur.execute("""
            SELECT u.id, u.username, u.email, u.created_at,
                   (SELECT COUNT(*) FROM user_documents d WHERE d.user_id = u.id) AS docs,
                   (SELECT COUNT(*) FROM price_items p WHERE p.user_id = u.id) AS prices,
                   (SELECT COUNT(*) FROM chat_history c WHERE c.user_id = u.id) AS messages,
                   (SELECT COUNT(*) FROM query_analytics q WHERE q.user_id = u.id) AS analytics
            FROM users u
            ORDER BY u.id
        """)
        users = [dict(r) for r in cur.fetchall()]
        cur.close()
        conn.close()
        return users
    except Exception as e:
        logger.error(f"Ошибка получения списка пользователей со счётчиками: {e}")
        return []


# === MAX-каналы (чат-бот в мессенджере MAX) ===
# Один бот на пользователя RAG: токен владелец вводит сам в кабинете, он лежит
# в БД (не в файлах проекта). Переписка собеседников — в общей chat_history
# с device_id='max:<channel_id>:<max_user_id>', поэтому аналитика и панель
# работают теми же функциями, что и для сайт-виджета.

def init_max_channels():
    """Таблицы канала MAX: подключение (токен, ключ вебхука) и счётчик обращений."""
    try:
        conn = get_db_connection()
        cur = conn.cursor()
        cur.execute("""
            CREATE TABLE IF NOT EXISTS max_channels (
                id SERIAL PRIMARY KEY,
                user_id INTEGER NOT NULL UNIQUE REFERENCES users(id) ON DELETE CASCADE,
                token VARCHAR(200) NOT NULL,
                bot_user_id BIGINT,
                bot_name VARCHAR(100) DEFAULT '',
                bot_username VARCHAR(100) DEFAULT '',
                hook_key VARCHAR(64) UNIQUE NOT NULL,
                hook_secret VARCHAR(64) NOT NULL,
                mode VARCHAR(16) DEFAULT 'webhook',
                daily_limit INTEGER DEFAULT 200,
                greeting TEXT DEFAULT '',
                active BOOLEAN DEFAULT TRUE,
                total_requests INTEGER DEFAULT 0,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                last_used_at TIMESTAMP
            )
        """)
        # Приветствие бота: свой текст вместо авто-приветствия из роли в промте
        cur.execute("ALTER TABLE max_channels ADD COLUMN IF NOT EXISTS greeting TEXT DEFAULT ''")
        # Счётчик ответов по дням: дневной лимит снимается атомарно (max_consume)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS max_hits (
                channel_id INTEGER NOT NULL REFERENCES max_channels(id) ON DELETE CASCADE,
                day DATE NOT NULL,
                hits INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (channel_id, day)
            )
        """)
        conn.commit()
        cur.close()
        conn.close()
        logger.info("Таблицы канала MAX инициализированы")
        return True
    except Exception as e:
        logger.error(f"Ошибка инициализации таблиц MAX: {e}")
        return False


# === Реестр диалогов каналов (панель оператора) ===

# Префикс scope в chat_history -> таблица владельца и имя канала.
# Сами scope-строки собираются в web_app: _widget_scope (wid:), _max_scope (max:).
# Реестр диалогов и его синхронизация — ниже, в разделе «Реестр диалогов каналов».
_SCOPE_TABLES = {
    'wid': ('widgets', 'widget'),
    'max': ('max_channels', 'max'),
}


def init_conversations():
    """Таблица диалогов каналов: режим (bot|human), непрочитанное, кто ведёт.

    Ключ диалога (conv_key) — то же значение, что device_id в chat_history:
    сама переписка остаётся в chat_history, здесь хранится только состояние.
    """
    try:
        conn = get_db_connection()
        cur = conn.cursor()
        cur.execute("""
            CREATE TABLE IF NOT EXISTS conversations (
                id BIGSERIAL PRIMARY KEY,
                channel VARCHAR(16) NOT NULL,
                owner_user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                conv_key VARCHAR(64) NOT NULL UNIQUE,
                mode VARCHAR(8) NOT NULL DEFAULT 'bot',
                operator_user_id INTEGER,
                last_message_at TIMESTAMP,
                last_role VARCHAR(10),
                unread_for_owner INTEGER NOT NULL DEFAULT 0,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                CONSTRAINT conversations_mode_check CHECK (mode IN ('bot', 'human'))
            )
        """)
        cur.execute("""
            CREATE INDEX IF NOT EXISTS idx_conversations_owner
            ON conversations (owner_user_id, channel, last_message_at DESC)
        """)
        conn.commit()
        cur.close()
        conn.close()
        logger.info("Таблица диалогов (conversations) инициализирована")
        return True
    except Exception as e:
        logger.error(f"Ошибка инициализации conversations: {e}")
        return False


def sync_conversations(prefix, scope_like):
    """Добавить в реестр диалоги из chat_history, которых там ещё нет.

    scope_like — шаблон device_id: 'wid:%' (всё) или 'wid:12:%' (один виджет).
    Существующие строки не трогаются (ON CONFLICT DO NOTHING), поэтому режим
    bot|human и непрочитанное, выставленные владельцем, не затираются.
    Возвращает число добавленных диалогов.
    """
    if prefix not in _SCOPE_TABLES:
        return 0
    table, channel = _SCOPE_TABLES[prefix]
    added = 0
    try:
        conn = get_db_connection()
        cur = conn.cursor()
        cur.execute(f"""
            INSERT INTO conversations
                (channel, owner_user_id, conv_key, mode, last_message_at, last_role)
            SELECT %s, o.user_id, t.device_id, 'bot', t.created_at, t.role
            FROM (
                SELECT DISTINCT ON (device_id) device_id, created_at, role
                FROM chat_history
                WHERE device_id LIKE %s
                  AND split_part(device_id, ':', 2) ~ '^[0-9]+$'
                ORDER BY device_id, created_at DESC, id DESC
            ) t
            JOIN {table} o ON o.id = split_part(t.device_id, ':', 2)::int
            ON CONFLICT (conv_key) DO NOTHING
        """, (channel, scope_like))
        added = max(cur.rowcount, 0)
        conn.commit()
        cur.close()
        conn.close()
    except Exception as e:
        logger.error(f"Ошибка синхронизации диалогов ({scope_like}): {e}")
    return added


def backfill_conversations():
    """Разовая заливка всех накопленных диалогов каждого канала (при старте)."""
    added = 0
    for prefix in _SCOPE_TABLES:
        added += sync_conversations(prefix, prefix + ':%')
    if added:
        logger.info(f"Бэкфилл диалогов: добавлено {added}")
    return added


def _short_text(text, limit):
    """Однострочный обрезок текста для списка диалогов."""
    flat = ' '.join(str(text or '').split())
    return flat if len(flat) <= limit else flat[:limit - 1].rstrip() + '…'


def _list_scope_conversations(user_id, scope_like, limit, title_default):
    """Диалоги одной области (wid:… или max:…) для панели оператора.

    Содержимое диалога (последняя реплика, авто-заголовок из первого вопроса,
    число сообщений) читается из chat_history, состояние (режим, непрочитанное) —
    из conversations. Порядок: непрочитанные, затем ждущие ответа человека
    (кто дольше ждёт — выше), затем остальные по свежести.
    """
    try:
        conn = get_db_connection()
        cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
        cur.execute("""
            WITH scope AS (
                SELECT device_id,
                       max(created_at) AS last_at,
                       count(*) AS total,
                       (array_agg(message ORDER BY id)
                            FILTER (WHERE role = 'user'))[1] AS first_question,
                       (array_agg(message ORDER BY id DESC))[1] AS last_message,
                       (array_agg(role ORDER BY id DESC))[1] AS last_role
                FROM chat_history
                WHERE user_id = %s AND device_id LIKE %s
                GROUP BY device_id
            )
            SELECT c.conv_key,
                   c.mode,
                   c.unread_for_owner,
                   c.operator_user_id,
                   COALESCE(s.last_at, c.last_message_at) AS last_message_at,
                   COALESCE(s.total, 0) AS messages,
                   s.first_question,
                   s.last_message,
                   COALESCE(s.last_role, c.last_role) AS last_role
            FROM conversations c
            LEFT JOIN scope s ON s.device_id = c.conv_key
            WHERE c.owner_user_id = %s AND c.conv_key LIKE %s
            ORDER BY (c.unread_for_owner > 0) DESC,
                     (COALESCE(s.last_role, c.last_role) = 'user') DESC,
                     CASE WHEN COALESCE(s.last_role, c.last_role) = 'user'
                          THEN COALESCE(s.last_at, c.last_message_at) END ASC NULLS LAST,
                     COALESCE(s.last_at, c.last_message_at) DESC NULLS LAST
            LIMIT %s
        """, (user_id, scope_like, user_id, scope_like, int(limit)))
        rows = [dict(r) for r in cur.fetchall()]
        cur.close()
        conn.close()
    except Exception as e:
        logger.error(f"Ошибка списка диалогов ({scope_like}): {e}")
        return []
    dialogs = []
    for r in rows:
        key = r.get('conv_key') or ''
        # Хвост области — собеседник: visitor виджета или id пользователя MAX.
        # Поле называется одинаково, чтобы панель работала с обоими каналами однотипно.
        peer = key.split(':', 2)[2] if key.count(':') >= 2 else ''
        ts = r.get('last_message_at')
        dialogs.append({
            'visitor': peer,
            'code': peer[-4:],
            'mode': r.get('mode') or 'bot',
            'unread': int(r.get('unread_for_owner') or 0),
            'operator_user_id': r.get('operator_user_id'),
            'messages': int(r.get('messages') or 0),
            'title': _short_text(r.get('first_question'), 80) or title_default,
            'last_message': _short_text(r.get('last_message'), 140),
            'last_role': r.get('last_role'),
            # epoch-метка серверного времени — как 'ts' в истории виджета (_with_ts)
            'last_ts': ts.timestamp() if ts else 0,
        })
    return dialogs


def list_widget_conversations(user_id, widget_id, limit=200):
    """Диалоги гостей виджета (только виджеты владельца)."""
    return _list_scope_conversations(user_id, 'wid:%d:%%' % int(widget_id or 0), limit,
                                     'Диалог гостя')


def list_max_conversations(user_id, channel_id, limit=200):
    """Диалоги собеседников MAX: один канал на владельца, у каждого своя лента."""
    return _list_scope_conversations(user_id, 'max:%s:%%' % int(channel_id or 0), limit,
                                     'Диалог в MAX')


def _dialog_payload(user_id, scope, peer, after_id, limit, label):
    """Транскрипт диалога по области (wid:… / max:…). None — ошибка БД.

    after_id — отдать только сообщения новее указанного id (опрос из панели);
    без after_id отдаются последние `limit` сообщений (хвост разговора).
    Область собирается вызывающим из проверенных id: строку от клиента не
    принимаем никогда, иначе ответ уедет в чужой диалог.
    """
    limit = max(1, min(int(limit or 50), 200))
    try:
        conn = get_db_connection()
        cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
        if after_id is not None:
            cur.execute(
                "SELECT id, role, message, created_at FROM chat_history "
                "WHERE user_id = %s AND device_id = %s AND id > %s "
                "ORDER BY id ASC LIMIT %s",
                (user_id, scope, int(after_id), limit + 1),
            )
            rows = [dict(r) for r in cur.fetchall()]
            has_more = len(rows) > limit
            messages = rows[:limit]
        else:
            cur.execute(
                "SELECT id, role, message, created_at FROM chat_history "
                "WHERE user_id = %s AND device_id = %s ORDER BY id DESC LIMIT %s",
                (user_id, scope, limit + 1),
            )
            rows = [dict(r) for r in cur.fetchall()]
            has_more = len(rows) > limit
            messages = list(reversed(rows[:limit]))
        cur.execute(
            "SELECT count(*) AS total FROM chat_history WHERE user_id = %s AND device_id = %s",
            (user_id, scope),
        )
        total = int((cur.fetchone() or {}).get('total') or 0)
        cur.execute(
            "SELECT mode, unread_for_owner, operator_user_id FROM conversations WHERE conv_key = %s",
            (scope,),
        )
        state = cur.fetchone() or {}
        cur.close()
        conn.close()
    except Exception as e:
        logger.error(f"Ошибка транскрипта {label}: {e}")
        return None
    return {
        'visitor': peer,
        'code': (peer or '')[-4:],
        'mode': state.get('mode') or 'bot',
        'unread': int(state.get('unread_for_owner') or 0),
        'operator_user_id': state.get('operator_user_id'),
        'total': total,
        'has_more': has_more,
        'messages': messages,
    }


def get_widget_dialog(user_id, widget_id, visitor, after_id=None, limit=50):
    """Транскрипт одного диалога виджета для панели оператора."""
    scope = 'wid:%d:%s' % (int(widget_id or 0), visitor or '')
    return _dialog_payload(user_id, scope, visitor, after_id, limit,
                           "диалога виджета #%d" % int(widget_id or 0))


def get_max_dialog(user_id, channel_id, max_user_id, after_id=None, limit=50):
    """Транскрипт диалога в MAX: собеседник — пользователь мессенджера."""
    scope = 'max:%s:%s' % (int(channel_id or 0), max_user_id or '')
    return _dialog_payload(user_id, scope, str(max_user_id or ''), after_id, limit,
                           "диалога MAX #%d" % int(channel_id or 0))


def get_max_channel(user_id):
    """Подключение MAX пользователя + счётчик ответов за сегодня."""
    try:
        conn = get_db_connection()
        cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
        cur.execute("""
            SELECT c.*, COALESCE(h.hits, 0) AS today_hits
            FROM max_channels c
            LEFT JOIN max_hits h ON h.channel_id = c.id AND h.day = CURRENT_DATE
            WHERE c.user_id = %s
        """, (user_id,))
        row = cur.fetchone()
        cur.close()
        conn.close()
        return dict(row) if row else None
    except Exception as e:
        logger.error(f"Ошибка получения канала MAX: {e}")
        return None


def get_max_channel_by_hook(hook_key):
    """Канал по ключу вебхука (публичный адрес /max/hook/<ключ>)."""
    if not hook_key or len(hook_key) > 64:
        return None
    try:
        conn = get_db_connection()
        cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
        cur.execute("SELECT * FROM max_channels WHERE hook_key = %s", (hook_key,))
        row = cur.fetchone()
        cur.close()
        conn.close()
        return dict(row) if row else None
    except Exception as e:
        logger.error(f"Ошибка получения канала MAX по ключу: {e}")
        return None


def list_active_max_channels():
    """Все включённые каналы (для супервизора long polling)."""
    try:
        conn = get_db_connection()
        cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
        cur.execute("SELECT * FROM max_channels WHERE active = TRUE")
        rows = [dict(r) for r in cur.fetchall()]
        cur.close()
        conn.close()
        return rows
    except Exception as e:
        logger.error(f"Ошибка списка каналов MAX: {e}")
        return []


def save_max_channel(user_id, token, bot_user_id, bot_name, bot_username,
                     hook_key, hook_secret, daily_limit=200):
    """Создать или обновить подключение MAX (один бот на пользователя)."""
    try:
        conn = get_db_connection()
        cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
        cur.execute("""
            INSERT INTO max_channels
                (user_id, token, bot_user_id, bot_name, bot_username, hook_key, hook_secret, daily_limit)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (user_id) DO UPDATE SET
                token = EXCLUDED.token,
                bot_user_id = EXCLUDED.bot_user_id,
                bot_name = EXCLUDED.bot_name,
                bot_username = EXCLUDED.bot_username,
                daily_limit = EXCLUDED.daily_limit
            RETURNING *
        """, (user_id, token, bot_user_id, bot_name, bot_username, hook_key, hook_secret, int(daily_limit)))
        row = dict(cur.fetchone())
        conn.commit()
        cur.close()
        conn.close()
        logger.info(f"MAX-канал сохранён для пользователя {user_id} (бот @{bot_username})")
        return True, row
    except Exception as e:
        logger.error(f"Ошибка сохранения канала MAX: {e}")
        return False, None


_MAX_COLS = {'daily_limit', 'active', 'mode', 'bot_name', 'bot_username', 'token',
             'greeting'}


def update_max_channel(user_id, fields):
    """Точечное обновление своего канала MAX (только белые колонки)."""
    fields = {k: v for k, v in fields.items() if k in _MAX_COLS}
    if not fields:
        return False
    try:
        sets = ', '.join(f"{k} = %s" for k in fields)
        vals = list(fields.values()) + [user_id]
        conn = get_db_connection()
        cur = conn.cursor()
        cur.execute(f"UPDATE max_channels SET {sets} WHERE user_id = %s", vals)
        changed = cur.rowcount > 0
        conn.commit()
        cur.close()
        conn.close()
        return changed
    except Exception as e:
        logger.error(f"Ошибка обновления канала MAX: {e}")
        return False


def delete_max_channel(user_id):
    """Удалить подключение MAX (счётчики обращений удаляются каскадом)."""
    try:
        conn = get_db_connection()
        cur = conn.cursor()
        cur.execute("DELETE FROM max_channels WHERE user_id = %s", (user_id,))
        deleted = cur.rowcount > 0
        conn.commit()
        cur.close()
        conn.close()
        return deleted
    except Exception as e:
        logger.error(f"Ошибка удаления канала MAX: {e}")
        return False


def max_consume(channel_id):
    """Атомарно снять единицу дневного лимита канала. False — лимит исчерпан."""
    try:
        conn = get_db_connection()
        cur = conn.cursor()
        cur.execute("""
            INSERT INTO max_hits (channel_id, day, hits)
            VALUES (%s, CURRENT_DATE, 1)
            ON CONFLICT (channel_id, day) DO UPDATE
                SET hits = max_hits.hits + 1
            WHERE max_hits.hits < (SELECT daily_limit FROM max_channels WHERE max_channels.id = %s)
        """, (channel_id, channel_id))
        consumed = cur.rowcount > 0
        if consumed:
            cur.execute(
                "UPDATE max_channels SET total_requests = total_requests + 1, "
                "last_used_at = CURRENT_TIMESTAMP WHERE id = %s",
                (channel_id,),
            )
        conn.commit()
        cur.close()
        conn.close()
        return consumed
    except Exception as e:
        logger.error(f"Ошибка учёта обращений MAX: {e}")
        return False

# === Заявки с сайта (форма обратной связи на страницах тарифов и лендинге) ===
# Публичная форма не требует логина: заявка сохраняется здесь ДО попытки отправить
# письмо, поэтому сбой SMTP не теряет обращение. Отправка — mailer.send_lead_mail(),
# результат (mail_sent/mail_error) виден админу в /admin → «Заявки».

def init_leads():
    """Таблица заявок с сайта (создаётся из init_db)."""
    try:
        conn = get_db_connection()
        cur = conn.cursor()
        cur.execute("""
            CREATE TABLE IF NOT EXISTS leads (
                id SERIAL PRIMARY KEY,
                name VARCHAR(120) NOT NULL,
                phone VARCHAR(40) DEFAULT '',
                email VARCHAR(120) DEFAULT '',
                messenger VARCHAR(120) DEFAULT '',
                message TEXT NOT NULL,
                source VARCHAR(120) DEFAULT '',
                page VARCHAR(200) DEFAULT '',
                ip VARCHAR(64) DEFAULT '',
                user_agent VARCHAR(300) DEFAULT '',
                mail_sent BOOLEAN DEFAULT FALSE,
                mail_error TEXT DEFAULT '',
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        cur.execute("CREATE INDEX IF NOT EXISTS leads_created_idx ON leads (created_at DESC)")
        conn.commit()
        cur.close()
        conn.close()
        logger.info("Таблица заявок с сайта инициализирована")
        return True
    except Exception as e:
        logger.error(f"Ошибка инициализации таблицы заявок: {e}")
        return False


def save_lead(name, message, phone='', email='', messenger='', source='', page='', ip='', user_agent=''):
    """Сохранить заявку с сайта. Возвращает (успех, id заявки или None)."""
    try:
        conn = get_db_connection()
        cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
        cur.execute("""
            INSERT INTO leads (name, phone, email, messenger, message, source, page, ip, user_agent)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
            RETURNING id
        """, (name, phone, email, messenger, message, source, page, ip, user_agent))
        lead_id = cur.fetchone()['id']
        conn.commit()
        cur.close()
        conn.close()
        logger.info(f"📨 Заявка с сайта #{lead_id} сохранена ({name}, источник: {source or '—'})")
        return True, lead_id
    except Exception as e:
        logger.error(f"Ошибка сохранения заявки: {e}")
        return False, None


def set_lead_mail_result(lead_id, sent, error=''):
    """Отметить результат отправки письма по заявке (для админки и повторной отправки)."""
    try:
        conn = get_db_connection()
        cur = conn.cursor()
        cur.execute("UPDATE leads SET mail_sent = %s, mail_error = %s WHERE id = %s",
                    (bool(sent), str(error or '')[:500], int(lead_id)))
        conn.commit()
        cur.close()
        conn.close()
        return True
    except Exception as e:
        logger.error(f"Ошибка отметки отправки заявки: {e}")
        return False


def list_leads(limit=200):
    """Заявки с сайта: свежие сверху (для админки)."""
    try:
        conn = get_db_connection()
        cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
        cur.execute("SELECT * FROM leads ORDER BY created_at DESC, id DESC LIMIT %s", (int(limit),))
        rows = [dict(r) for r in cur.fetchall()]
        cur.close()
        conn.close()
        return rows
    except Exception as e:
        logger.error(f"Ошибка чтения заявок: {e}")
        return []


def count_leads():
    """Сколько заявок с сайта всего (счётчик на вкладке админки)."""
    try:
        conn = get_db_connection()
        cur = conn.cursor()
        cur.execute("SELECT COUNT(*) FROM leads")
        total = cur.fetchone()[0]
        cur.close()
        conn.close()
        return int(total)
    except Exception as e:
        logger.error(f"Ошибка подсчёта заявок: {e}")
        return 0


def delete_lead(lead_id):
    """Удалить заявку (админка)."""
    try:
        conn = get_db_connection()
        cur = conn.cursor()
        cur.execute("DELETE FROM leads WHERE id = %s", (int(lead_id),))
        removed = cur.rowcount > 0
        conn.commit()
        cur.close()
        conn.close()
        return removed
    except Exception as e:
        logger.error(f"Ошибка удаления заявки: {e}")
        return False
