# Развёртывание на Render Free

Приложение FastAPI работает на Render Free. Neon PostgreSQL 18 хранит очередь, черновики и результаты обработки. Cloudflare Worker каждые 20 минут отправляет подписанный `POST /internal/tick`. Приложение сохраняет идентификатор сигнала и выполняет ограниченную порцию задач. Приватное хранилище S3 содержит изображения и архивы. [Архитектура профиля](adr/20261201-0006-render-and-durable-services.md), [копирование](operations.md), [S3 для изображений](integrations.md#приватный-s3-для-изображений)

Эта инструкция описывает прежний профиль с параметрами окружения. Для чистой установки на Render Free запустите локальный мастер. Шаги 1–5 относятся к вашему сервису. После диагностики приведена история испытаний прежних версий. [Мастер установки](installation.md#развёртывание-на-render-free)

Для проверки двух согласований используйте новую публикацию из подключённого источника. До согласования проверьте отсутствие расходов на неё. После согласования оригинала проверьте автора, литературную оценку, фактчекинг и переводы. Убедитесь, что черновик ждёт решения о выпуске. Для этого изменения достаточно существующей схемы и прав на подготовку внешних материалов. [Два согласования](adr/20261216-0068-external-original-approval.md)

## 1. Подготовить окружение

Согласуйте ревизию кода, ветку Neon и сервис Render. Для проверки миграций используйте отдельную базу PostgreSQL 18. Для рабочего запуска нужны Render Free Web Service и Cloudflare Workers Free. Установите Python 3.12 и `uv`. Выполняйте команды из корня репозитория. [Локальная разработка](development.md)

```sh
uv sync --locked --python 3.12
```

| Где | Имя | Значение |
| --- | --- | --- |
| Локальный `.env.neon` | `AELEV_MEDIA_DATABASE_URL` | Прямой URL Neon для владельца схемы. Используется при миграциях. |
| Локальный `.env.render`, Render → Environment | `AELEV_MEDIA_DATABASE_URL` | Прямой URL той же базы для `aelev_media_app`. Используется веб-сервисом. |
| Локальный `.env`, Render → Environment, Cloudflare → Variables and Secrets | `AELEV_MEDIA_TICK_SECRET` | Один общий секрет для конкретного окружения. В Cloudflare тип **Secret**. |
| Cloudflare → Variables and Secrets | `AELEV_MEDIA_TICK_URL` | Публичный HTTPS-адрес Render с точным путём `/internal/tick`. Тип **Text**. |

Локальные файлы с реквизитами исключены из Git. Для создания `.env.neon` с правами `0600` используйте команду ниже, затем впишите URL после знака `=`. Если секрет планировщика уже есть, сохраните его значение. Для нового окружения создайте случайную строку, например `openssl rand -hex 32`, и сохраните её в защищённом локальном файле или менеджере паролей. В панели провайдера вставляйте только значение переменной.

```sh
if [ ! -e .env.neon ]; then
  (umask 077; printf 'AELEV_MEDIA_DATABASE_URL=\n' > .env.neon)
fi
git check-ignore .env .env.neon .env.render
```

## 2. Создать схему и роль в Neon PostgreSQL 18

В консоли Neon откройте **Connect**, выберите тестовую ветку, базу и роль владельца схемы. Выключите **Connection pooling** и скопируйте полный `postgresql://…` с параметрами TLS. Вставьте его в `.env.neon`. Запуск ниже создаёт схему `aelev_media`, роль `aelev_media_app` с правом входа и записывает её URL в `.env.render` с правами `0600`. Команда предназначена для первичной настройки. Если схема и роль уже подготовлены, используйте их существующие реквизиты и переходите к миграциям. [Подключение Neon](https://neon.com/docs/connect/connect-from-any-app), [роли Neon](https://neon.com/docs/manage/roles)

```sh
env -u AELEV_MEDIA_DATABASE_URL uv run --locked --env-file .env.neon python - <<'PY'
import os
import secrets
from pathlib import Path

import psycopg
from psycopg import sql
from sqlalchemy.engine import make_url

field = 'AELEV_MEDIA_DATABASE_URL'
owner = make_url(os.environ[field])
app_file = Path('.env.render')
if owner.drivername != 'postgresql' or (owner.host or '').split('.', 1)[0].endswith('-pooler'):
    raise SystemExit('Укажите прямой URL PostgreSQL из Neon Connect.')
if owner.query.get('sslmode') not in {'require', 'verify-ca', 'verify-full'}:
    raise SystemExit('Сохраните параметры TLS из Neon Connect.')
if app_file.exists() or app_file.is_symlink():
    raise SystemExit('Файл .env.render уже есть. Проверьте состояние схемы и роли в Neon.')

password = secrets.token_urlsafe(36)
app = owner.set(username='aelev_media_app', password=password).difference_update_query(['options'])
try:
    with psycopg.connect(os.environ[field], connect_timeout=10) as conn:
        database, major, database_owner = conn.execute('''
            SELECT current_database(), current_setting('server_version_num')::int / 10000,
                   pg_get_userbyid(datdba) = current_user
            FROM pg_database WHERE datname = current_database()
        ''').fetchone()
        if major != 18 or not database_owner:
            raise SystemExit('Для первичной настройки нужен владелец выделенной базы PostgreSQL 18.')
        schema_exists, role_exists = conn.execute('''
            SELECT to_regnamespace('aelev_media') IS NOT NULL,
                   EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'aelev_media_app')
        ''').fetchone()
        if schema_exists or role_exists:
            raise SystemExit('Схема или роль уже существует. Используйте действующее подключение.')
        conn.execute('CREATE SCHEMA aelev_media')
        conn.execute('REVOKE ALL ON SCHEMA aelev_media FROM PUBLIC')
        conn.execute(sql.SQL('''
            CREATE ROLE aelev_media_app LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE
            NOINHERIT NOREPLICATION NOBYPASSRLS PASSWORD {}
        ''').format(sql.Literal(password)))
        conn.execute(sql.SQL('GRANT CONNECT ON DATABASE {} TO aelev_media_app').format(sql.Identifier(database)))
        conn.execute('GRANT USAGE ON SCHEMA aelev_media TO aelev_media_app')
        conn.execute(sql.SQL('''
            ALTER ROLE aelev_media_app IN DATABASE {} SET search_path TO aelev_media, pg_catalog
        ''').format(sql.Identifier(database)))
        fd = os.open(app_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, 'w') as output:
            output.write('# Render → Environment Variables\n')
            output.write(f'{field}={app.render_as_string(hide_password=False)}\n')
            output.flush()
            os.fsync(output.fileno())
except psycopg.Error as error:
    raise SystemExit(f'Не удалось подготовить Neon. SQLSTATE {error.sqlstate or "не указан"}.') from None
print('Схема и роль созданы. Строка подключения приложения записана в .env.render.')
PY
```

Neon принимает пароль при создании SQL-роли через TLS. При прерванной настройке сначала проверьте наличие схемы и роли в Neon. Сохраните уже выданную строку подключения приложения, чтобы повторная настройка использовала действующий пароль. [Условия создания ролей](https://neon.com/docs/manage/roles)

### Применить миграции и выдать права на таблицы

Выполните команды из согласованной ревизии. Перед обновлением проверьте копию и испытайте миграцию на отдельной базе. Для миграции используйте прямое подключение владельца к нужной ветке Neon. Сохраните параметры TLS. Команда задаёт `search_path`, проверяет схему и запускает Alembic. [Подключения Neon](https://neon.com/docs/connect/choose-connection), [восстановление](operations.md#проверка-и-восстановление)

Перед отправкой изменений в `main` проверьте режим выкладки в карточке сервиса Render. Если Render запускает выкладку при коммите, примените миграцию до отправки изменений. Проверьте права роли приложения до отправки. При ручной выкладке выполните эти действия до команды **Deploy latest commit**.

Миграция `0041_editorial_link_intake` разрешает сохранять ссылку Telegram без номера события вебхука. Миграция сохраняет прежние пересылки. После приёма новой ссылки прямой откат миграции завершится ошибкой, если у записи нет номера события. Перед выводом версии проверьте резервную копию. При возврате версии восстановите копию в отдельной базе и сверьте новые записи и попытки отправки. [Восстановление](operations.md#проверка-и-восстановление)

```sh
env -u AELEV_MEDIA_DATABASE_URL uv run --locked --env-file .env.neon python - <<'PY'
import os

import psycopg
from alembic import command
from alembic.config import Config
from alembic.util.exc import CommandError
from sqlalchemy.engine import make_url
from sqlalchemy.exc import SQLAlchemyError

field = 'AELEV_MEDIA_DATABASE_URL'
owner = make_url(os.environ[field])
if owner.drivername != 'postgresql' or (owner.host or '').split('.', 1)[0].endswith('-pooler'):
    raise SystemExit('Для миграции нужен прямой URL PostgreSQL.')
if owner.query.get('sslmode') not in {'require', 'verify-ca', 'verify-full'}:
    raise SystemExit('Сохраните параметры TLS из Neon Connect.')
scoped = owner.update_query_dict({'options': '-csearch_path=aelev_media,pg_catalog'})
os.environ[field] = scoped.render_as_string(hide_password=False)
try:
    with psycopg.connect(os.environ[field], connect_timeout=10) as conn:
        scope = conn.execute('''
            SELECT current_schema(), current_setting('server_version_num')::int / 10000,
                   pg_get_userbyid(nspowner) = current_user
            FROM pg_namespace WHERE nspname = current_schema()
        ''').fetchone()
        if scope != ('aelev_media', 18, True):
            raise SystemExit('Миграции ожидают владельца схемы aelev_media на PostgreSQL 18.')
    config = Config('alembic.ini')
    command.upgrade(config, 'head')
    command.check(config)
    with psycopg.connect(os.environ[field], connect_timeout=10) as conn:
        revision = conn.execute('SELECT version_num FROM alembic_version').fetchall()
    print('Ревизии Alembic:', ', '.join(row[0] for row in revision))
except (psycopg.Error, SQLAlchemyError, CommandError):
    raise SystemExit('Миграция не завершилась. Проверьте схему и роль владельца.') from None
PY
```

При первом запуске предоставьте роли `aelev_media_app` доступ к таблицам приложения. Для первоначальной настройки пилота владелец применял следующий SQL через `psql` с прямым подключением к новой схеме. При обновлении существующей базы сохраните выданные права. Добавьте только права, которые нужны приложению на новых таблицах или полях.

```sql
SELECT format('GRANT SELECT, INSERT, UPDATE, DELETE ON %I.%I TO aelev_media_app', schemaname, tablename)
FROM pg_tables
WHERE schemaname = 'aelev_media' AND tablename <> 'alembic_version'
\gexec
```

После применения `0055_ranked_external_release` к существующей базе выдайте приложению права на таблицу отбора.

```sql
GRANT SELECT, INSERT, UPDATE ON aelev_media.publication_external_plan TO aelev_media_app;
```

Для удаления черновиков и источников приложение освобождает места в медиаплане. Если роль приложения получила только указанные выше права, разрешите ей удалять записи плана. PostgreSQL проверяет это право даже при отсутствии записей для черновика. Запрос после `GRANT` должен вернуть `true`.

```sql
GRANT DELETE ON aelev_media.publication_external_plan TO aelev_media_app;
SELECT has_table_privilege('aelev_media_app', 'aelev_media.publication_external_plan', 'DELETE');
```

После миграции `0078_development_cover` выдайте роли приложения права на чтение и замену обложки. Для отдельной роли резервного копирования выполните также вторую команду.

```sql
GRANT SELECT, UPDATE ON aelev_media.editorial_development_cover TO aelev_media_app;
GRANT SELECT ON aelev_media.editorial_development_cover TO aelev_media_backup;
```

Для автоматической подготовки внешних постов примените миграцию `0080_external_preparation` перед запуском новой версии. Она добавляет три поля в `editorial_selections`. Существующие рекомендации сохраняются. Если роль приложения имеет только `SELECT` и `INSERT` для этой таблицы, владелец схемы разрешает изменение только новых полей.

```sql
GRANT UPDATE (progress, preparation_job_id, draft_id) ON aelev_media.editorial_selections TO aelev_media_app;
```

Перед выкладкой проверьте права роли приложения. Запрос должен вернуть три строки со значением `true` в столбце `can_update`.

```sql
SELECT column_name,
       has_column_privilege('aelev_media_app', 'aelev_media.editorial_selections',
                            column_name, 'UPDATE') AS can_update
FROM information_schema.columns
WHERE table_schema = 'aelev_media' AND table_name = 'editorial_selections'
  AND column_name IN ('progress', 'preparation_job_id', 'draft_id')
ORDER BY column_name;
```

После появления данных подготовки миграция блокирует откат схемы. Для возврата предыдущего приложения сохраните новые поля и задания.

После обновления откройте **Внешние источники → Диагностика и опрос**. Дождитесь очередного чтения. Проверьте дату и результат опроса. Для включённых публичных источников приложение само обновит настройки обработки. В **Журнале отбора** проверьте решения по свежим материалам с текстом. [Подключение источника](source-registry.md#интерфейс-редактора)

Для проверки удаления без изменения данных откройте **Посты**. Найдите черновик, который редактор изменил после публикации. Нажмите **Удалить** возле заголовка. В окне подтверждения проверьте заголовок и нажмите **Отмена**. Убедитесь, что черновик остался в списке, а прежняя публикация доступна в ленте.

Перед запуском литературной проверки примените миграцию `0079_story_review`. Она добавляет столбец в таблицу `editorial_development_proposals`. Существующие права на таблицу сохраняются. После записи данных проверки откат миграции заблокирован. [Настройки трёх моделей](integrations.md)

После миграции `0059_environment_installation` дайте роли веб-сервиса доступ на чтение таблицы настроек. Для сохранения настроек разрешите изменение двух полей.

```sql
GRANT SELECT ON aelev_media.installation_bindings TO aelev_media_app;
GRANT UPDATE (configuration, version) ON aelev_media.installation_bindings TO aelev_media_app;
```

После миграций очереди разработки и дневного расписания выдайте роли приложения права на новые таблицы.

```sql
GRANT SELECT, INSERT ON aelev_media.publication_development_platform_releases TO aelev_media_app;
GRANT SELECT, INSERT, UPDATE, DELETE ON aelev_media.publication_day_slots TO aelev_media_app;
```

Если резервные копии создаёт роль `aelev_media_backup`, дайте ей право читать обе таблицы.

```sql
GRANT SELECT ON aelev_media.publication_development_platform_releases, aelev_media.publication_day_slots TO aelev_media_backup;
```

После миграции `0063_publication_variants` разрешите приложению сохранять и согласовывать короткие тексты для площадок.

```sql
GRANT SELECT, INSERT, UPDATE ON aelev_media.publication_variants TO aelev_media_app;
```

Если резервные копии создаёт роль `aelev_media_backup`, разрешите ей читать эти тексты.

```sql
GRANT SELECT ON aelev_media.publication_variants TO aelev_media_backup;
```

После миграции `0064_own_release_requests` разрешите приложению хранить запросы выпуска собственных постов. Если копии создаёт роль `aelev_media_backup`, выполните также вторую команду.

```sql
GRANT SELECT, INSERT, UPDATE, DELETE ON aelev_media.publication_own_requests TO aelev_media_app;
GRANT SELECT ON aelev_media.publication_own_requests TO aelev_media_backup;
```

Перед выкладкой примените миграции с `0065_own_draft_removal` по `0067_control_rejection` от имени владельца таблиц. Они добавляют поля в `editorial_drafts`, `publication_platforms` и `publication_control_attempts`. Приложение использует существующие права на эти таблицы. У прежних контрольных попыток поле причины отказа остаётся пустым.

Перед выкладкой выборочного повтора примените миграцию `0068_delivery_rejection`. Она добавляет причину отказа в таблицы обычных отправок и их наблюдений. Поле `retry_not_before` хранит срок, до которого площадка запретила повтор. У прежних записей причина неизвестна. Такие записи проходят прежнюю сверку.

Затем примените миграцию `0069_development_channels`. Она добавляет в `editorial_drafts` список каналов, которые редактор исключил для новости разработки. У существующих новостей список пуст. Роль приложения использует действующие права на таблицу.

Для общей проверки адаптеров перейдите с `0071_retire_whapi` на `0072_prepared_media_reference`. LinkedIn сохраняет ID загруженного изображения в `publication_automatic_attempts` между запусками очереди. У прежних попыток поле пустое. Роль приложения и роль копирования используют существующие права на таблицу.

Проверьте строку подключения `aelev_media_app` до выкладки. Команда читает версию, схему, имя роли и проверяет чтение таблиц очереди. Ожидаются PostgreSQL 18, схема `aelev_media` и роль `aelev_media_app`. Права создания объектов схемы и чтения `alembic_version` должны быть недоступны роли приложения.

```sh
env -u AELEV_MEDIA_DATABASE_URL uv run --locked --env-file .env.render python - <<'PY'
import os

import psycopg
from psycopg import sql

try:
    with psycopg.connect(os.environ['AELEV_MEDIA_DATABASE_URL'], connect_timeout=7) as conn:
        conn.execute('SET TRANSACTION READ ONLY')
        print(conn.execute('''
            SELECT current_setting('server_version'), current_schema(), current_user,
                   has_schema_privilege(current_user, 'aelev_media', 'CREATE'),
                   has_table_privilege(current_user, 'aelev_media.alembic_version', 'SELECT')
        ''').fetchone())
        for table in ('jobs', 'job_attempts', 'inbound_events', 'inbound_tick_batches'):
            conn.execute(sql.SQL('SELECT * FROM {} LIMIT 0').format(sql.Identifier(table)))
except psycopg.Error as error:
    raise SystemExit(f'Роль приложения не прошла проверку. SQLSTATE {error.sqlstate or "не указан"}.') from None
PY
```

## 3. Развернуть Web Service в Render

1. В Render выберите **New → Web Service**. Подключите GitHub-репозиторий и ветку согласованной ревизии. Выберите **Docker** и инстанс **Free**. Для развёртывания по [Blueprint](../render.yaml) репозиторий задаёт проверку `/healthz` и выключает автоматическую выкладку. [Web Services](https://render.com/docs/web-services), [Blueprint](https://render.com/docs/blueprint-spec)
2. В **Environment** укажите `AELEV_MEDIA_DATABASE_URL` из `.env.render` и `AELEV_MEDIA_TICK_SECRET` из `.env`. Проверьте настройки нужного Web Service. Примените согласованную ревизию с помощью **Manual Deploy**. Проверьте SHA в журнале выкладки. Настройки OpenAI, изображений и копирования приведены в отдельных разделах. [Переменные Render](https://render.com/docs/configure-environment-variables), [выкладка Render](https://render.com/docs/deploys), [OpenAI](integrations.md#ии-и-доказательства), [S3 для изображений](integrations.md#приватный-s3-для-изображений), [копирование](operations.md)
3. В **Health Check Path** укажите `/healthz`. Запрос к `/readyz` проверяет готовность базы. Веб-сервис слушает порт из системной переменной Render `PORT`. При её отсутствии [Dockerfile](../Dockerfile) использует `8000`, а [Blueprint](../render.yaml) использует `10000`. Прикладные переменные используют префикс `AELEV_MEDIA_`. [Проверки состояния](https://render.com/docs/health-checks), [порт веб-сервиса](https://render.com/docs/web-services#port-binding)
4. Откройте публичный HTTPS-адрес после статуса **Live** и выполните проверки ниже. Оба эндпоинта должны вернуть HTTP `200`. Публичный `GET /` или `HEAD /` получает `404`, поскольку приложение обслуживает маршруты API. [Диагностика](#диагностика)

```sh
render_url='https://<render-service>.onrender.com'
curl -fsS "$render_url/healthz"
curl -fsS "$render_url/readyz"
```

### Подключить редакторского бота Telegram

До подключения бота выполните миграции согласованной версии. Проверьте доступ роли приложения к таблицам бота. Панель доступна по адресу `/manage`. Для первого входа подготовьте учётную запись администратора. [Учётные записи](development.md#учётные-записи-и-входящие-события-sec-02)

Укажите в Render имя через `AELEV_MEDIA_EDITORIAL_BOT_USERNAME` и токен через `AELEV_MEDIA_EDITORIAL_BOT_TOKEN`. Создайте отдельный секрет для `AELEV_MEDIA_EDITORIAL_BOT_WEBHOOK_SECRET`. Секрет редакции должен отличаться от `AELEV_MEDIA_TELEGRAM_WEBHOOK_SECRET`, который использует вход источников.

Проверьте `getWebhookInfo` у бота редакции. Через `setWebhook` задайте URL приложения с путём `/webhooks/telegram-editorial`. Укажите секрет через `secret_token` и список событий `["message", "callback_query"]` через `allowed_updates`. Проверьте URL повторной командой `getWebhookInfo`. [Telegram Bot API](https://core.telegram.org/bots/api#setwebhook)

Запустите команду регистрации меню в окружении бота. Она задаёт начальную команду для личных чатов. После входа бот регистрирует команды для роли пользователя. Для встроенных форм и защищённой ссылки установки пароля бот использует `AELEV_MEDIA_PUBLIC_URL` или `RENDER_EXTERNAL_URL`. Задайте `AELEV_MEDIA_PUBLIC_URL`, если для этой ссылки нужен другой HTTPS-адрес. [Регистрация команд](https://core.telegram.org/bots/api#setmycommands), [адрес Render](https://render.com/docs/environment-variables)

```sh
uv run --locked python -m aelev_media_engine.editorial_bot.menu
```

Откройте **Настройки → Пользователи** в веб-панели. Создайте приглашение для редактора. Откройте приглашение в личном чате с ботом. Нажмите **Start**. Проверьте, что системная кнопка **Меню** открывает разделы редакции. [Команды редактора](editorial-drafts.md#работа-редактора-в-telegram)

### Настроить приглашения по email

Откройте **Environment** сервиса Render. Возьмите параметры подключения у администратора SMTP-сервера.

| Переменная | Значение |
| --- | --- |
| `AELEV_MEDIA_SMTP_HOST` | Имя SMTP-сервера, например `smtp.example.org` |
| `AELEV_MEDIA_SMTP_PORT` | Порт SMTP-сервера |
| `AELEV_MEDIA_SMTP_SECURITY` | `starttls` для STARTTLS или `tls` для TLS с начала соединения |
| `AELEV_MEDIA_SMTP_USERNAME` | Имя пользователя SMTP |
| `AELEV_MEDIA_SMTP_PASSWORD` | Пароль SMTP |
| `AELEV_MEDIA_EMAIL_FROM` | Адрес отправителя, разрешённый SMTP-сервером |

Если сервер допускает отправку без входа, оставьте имя пользователя и пароль пустыми. Приложение использует STARTTLS по умолчанию. Если порт не задан, STARTTLS использует `587`, а TLS с начала соединения использует `465`. Для ссылок приложение берёт адрес из `AELEV_MEDIA_PUBLIC_URL` или `RENDER_EXTERNAL_URL`.

Бесплатный Render блокирует исходящие соединения на портах `25`, `465` и `587`. Укажите порт, который поддерживает ваш SMTP-сервер и разрешает Render, например `2525`. [Ограничения SMTP на Render](https://render.com/articles/can-i-send-email-over-smtp-from-render)

После выкладки создайте тестового пользователя в панели и задайте пароль. Сверьте логин, роли и адрес входа в письме. Войдите с назначенным паролем и откройте `/manage/profile`. Отдельно запросите доступ у бота и проверьте уведомление с назначенными ролями. [Доступ к панели и боту](editorial-drafts.md#доступ-к-панели-и-боту)

## 4. Настройка планировщика через Workers Free

Подготовьте Worker до развёртывания Render. Включите расписание после миграций и ответа HTTP `200` на `/readyz`. Для HTTPS-запроса Worker использует `AELEV_MEDIA_TICK_URL` и `AELEV_MEDIA_TICK_SECRET`. Отдельно проверьте приватное хранилище и восстановление копии. [Проверка S3](operations.md#проверка-и-восстановление)

1. В **Workers & Pages → Create application** создайте Worker по шаблону **Hello World** с именем `aelev-media-engine-tick`. Нажмите **Deploy**. [Создание Worker](https://developers.cloudflare.com/workers/get-started/dashboard/)
2. В **Settings → Variables and Secrets** добавьте `AELEV_MEDIA_TICK_URL` как **Text**. Используйте `https://<render-service>.onrender.com/internal/tick` без завершающего `/` и параметров. Добавьте `AELEV_MEDIA_TICK_SECRET` как **Secret** с тем же значением, что в Render. Сохраните изменения через **Deploy**. [Переменные и секреты Worker](https://developers.cloudflare.com/workers/configuration/secrets/)
3. В **Edit code** замените шаблон полным содержимым [worker.mjs](../deploy/cloudflare/worker.mjs) и нажмите **Deploy**. В **Settings → Domains & Routes** отключите `workers.dev` и **Version URLs**, если они включены. Плановый запуск использует обработчик `scheduled`. [Редактор Worker](https://developers.cloudflare.com/workers/versions-and-deployments/gradual-deployments/), [маршрут workers.dev](https://developers.cloudflare.com/workers/configuration/routing/workers-dev/), [Version URLs](https://developers.cloudflare.com/workers/versions-and-deployments/version-urls/#enable-or-disable-version-urls)
4. Откройте **Settings → Triggers → Cron Triggers** и добавьте `*/20 * * * *`. Это три запуска в час по UTC. Распространение настройки может занять до 15 минут. При поставке через Wrangler расписание и отключённые публичные маршруты уже заданы в [wrangler.toml](../deploy/cloudflare/wrangler.toml). [Cron Triggers](https://developers.cloudflare.com/workers/configuration/cron-triggers/)
5. Проверьте **Cron Events** и **Workers Logs**. Запись `aelev_tick` со статусом `processed` подтверждает ответ приложения. Для пустой очереди ожидается `claimed=0`. Повтор сигнала с тем же идентификатором возвращает `duplicate`. [История запусков](https://developers.cloudflare.com/workers/configuration/cron-triggers/#view-past-events), [Workers Logs](https://developers.cloudflare.com/workers/observability/logs/workers-logs/)

При ответе Render `503` или обрыве соединения Worker делает до двух повторов. Базовые паузы — 2 и 8 секунд. Если сервер вернул `Retry-After` в секундах, Worker ждёт указанный остаток аренды, когда он длиннее базовой паузы. Повтор выполняется, если ожидание помещается в общий тайм-аут. Для всех попыток одного момента Cron сохраняется `X-AELEV-Tick-ID`, а время и подпись создаются заново. Общий тайм-аут остаётся 150 секунд. В журнале успешного запуска поле `attempts` показывает число фактических попыток. [Лимиты Workers](https://developers.cloudflare.com/workers/platform/limits/)

## 5. Проверить контрольную задачу

Поставьте задачу вскоре после подтверждённого сигнала. Это проверит почти полное ожидание очередного 20-минутного интервала. Для измерения холодного старта используйте отдельный прогон с подтверждённым простоем Render и зафиксированным временем пробуждения. [Условия простоя Render Free](https://render.com/docs/free)

```sh
probe_key="int05-$(date -u +%Y%m%dT%H%M%SZ)"
probe_id=$(env -u AELEV_MEDIA_DATABASE_URL uv run --locked --env-file .env.render \
  python -m aelev_media_engine enqueue-probe --key "$probe_key" | \
  python3 -c 'import json, sys; print(json.load(sys.stdin)["id"])')
due_at=$(env -u AELEV_MEDIA_DATABASE_URL uv run --locked --env-file .env.render \
  python - "$probe_id" <<'PY'
import os
import sys
from datetime import timezone

import psycopg

with psycopg.connect(os.environ['AELEV_MEDIA_DATABASE_URL']) as conn:
    conn.execute('SET TRANSACTION READ ONLY')
    due = conn.execute('SELECT available_at FROM jobs WHERE id = %s', (sys.argv[1],)).fetchone()[0]
    print(due.astimezone(timezone.utc).isoformat())
PY
)
printf 'Job ID %s\nСрок UTC %s\n' "$probe_id" "$due_at"
```

Зафиксируйте `due_at` и дождитесь планового сигнала. Проверьте журнал Worker и результат именно контрольной задачи. Счётчики порции также включают другие задачи. Измеритель читает время первой попытки из PostgreSQL и возвращает JSON. Код `0` означает успешную задачу со стартом не позже 25 минут. Код `1` сообщает о невыполненном критерии. Код `2` сообщает об ошибке чтения или отсутствии задачи.

```sh
env -u AELEV_MEDIA_DATABASE_URL uv run --locked --env-file .env.render \
  python -m aelev_media_engine.render_pilot "$probe_id" --due-at "$due_at"
```

В протоколе сохраните ревизию, часовой пояс, `job_id`, плановое время Worker, первое принятое событие этой порции, исходный `due_at`, начало первой попытки, итог задачи и задержку. Сопоставьте запись `aelev_tick` и `inbound_events` по идентификатору сигнала. В PostgreSQL время хранится в UTC. [Контракт подписанного сигнала](development.md#учётные-записи-и-входящие-события-sec-02)

## Проверка веб-панели после выкладки

1. В разделе **Events** сервиса Render сравните идентификатор коммита со значением `git rev-parse origin/main`. Дождитесь состояния **Live** нужной ревизии.
2. Проверьте `GET /healthz` и `GET /readyz`. Оба запроса должны вернуть HTTP `200`.
3. Войдите в веб-панель. Откройте **Диагностика и опрос** в карточке внешнего источника или **Разрешения и диагностика** в карточке репозитория. Сверьте время последнего чтения и состояние последнего задания.
4. Откройте **Журнал отбора**, **Медиаплан**, **Отчёты** и **Состояние системы**. Проверьте списки и переходы по страницам. Администратор дополнительно проверяет аудит и сведения о сеансах в разделе **Настройки → Пользователи**.
5. Проверьте предварительный расчёт через `GET /api/v1/sources/{раздел}/{id}/removal`. Сверьте число опубликованных и неопубликованных постов. Завершите проверку без удаления.

Для проверки отмены отправок и удаления используйте изолированную базу и [сценарии приёмки](release-acceptance.md#управление-редакцией-и-удаление-источников).

## Диагностика

| Симптом | Что проверить |
| --- | --- |
| `/` возвращает `404` | Используйте `/healthz` как **Health Check Path**, а `/readyz` для проверки базы. |
| `/healthz` возвращает `200`, `/readyz` возвращает `503` | Сначала повторите проверку входа через `.env.render`. Сверьте версию Alembic и права на таблицы. Если локальная проверка проходит, проверьте в **Events** активный деплой и применённую конфигурацию сервиса. `AELEV_MEDIA_DATABASE_URL` должен указывать на `aelev_media_app`; эффективная схема — `aelev_media`. Значение из `.env.neon` использует роль владельца, у которой схема выбирается только на время миграции. В пилоте после обновления переменной потребовалось повторное развёртывание. |
| `tick_http_404` | Проверьте точный URL `/internal/tick`, ревизию с SEC-02 и наличие `AELEV_MEDIA_TICK_SECRET` в запущенном экземпляре Render. |
| `missing_tick_secret` или `tick_http_401` | Проверьте привязку типа **Secret** в активной версии Worker и совпадение значения с Render. |
| `tick_http_503` | Сверьте запись `inbound_events`, `inbound_tick_batches.completed_at`, оставшийся лимит `jobs_left` и срок аренды `lease_expires_at`. Повторите тот же идентификатор с актуальным временем и подписью. Возвращённый `duplicate` подтверждает завершённую порцию либо сигнал, принятый до миграции. |
| `tick_request_failed` | Проверьте доступность Render, время от сигнала до ответа и журнал вызова Worker. Затем проверьте наличие идентификатора сигнала в `inbound_events` и состояние контрольной задачи. |
| `invalid_tick_result` | Проверьте, что Render отвечает JSON приложения и что развёрнуты совместимые ревизии Worker и SEC-02. |
| Нет события Cron | Проверьте активный триггер `*/20 * * * *` в карточке нужного Worker и дождитесь следующего интервала после распространения конфигурации. |

## Результат живой проверки

Этот раздел и последующие журналы хранят результаты отдельных запусков. Команды и номера миграций в них относятся к указанным ревизиям. Для текущих действий используйте шаги в начале руководства. Для последней версии используйте [выкладку 6 декабря](#редакторские-интерфейсы-и-приёмка-6-декабря-2026-года).

2 декабря 2026 года проверена ревизия `a7926c1` на Render Free с Neon PostgreSQL 18.7. Alembic доведён до `0003_inbound_events`, проверен вход под `aelev_media_app` в схему `aelev_media`. Публичные `/healthz` и `/readyz` вернули HTTP `200`. Планировщик работал на Cloudflare Workers Free.

| Показатель | Результат |
| --- | --- |
| Контрольная задача | `73eeee0c-c7d0-4c3c-a74c-ebb3a245b00d` |
| Готовность задачи | `2026-12-02 01:00:44.992` Europe/Belgrade (`00:00:44.992` UTC) |
| Временные отметки двух подписанных сигналов Worker | `01:00:36` и `01:20:36` Europe/Belgrade, интервал 20 минут |
| Сигнал, запустивший работу | `0838290b-90a2-8195-8a74-1e10b2956cbf`, принят в `01:21:03.768` Europe/Belgrade |
| Начало первой попытки | `01:21:04.684` Europe/Belgrade (`00:21:04.684` UTC) |
| Итог | `succeeded`, одна попытка |
| Задержка от готовности до старта | `1219.693 с` / 20 мин 20 с при лимите `1500 с` |

На изолированной PostgreSQL 18.7 также прошли 49 проверок Python и 5 проверок Worker. В локальном сквозном сценарии Worker обработал задачу под ограниченной ролью и получил `duplicate` при повторе сигнала. [Тесты Worker](../deploy/cloudflare/worker.test.mjs), [проверка входящего сигнала](../tests/test_security_integration.py)

## Проверки 3 декабря 2026 года

На действующем Render `/healthz` и `/readyz` вернули HTTP `200`. В Neon подтверждены PostgreSQL 18.7, схема `aelev_media` и работа роли приложения без права создавать объекты в этой схеме.

| Сценарий | Наблюдаемый результат |
| --- | --- |
| Прогретый Render | Контрольная задача `08982e41-5924-4f6a-b884-ecfa1c81e293` была готова в 00:05:39.230 Europe/Belgrade. Подписанный запрос через штатный `runTick`, запущенный локально, начал её обработку в 00:05:40.742. Старт через 1,513 с при лимите 1500 с, результат `succeeded` с одной попытки. |
| Повторная проверка расписания | Контрольная задача `0d572fc3-8cfb-4a35-9bc9-77971b22689b` была готова в 00:09:59.311 Europe/Belgrade. Render принял штатный сигнал Cron `28d85e38-6664-8d38-badb-047dfbe246b8` в 00:20:36.840 и начал задачу в 00:20:36.888. Старт через 637,577 с, результат `succeeded` с одной попытки. |
| Живой повтор сигнала | Повтор принятого ранее сигнала `2baa37aa-3f19-83c0-b9fb-099c205dc543` со свежим временем и подписью вернул HTTP `200`, `duplicate` и `claimed=0`. В Neon сохранилась одна запись сигнала. |
| Данные для проверки квот | В 00:04 Europe/Belgrade за предыдущие 24 часа в Neon записано 68 принятых сигналов. Размер базы на момент замера — 9240 кБ. Это данные приложения. Для проверки тарифных квот нужны метрики провайдеров. |
| Проверка расписания по идентификаторам | В окне с 01:00:36 2 декабря до 00:00:36 3 декабря Europe/Belgrade подтверждены 68 из 70 ожидаемых моментов. Записи для 10:00:36 2 декабря и 00:00:36 3 декабря отсутствуют. [Поздняя сверка с Render и Cloudflare](#сопоставление-ошибок-cron) |
| Прерывание локального процесса | На PostgreSQL 18.7 проверены `fcbf20d` и ревизия пилота `a7926c1`. После остановки процесса первый запуск остался в журнале. До истечения аренды новый процесс вернул `claimed=0`. После 60 секунд первая попытка получила `expired/lease_expired`, а вторая завершилась с новой арендой и статусом `succeeded`. Повтор сигнала вернул `duplicate`. |
| Локальное хранилище | Зашифрованный AES-256-GCM дамп PostgreSQL 18.7 записан и скачан из изолированного MinIO. Подписанные операции вернули `200`, чтение без подписи — `403`. SHA-256 совпал. Из объекта восстановлены контрольная задача и версия Alembic `0009_editorial_translation` в отдельной базе. |

На локальной PostgreSQL 18.7 прошли 156 тестов Python. Прошли также 5 тестов Worker, Ruff, mypy, проверка Compose и `uv.lock`.

### Сверка логов Render

Время ниже указано в Europe/Belgrade. Записи Render сопоставлены с журналом `inbound_events` и попытками задач в Neon.

| Сценарий | Результат |
| --- | --- |
| Холодный запуск 2 декабря | Процесс остановился в 22:16:03.372. Для планового сигнала в 22:20:36 приложение завершило запуск в 22:21:00.660, записало сигнал в Neon в 22:21:03.853 и вернуло HTTP `200` в 22:21:05.260. От планового времени до ответа прошло 29,260 с. В журнале очереди за этот интервал — 0 попыток. |
| Возобновление после развёртывания 2 декабря | После остановки прежнего процесса Render завершил запуск нового в 22:36:26.627. Следующий плановый сигнал записан в Neon в 22:40:36.828 и получил HTTP `200`. Для проверки сохранения очереди нужна контрольная задача, ожидающая обработки на момент перезапуска. |
| Несовпадение приложения и схемы при развёртывании | В 22:38–22:41 выдача Bearer возвращала `500` из-за отсутствия `web_sessions.kind`, а `/readyz` возвращал `503`. В 22:43 готовность и выдача токена вернули `200`. Во время той проверки в Neon подтверждены столбец `kind` и ревизия `0009_editorial_translation`. |
| Сигнал в 00:00:36 3 декабря | Render зарегистрировал `POST /internal/tick` с HTTP `503` в 00:00:45.589. Запись сигнала в Neon отсутствует. Причина `503` в присланных строках не указана. Интервал 10:00:36 2 декабря находится вне присланного журнала. |

### Живые проверки 3 декабря

Время событий указано в Europe/Belgrade. Проверка холодного запуска использовала только штатный Cron после постановки задачи через роль приложения. В 01:19:48 Render вернул служебный `robots.txt` с `Disallow: /`, который обслуживает спящий Free Web Service без пробуждения экземпляра. [Служебный ответ Render](https://render.com/docs/free#automatic-robotstxt-responses)

| Проверка | Наблюдаемый результат |
| --- | --- |
| Холодный запуск с задачей в очереди | Задача `3c455d42-7068-4669-b10b-fec803be1e60` готова с 01:17:57.380. Штатный сигнал в 01:20:36 получил идентификатор `e16bf6db-b6ab-81b0-9552-21d25d5ce12e` и записан в Neon в 01:21:13.842. Первая попытка началась в 01:21:14.777, через 38,777 с от сигнала и 197,397 с от готовности. Итог `succeeded`, одна попытка. |
| Сохранение задачи между остановкой и запуском | Контрольная задача `1f30771f-48e7-48dd-be75-6e16e34b57c3` готова с 01:21:53.658. Журнал Render API зафиксировал остановку процесса в 01:36:13.324 и запуск в 01:40:59.732. Штатный сигнал `890d389a-fa08-8147-a09e-3bc3df991721` привёл к первой попытке в 01:41:04.553. Итог `succeeded`, одна попытка, 1150,895 с от готовности при лимите 1500 с. Журнал событий Render не содержит отдельной команды перезапуска в этом окне. |
| Управляемый перезапуск Render | Задача `3188aaa7-3dc8-4740-9fbc-3d3b8f1f79b5` готова с 02:02:58.859 и имела 0 попыток перед согласованным вызовом Render API. API вернул HTTP `200` и записал `server_restarted` в 02:03:01.308. Новый процесс ревизии `d336d985a8c6` завершил запуск в 02:03:29.707, прежний завершился в 02:03:32.029. После простоя новый процесс остановился в 02:18:10.342 и запустился по штатному Cron в 02:20:59.937. Сигнал `f8056cd6-e526-87b2-83a0-82130226449c` записан в 02:21:03.746. Первая попытка задачи началась в 02:21:04.547, завершилась `succeeded` в 02:21:04.642, и Worker получил HTTP `200`. От готовности задачи до старта прошло 1085,688 с при лимите 1500 с. |
| Приватный S3 | В Neon Free, ветка `production`, бакет `uploads`, клиентский регион `eu-central-1`. Записаны и получены по HTTPS 47 813 байт зашифрованного AES-256-GCM синтетического дампа. Подписанное чтение и перечисление подтвердили объект, анонимное чтение вернуло `403`, SHA-256 шифротекста совпал. |
| Восстановление из S3 | Проверка целостности отклонила повреждённый шифротекст. Скачанный объект расшифрован в дамп на 47 785 байт. В отдельной PostgreSQL 18.7 восстановлены миграция `0009_editorial_translation`, задача `system.database_probe` и её успешная попытка. Контрольные данные взяты из локальной тестовой базы. Весь замер занял 10,25 с. Временный объект удалён, отдельная учётная запись с `storage:read` и `storage:write` отозвана. |
| Фактические счётчики Neon | В 01:18 проект на тарифе Free показал 10 759 CU-секунд (2,989 CU-ч) и 1 548 324 байта исходящего трафика через прокси PostgreSQL за период с `2026-12-01T22:17:14Z` до `2027-01-01T00:00:00Z`. Логический размер ветки `production` — 33 751 040 байт, около 3,14% лимита 1 073 741 824 байта. В бакете на момент замера был один видимый контрольный объект размером 75 байт. |
| Фактический трафик Render | `GET /v1/metrics/bandwidth` вернул 24 часовые точки за 2 декабря UTC, суммарно 1,790 МБ для сервиса. Ряд `instance-count` за это окно пуст. Часы всей рабочей области и расход минут сборки сверяются по Billing. |
| Фактическая нагрузка Cloudflare | За 2 декабря UTC GraphQL `workersInvocationsAdaptive` с фильтром `eventType=cron` вернул оценку 79 вызовов и 3 исключения. Детализация дала 70 отдельных отметок времени. У отметки 21:40:36 UTC интервал выборки 10, поэтому суммарное число 79 учитывает масштабирование выборки. CPU p50 — 1,295 мс, p99 — 4,150 мс при лимите 10 мс. [Выборочная аналитика Cloudflare](https://developers.cloudflare.com/analytics/graphql-api/features/confidence-intervals/), [лимиты Workers](https://developers.cloudflare.com/workers/platform/limits/) |

### Сопоставление ошибок Cron

В таблице время указано в Europe/Belgrade. Cloudflare зарегистрировал три `scriptThrewException` за сопоставимое окно 2 декабря UTC. Для каждой ошибки Render API вернул запись `POST /internal/tick` со статусом `503`. Идентификатор сигнала рассчитан тем же способом, что в Worker, и проверен в Neon. Всего за окно в Neon записан 71 уникальный сигнал планировщика.

| Сигнал | Ответ Render | Запись в Neon |
| --- | --- | --- |
| 10:00:36 2 декабря | `503` в 10:00:45.558 | Сигнал отсутствует. |
| 11:20:36 2 декабря | `503` в 11:20:37.337 | Сигнал принят в 11:20:36.463 до ответа `503`. |
| 00:00:36 3 декабря | `503` в 00:00:45.589 | Сигнал отсутствует. |

Второй случай требует повторного запуска порции после ошибки уже принятого сигнала. Повтор должен сохранять идентификатор и пропускать уже успешно обработанный сигнал. Для первого случая приложение завершило запуск в 10:00:01.959, за 34 с до сигнала. Все три ответа записаны в журнале приложения Render. Причина каждого исходного `503` остаётся открытой. Утром 3 декабря ошибки повторились в 08:00:36 и 09:00:36 Europe/Belgrade. Render зарегистрировал `503` в 08:01:13.132 и 09:00:45.681 соответственно. Оба сигнала отсутствуют в Neon.

Для проверки нужно задавать обе области доступа S3. Во время прогона `storage:write` разрешила загрузку, а перечисление с этой единственной областью вернуло `403`. [Области доступа Neon](https://neon.com/docs/storage/authentication#read-vs-write-scopes)

### Восстановление принятого сигнала

Миграция `0011_int05_tick_batches` добавляет состояние порции отдельно от журнала событий. Новый сигнал и его аренда сохраняются в одной транзакции. Временная ошибка обработки позволяет принять повтор того же идентификатора и продолжить в рамках оставшегося лимита; при остановке процесса действует срок аренды порции. Повтор во время обработки кратко ждёт подтверждения и при продолжающейся аренде возвращает `503` с остатком срока в `Retry-After`. Начальный срок аренды порции равен лимиту времени обработки плюс 30 секунд. В транзакции захвата задачи приложение продлевает аренду порции до истечения аренды задачи, если та заканчивается позже. После остановки процесса следующий запрос с тем же идентификатором может продолжить обработку, когда обе аренды истекут.

Завершённый исход задачи и продвижение порции фиксируются вместе. После выполнения лимита или опустошения очереди порция подтверждается в PostgreSQL, а повтор после потери HTTP-ответа получает `duplicate`. При достижении лимита времени обрабатывающий запрос возвращает `timed_out`, а задача с истёкшей арендой восстанавливается обычным обработчиком. Ответ `processed` на продолжение показывает работу текущего запроса. Сигналы, принятые до миграции, сохраняют прежнее поведение `duplicate`.

Совместная локальная проверка использовала клиент Worker, HTTP-маршрут приложения и PostgreSQL 18.7. В каждом из трёх сценариев Worker получил `503`, пересоздал подпись с тем же идентификатором и получил `200`. Сбой до записи сигнала привёл к одной успешной задаче. Сбой после первой задачи оставил лимит на одну задачу, а третья осталась в очереди. При потере ответа после завершения порции повтор вернул `duplicate` и сохранил одну попытку контрольной задачи.

### Выкладка восстановления Cron 3 декабря

Время указано в Europe/Belgrade. Утром действующий Render на `bf3b789` возвращал `/healthz=200` и `/readyz=503`, а Neon оставался на `0009_editorial_translation`. После двух миграций до `0010_translation_approval` и выдачи доступа к `github_request_budget` оба эндпоинта вернули `200`. Контрольная задача выполнилась с первой попытки по Cron в 09:40:37.724, через 87,319 с от готовности до начала обработки.

На изолированной PostgreSQL 18.7 использована только схема Neon без строк. Проверены готовность действующей ревизии на `0010_translation_approval`, переход до `0011_int05_tick_batches`, выполнение заранее поставленной задачи и повтор исторического сигнала. Перед [слиянием PR #7](https://github.com/sapogov1978/AELEV-media-engine/pull/7) миграция `0011_int05_tick_batches` применена в Neon. Роль приложения получила права на `inbound_tick_batches`, право создания объектов и чтения таблицы Alembic остаётся у владельца. Render API принял ручной запуск `c3dc29e` в 09:51:10 и завершил развёртывание в 09:52:11.714, после чего `/readyz` вернул `200`.

Для живой проверки в Neon создана отдельная контрольная задача и короткая аренда синтетического сигнала `499a7c28-9a95-81bb-ad4e-bf2ecf8f7a0f` с лимитом в одну задачу. Код Worker из `c3dc29e`, запущенный локально, получил от Render `503` с `Retry-After: 9`, затем `200` с тем же ID и свежей подписью. Порция завершилась за 10,519 с, контрольная задача — с одной попытки. Следующий запрос вернул `duplicate`. В Neon сохранились одна запись сигнала и завершённая порция.

Штатный Cron в 10:00:36 привёл к приёму сигнала `f7b04aee-3cf9-8d45-aa46-d017cba93d83` и обработке задачи `0c2950e2-9f7f-41f2-98ef-f968501668e8`. Она была готова с 09:56:29.908 и началась в 10:00:36.546 через 246,638 с. Первая попытка завершилась успешно. Render вернул `200`, в Neon зафиксирована завершённая порция с нулевым остатком и снятой арендой. Аналитика Cloudflare подтвердила успешный запуск прежней версии Worker `968af837-d166-4dc8-86e7-0221c60e647e`.

В 11:36:45.622 Cloudflare активировал версию `b7ca215f-4691-4d01-bc64-39ba5ff29e33` из `c3dc29e` на 100%. API подтвердил наследование обеих привязок, дату совместимости `2026-12-01` и расписание `*/20 * * * *`. Аналитика Cloudflare записала её штатный запуск в 11:40:36 с одним запросом к Render и без ошибок. Render остановился в 11:36:08.554 и завершил запуск в 11:41:03.967. Принятый сигнал `4408ef15-b65c-8b0b-aded-f1394243c2b4` запустил задачу `a68142ef-6adb-4114-8b71-77dba3210e33` в 11:41:09.562. Первая попытка завершилась успешно, Render вернул `200`, а Neon сохранил завершённую порцию. От готовности задачи до старта прошло 192,120 с при лимите 1500 с.

## Выкладка INT-02 3 декабря 2026 года

После слияния PR №9 миграция `0012_telegram_protected_content` прошла на изолированной PostgreSQL 18.7 со схемой рабочего Neon без строк. Затем Alembic применил её через прямое подключение владельца. `alembic check` подтвердил совпадение схемы. Роль приложения прошла проверку чтения и записи нового поля `source_revisions.telegram_protected_content`. [PR №9](https://github.com/sapogov1978/AELEV-media-engine/pull/9)

Render завершил развёртывание `26dc30f` в 14:00:39 по времени `Europe/Belgrade`. `/healthz`, `/readyz`, вход в API, `GET /api/v1/content/inbox` и `GET /api/v1/sources/external` вернули HTTP 200. Рабочая проверка использовала существующий реестр и чтение API. Импорт 20 публичных карточек `mql5ru` с перезапуском проверен отдельно в изолированном окружении. [Протокол импорта](integration-qualification.md#контрольный-импорт-публичных-источников-3-декабря-2026-года)

## Выкладка INT-03 3 декабря 2026 года

Перед слиянием PR №10 миграции `0013_ai_budget` и `0014_fact_check_evidence` прошли на копии фактической схемы Neon без данных в изолированной PostgreSQL 18.7. Затем Alembic применил обе миграции через прямое подключение владельца. `alembic check` подтвердил схему. Роль приложения прочитала `ai_usage` и новое поле отчётов `evidence`. PostgreSQL подтвердил для роли права вставки и обновления в `ai_usage`. После перехода в очереди фактчекинга было 0 задач. [PR №10](https://github.com/sapogov1978/AELEV-media-engine/pull/10)

Render завершил выкладку `f6e21c8` в 14:36:49 по времени `Europe/Belgrade`. Проверки `/healthz` и `/readyz`, вход в API и авторизованное чтение черновиков и входящих материалов вернули HTTP 200. Живой сценарий OpenAI с тремя языками проверен отдельно на изолированном приложении. [Протокол OpenAI](integration-qualification.md#контрольные-вызовы-openai-3-декабря-2026-года), [параметры модели и бюджета](integrations.md#ии-и-доказательства)

## Подготовка выкладки DEV-03

После согласования ветки сначала проверьте переход от рабочей ревизии `0014_fact_check_evidence` до `0020_external_candidate_decision` на изолированной копии схемы. В рабочем Neon примените миграции через прямое подключение владельца. Роли приложения нужны `SELECT, INSERT, UPDATE` на `editorial_development_proposals`, `publication_platforms`, `publication_destinations`, `publication_selections` и `editorial_draft_images`. Право `UPDATE` также нужно для используемых блокировок строк. На `publication_approvals`, `editorial_selections` и `editorial_candidate_decisions` достаточно `SELECT, INSERT`. Роль приложения проверяется до сборки Render.

Чтобы включить загрузку изображений, укажите переменные `AELEV_MEDIA_IMAGE_S3_*` для приватного бакета. Проверьте запись и чтение файла.

Включите публичные репозитории, которые редактор выбрал для новостей. Выдайте разрешение на анализ до первого чтения каждого ченджлога. Проверьте состояние опроса включённых внешних источников. После выкладки проверьте `/readyz`, вход через Swagger, карточки в очереди редактора и предпросмотр назначения. Согласуйте контрольную отправку в рабочие каналы отдельно. [Конфигурация S3](integrations.md#приватный-s3-для-изображений), [допуск источников](editorial-drafts.md#допуск-источника-к-анализу)

## Выкладка DEV-03 3 декабря 2026 года

После проверки перехода на изолированной копии схемы Neon владелец применил `0015`–`0020` через прямое подключение. Проверка Alembic подтвердила совпадение схемы. Роль приложения прочитала 27 таблиц. Для восьми новых таблиц проверены права вставки и обновления согласно требованиям выше. Слияние PR №11 создало коммит `4dae792`. Render API запустил его развёртывание `dep-dc8o3fm7bikc7394luog`, статус Live получен в 15:52:06 по времени Europe/Belgrade. [PR №11](https://github.com/sapogov1978/AELEV-media-engine/pull/11), [запуск развёртывания Render](https://api-docs.render.com/reference/create-deploy)

В ветке `production` Neon создан приватный бакет `aelev-media-images` и отдельная учётная запись с правами `storage:read` и `storage:write`. Пять переменных сохранены в окружении Render. Проверочный PNG записан и прочитан, SHA-256 совпал, анонимное чтение вернуло HTTP `403`. Сквозной прогон с изолированной PostgreSQL и этим бакетом вернул `201` на создание черновика и `200` на загрузку и чтение PNG. Контрольные объекты удалены. [Приватные бакеты Neon](https://neon.com/docs/storage/buckets), [учётные данные S3](https://neon.com/docs/storage/authentication)

В работающем сервисе `/healthz`, `/readyz`, Swagger и вход через API вернули `200`. Авторизованное чтение черновиков, рекомендаций, ручного разбора, новостей разработки и площадок вернуло `200`. Попытка утвердить несуществующего кандидата вернула `404`, завершение сессии — `204`. На момент проверки в рабочем реестре был один активный репозиторий, внешние источники и площадки ещё не подключены. Сквозной отбор, локализация и согласование учебных материалов проверены отдельно. [История проверок на стенде](editorial-drafts.md#история-проверок-на-стенде)

## Допуск источников SEC-04 3 декабря 2026 года

Слияние PR №12 создало коммит `4f73186`. Render развернул его как `dep-dc8ogaajnfac73eg6h1g` в 16:19:06 по времени Europe/Belgrade. Эта правка использует схему `0020_external_candidate_decision`. [PR №12](https://github.com/sapogov1978/AELEV-media-engine/pull/12), [контракт допуска](security-contracts.md#маршрут-и-допуск-к-отправке)

На рабочем сервисе `/healthz`, `/readyz`, Swagger, авторизация, ручной разбор и список площадок вернули `200`, завершение сессии — `204`. В рабочей OpenAPI присутствует причина блокировки `source_unavailable`. Согласование материала после отзыва доступа, техническая пересылка и запасной вариант со ссылкой проверены на изолированной PostgreSQL 18.7.

### Подготовка выкладки общей паузы

После согласования ветки выполните миграцию `0021_publication_pause` через прямое подключение владельца Neon. Миграция добавляет одну строку с выключенной паузой. Роли приложения нужны права `SELECT, UPDATE` на `publication_delivery_control`. Перед развёртыванием проверьте чтение строки ролью приложения и права на её обновление. Откат миграции при действующей паузе отклоняется.

Для этой выкладки критериями служили `/readyz` и чтение `GET /api/v1/distribution/pause`. Для действий с паузой использовали изолированный стенд с отдельным черновиком и тестовым назначением. [Управление паузой](editorial-drafts.md#общая-пауза)

### Выкладка общей паузы 3 декабря 2026 года

Переход с `0020` на `0021_publication_pause` проверен на копии схемы Neon в PostgreSQL 18.7. После применения миграции в рабочей базе `alembic check` подтвердил совпадение схемы. Роль приложения прочитала строку с `paused=false` и имеет права `SELECT, UPDATE` на её таблицу.

Render завершил развёртывание `dep-dc8rv52fngtc73fdh1p0` коммита `1b9c977` в 20:15:22 по времени Europe/Belgrade. `/healthz`, `/readyz`, Swagger, список площадок и чтение состояния паузы после входа вернули `200`. Анонимный запрос состояния паузы вернул `401`, завершение сессии — `204`. Переключение и подготовка материала для тестового назначения проверены в изолированной базе. [PR №13](https://github.com/sapogov1978/AELEV-media-engine/pull/13)

### Подготовка выкладки ручного расписания

План этой выкладки предусматривал миграцию `0022_manual_publication` через прямое подключение владельца. Роли приложения требовались `SELECT`, `INSERT` и `UPDATE` на `publication_schedules` и `publication_manual_attempts`. Проверка охватывала Alembic, права роли и `/readyz`. Миграция сохраняла согласования. Откат отклонялся при сохранённом расписании. [История отправок](editorial-drafts.md#история-отправок)

### Подготовка выкладки квоты внешнего выпуска

План этой выкладки предусматривал миграцию `0023_external_release_quota` после `0022`. Роли приложения требовались `SELECT` и `INSERT` на `publication_external_releases`. Миграция сохраняла паузу, расписание и попытки. Начальный лимит составлял два материала в сутки по времени Белграда. Проверка охватывала `/readyz` и `GET /api/v1/distribution/external-quota`. Откат отклонялся при изменённых настройках или сохранённых записях очереди. [Очереди выпуска](editorial-drafts.md#просмотр-очередей-dev-04)

### Подготовка выкладки очереди новостей, контроля маршрута и повторов

После согласования ветки примените `0024_development_release`, `0025_control_routes` и `0026_manual_release_retry` поверх `0023` через прямое подключение владельца. Роли приложения нужны `SELECT, INSERT` на `publication_development_releases` и `SELECT, INSERT, UPDATE` на `publication_control_routes`, `publication_control_approvals` и `publication_control_attempts`. Схема ручных попыток расширяется связью повторов и сохраняет подтверждённые результаты. После выкладки проверьте `/readyz` и Swagger. Проверка контрольной отправки на рабочей площадке требует согласования конкретного поста. [Контроль маршрута](editorial-drafts.md#контрольная-публикация-для-автоматического-маршрута)

Критерии этой выкладки требовали сохранить записи уже начатых выпусков, контрольные решения и цепочки повторов при откате. Переход с рабочей ревизии проверяли на изолированной копии схемы. [Очередь новостей разработки](editorial-drafts.md#просмотр-очередей-dev-04)

Если рабочий процесс уже принимает результаты ручных отправок на схеме `0022`–`0025`, завершите обработку его запросов перед `0026`. Так миграция учтёт все подтверждения отсутствия поста из журнала. После миграции команды записи результата принимает новая версия приложения.

### Выкладка ручного выпуска и контроля маршрута 3 декабря 2026 года

PR №14, №15 и №16 слиты последовательно с сохранением истории. Схема рабочего Neon `0021` проверена на изолированной копии с фактическим состоянием паузы. Через прямое подключение владельца применены миграции `0022`–`0026`. Рабочая строка паузы сохранилась, а роль приложения прошла проверку чтения и положенных прав записи на семь новых таблиц. Alembic подтвердил совпадение схемы.

Render завершил развёртывание `dep-dc8ubn8m7kps73eb15mg` коммита `85f9f26` в 22:58:55 по времени Europe/Belgrade. `/healthz`, `/readyz`, Swagger, вход, чтение общей паузы, квоты, списка площадок и входящих материалов вернули `200`. Анонимное чтение квоты вернуло `401`, завершение сессии — `204`. При проверке квота была равна двум материалам в сутки `Europe/Belgrade` при нулевом расходе. В рабочей OpenAPI присутствуют повтор ручного выпуска и возобновление сверки контрольной отправки. [PR №14](https://github.com/sapogov1978/AELEV-media-engine/pull/14), [PR №15](https://github.com/sapogov1978/AELEV-media-engine/pull/15), [PR №16](https://github.com/sapogov1978/AELEV-media-engine/pull/16)

### Подготовка выкладки обычной автоотправки

После согласования ветки примените миграции до `0029_provider_post_identity` поверх `0026` через прямое подключение владельца. Роли приложения нужны `SELECT, INSERT, UPDATE` на `publication_automatic_intents` и `publication_automatic_attempts`, а также `SELECT, INSERT` на `publication_automatic_observations`. Выбор маршрутов хранится в существующей `publication_selections`. Миграция инициализирует этот выбор пустым, поэтому прежние согласования продолжают читаться как ручные. Стабильный ID поста сохраняется в таблице попыток и защищает от подтверждения двух отправок одним постом.

Проверьте готовность схемы на Render. Откройте Swagger. Подключите нужный аккаунт. Согласуйте отдельный контрольный пост. Успешная сверка контрольного поста открывает обычную отправку для этого аккаунта. [Подключение площадки](integrations.md#подключение-площадки-через-api)

При возврате предыдущей сборки до запуска автоотправок сохраняйте новую схему. После появления автоматических согласований или попыток сначала сверяйте результаты выпуска. Прежняя сборка не учитывает автоматические попытки при ручном выпуске, а миграции защищают сохранённые маршруты, попытки и ID постов от удаления. [Допуск к отправке](security-contracts.md#маршрут-и-допуск-к-отправке)

### Выкладка автоотправки 4 декабря 2026 года

Переход `0026` → `0029` проверен на копии рабочей схемы Neon PostgreSQL 18 с сохранёнными настройками паузы и квоты. Роль приложения проверена для трёх новых таблиц автоматической отправки и существующей таблицы выбора площадок. Миграции применены до запуска сборки Render. Alembic подтвердил соответствие моделей рабочей схеме.

После слияния PR №17 запущена точная ревизия `d7a1daa`. Render завершил развёртывание `dep-dc972rtg1s2s73aim5mg` в 08:54:18 по времени Europe/Belgrade. `/healthz`, `/readyz`, Swagger, OpenAPI, вход и авторизованное чтение паузы, квоты, площадок и входящих вернули `200`. OpenAPI показывает необязательное поле `publication_url` для сверки автоотправки. Запрос списка отправок для отсутствующего черновика вернул `404` с токеном и `401` без токена. Квота внешней очереди равна двум материалам в сутки при нулевом расходе. Реестр площадок пуст. [PR №17](https://github.com/sapogov1978/AELEV-media-engine/pull/17), [Swagger](https://aelev-media-engine.onrender.com/docs)

На стенде проверили автоотправку и восстановление после сигнала планировщика. Стенд проверял подпись сигнала и подставлял ответы API. Для живой приёмки редактор выбирает площадку и аккаунт. Затем он отдельно согласует контрольный пост. [Контрольная отправка](editorial-drafts.md#контрольная-публикация-для-автоматического-маршрута)

### Выкладка Telegram 4 декабря 2026 года

PR №18 вошёл в `main`. В 10:43 по времени Белграда Render запустил ревизию `bf9a1fa`. Neon PostgreSQL 18 принял миграцию `0030_optional_destination_url`. Команда `alembic check` подтвердила соответствие схемы моделям приложения. [PR №18](https://github.com/sapogov1978/AELEV-media-engine/pull/18)

На Render проверки `/healthz` и `/readyz`, Swagger, вход редактора и запрос списка площадок вернули HTTP `200`. Код подключения проверил право бота публиковать в тестовом канале. Редактор может открыть карточку русского маршрута. Маршрут ждёт согласования контрольного поста. В реестре пока нет адресов для английского и сербского назначений. [Тестовый канал](https://t.me/AELEVMediaTest)

### Контрольная публикация Telegram 4 декабря 2026 года

Редактор согласовал отправку контрольного поста в русский канал на 11:20 по времени Белграда. Worker отправил плановый запрос. Render ожидал пробуждения, и Worker записал ошибку `tick_request_failed`. Neon сохранил задачу в очереди.

В 11:28 оператор перезапустил текущую ревизию Render. После восстановления оператор повторил запрос от 11:20 с тем же идентификатором. Telegram принял пост в 11:29:49. [Контрольный пост](https://t.me/AELEVMediaTest/2)

В 11:40:37 штатный сигнал Cloudflare завершил сверку. Media Engine сверил адрес, текст и время поста. Попытка получила статус `published`, а задача — `succeeded`. Маршрут получил `qualified_at` и теперь доступен для автоматической отправки текстовых постов.

### Выкладка отправки фото в Telegram 4 декабря 2026 года

PR №19 вошёл в `main`. В 12:37 по времени Белграда Render запустил ревизию `6b4de05`. Приложение использует прежнюю схему Neon. [PR №19](https://github.com/sapogov1978/AELEV-media-engine/pull/19)

Проверки `/healthz` и `/readyz`, Swagger и OpenAPI вернули HTTP `200`. Приложение прочитало PNG и подтвердило его контрольную сумму. Для черновика со ссылкой и PNG выбрали маршрут тестового канала. На этом этапе черновик ожидал согласования. [Тестовый канал](https://t.me/AELEVMediaTest)

### Контрольный выпуск поста с фото 4 декабря 2026 года

На 14:00 по времени Белграда редактор согласовал выпуск русского поста со ссылкой и PNG в тестовом канале. Штатный сигнал Cloudflare запустил отправку. Первая попытка получила статус `unknown`. В журнале отсутствуют ответ Bot API и точная причина сбоя.

Редактор проверил историю канала и подтвердил отсутствие поста. Оператор записал решение в журнал и повторно запустил ту же задачу через отдельный рабочий процесс Media Engine. Обработчик повторно проверил согласование и назначение. В 14:12:01 Telegram принял фото с подписью. [Контрольный пост с фото](https://t.me/AELEVMediaTest/3)

В 14:20:37 штатный сигнал Cloudflare завершил сверку на Render. Media Engine подтвердил текст, ссылку, время и наличие фото. Попытка получила статус `published`, а задача — `succeeded`.

### Проверка адреса оригинала в Telegram 4 декабря 2026 года

Оператор проверил адрес исходного сообщения перед исправлением контрольного поста. Проверка отклонила анонс выпуска №3462 и подтвердила, что пост №3467 содержит адрес статьи об AlphaQCM. Оператор обновил пост №5 через Telegram Bot API. Публичный канал показал одну запись. Она содержит новый текст, адрес поста №3467 и три хештега. [Контрольный пост](https://t.me/AELEVMediaTest/5), [исходное сообщение](https://t.me/mql5ru/3467)

Редактор подтвердил правило для новых проверок. Опровержение, уточнение или дополнение выпускают отдельным постом. Правка поста №5 нарушила это правило. [Исправления после выпуска](adr/20261204-0018-published-post-corrections.md)

### Выкладка хештегов и формата Telegram 4 декабря 2026 года

PR №20–22 вошли в `main`. Перед выкладкой миграция `0031_publication_tags` прошла на копии рабочей схемы в изолированной PostgreSQL 18. Затем владелец схемы применил миграцию в Neon. Сверка Alembic подтвердила соответствие схемы моделям. Роль приложения получила права читать, добавлять, изменять и удалять теги.

В 16:08:33 по времени Белграда Render завершил выкладку коммита `d16a03a`. Проверки `/healthz`, `/readyz`, Swagger и OpenAPI вернули HTTP `200`. Редактор прочитал 19 тегов через `GET /api/v1/tags`. Перед выкладкой прошли 384 теста Python и 12 тестов Worker. [Хештеги](https://github.com/sapogov1978/AELEV-media-engine/pull/20), [согласование источника](https://github.com/sapogov1978/AELEV-media-engine/pull/21), [жирный заголовок](https://github.com/sapogov1978/AELEV-media-engine/pull/22)

### Живая приёмка Telegram

Для теста внешнего материала согласуйте точный текст, адрес тестового канала и адрес исходного сообщения. Если комментарий относится к статье, проверьте, что исходное сообщение содержит адрес этой статьи. Начните отправку только после проверки обоих адресов. При несовпадении вернитесь к согласованию.

После отправки прочитайте публичный пост. Сверьте адрес оригинала с адресом из согласования.

Для первого прогона добавьте в реестр один публичный канал. Оставьте два других языковых назначения без адресов. Выключите их. Подключите к каналу бота. [Подключение канала](integrations.md#автоматические-публикации-telegram)

Сохраните конфигурацию маршрута на Render. Согласуйте точный текст, время и аккаунт в Swagger. [Контрольная публикация](editorial-drafts.md#контрольная-публикация-для-автоматического-маршрута)

Подписанный тик сначала фиксирует приём сообщения Telegram. Маршрут активируется после отдельного чтения публичного поста с тем же номером, временем и текстом. Запишите ссылку на появившийся пост, итог `published` и `qualified_at` у согласованной версии маршрута. [Публичный предпросмотр поста](https://core.telegram.org/widgets/post)

### Приёмка очередей и плана DEV-04

Проверьте `/readyz` после выкладки. Войдите через `Authorize` в Swagger.

1. Откройте `GET /api/v1/content/development` и `GET /api/v1/content/external`. Сверьте источники, порядок новостей и сроки внешних материалов.
2. Получите список площадок через `GET /api/v1/content/media-plan/platforms`. Передайте `id` выбранной площадки в параметре `platform_id` запроса `GET /api/v1/content/media-plan`. Сверьте 14 календарных дней, расход квот и назначения этой площадки.
3. Согласуйте контрольные посты, время их отправки и тестовые аккаунты. Сверьте даты, языки и адреса в плане перед выпуском.
4. После выпуска сравните план с публичными постами и состояниями в `GET /api/v1/distribution/{draft_id}/schedule`. Сверьте, что внешний материал вышел одним сообщением с комментарием и ссылкой на оригинал. Запишите ссылки на посты и ревизию Render.

Повторите чтение после перезапуска. Сверьте уже начатые отправки и места в суточной квоте. [Работа с планом](editorial-drafts.md#план-на-14-дней)

На локальной PostgreSQL 18.7 `pg_dump` сохранил тестовые расписания, квоты и попытки выпуска. `pg_restore` восстановил их в пустой базе. После запуска `/readyz` вернул HTTP `200`. Повтор незавершённой попытки вернул её прежний ID. Для новости, которая уже вышла, повтор выпуска вернул HTTP `409`. Обе квоты сохранили расход по одному материалу.

### Выкладка очередей и плана DEV-04 4 декабря 2026 года

PR №23 и №24 вошли в `main`. Render завершил выкладку `cf034c9` в 19:45:33 по времени Белграда. Выкладку запустили через Render API. Приложение использует прежнюю схему Neon. [PR №23](https://github.com/sapogov1978/AELEV-media-engine/pull/23), [PR №24](https://github.com/sapogov1978/AELEV-media-engine/pull/24), [выкладка Render](https://dashboard.render.com/web/srv-dc7kon15efls739vanug/deploys/dep-dc9gk4rrjlhs7386fcc0)

Проверки `/healthz`, `/readyz`, Swagger и OpenAPI вернули HTTP `200`. Редактор прочитал обе очереди и план на 4–17 декабря. Очередь разработки вернула 19 записей. Внешняя квота составила два выпуска в сутки при нулевом расходе. Без входа план вернул HTTP `401`. [Swagger](https://aelev-media-engine.onrender.com/docs)

### Контрольный выпуск внешнего поста DEV-04 4 декабря 2026 года

Редактор согласовал русское назначение в Telegram Test. В плане появился прогноз на 4 декабря при нулевом расходе квоты. Поиск доказательств вернул предупреждения. Оператор сверил исходное сообщение и статью MQL5. [Исходное сообщение](https://t.me/mql5ru/3476), [статья MQL5](https://www.mql5.com/ru/articles/23911)

Для сербской локализации проверка исчерпала три попытки. Оператор сохранил новую сербскую версию, и очередная проверка завершилась.

Telegram принял пост в 19:57:28 по времени Белграда. Первая сверка вернула `unknown`. В 19:58:46 следующая сверка подтвердила статус `published`. Публичное сообщение совпало с текстом из согласования. Оператор проверил жирный заголовок, ссылку на оригинал и два хештега. [Контрольный пост](https://t.me/AELEVMediaTest/6), [формат выпуска](adr/20261204-0020-telegram-external-post-with-link.md)

Повтор сигнала отправки вернул `duplicate`. Сервис сохранил номер отправки `1`, а канал показал одно сообщение с этим текстом. В плане русское назначение получило статус `published`. Суточная квота внешних материалов учла один выпуск из двух.

### Выкладка фото и правил отбора 4 декабря 2026 года

PR №25 и №26 вошли в `main`. Render запустил ревизию `e0c7b16` в 20:44:17 по времени Белграда. На PostgreSQL 18 перед слиянием прошли 396 тестов. [Выкладка Render](https://dashboard.render.com/web/srv-dc7kon15efls739vanug/deploys/dep-dc9hfnbrjlhs7388vvjg)

Проверки `/healthz`, `/readyz`, `/docs` и `/openapi.json` вернули HTTP `200`. Swagger показывает команду получения фото и пример рекомендации стороннего материала. В редакторское руководство добавили пример поста с фото, ссылкой на статью и ссылкой на исходное сообщение. [Пример внешнего поста](editorial-drafts.md#пример-внешнего-поста-для-telegram)

### Выкладка языков выпуска и пакетов адаптеров 5 декабря 2026 года

PR №33, №34 и №35 вошли в `main` одним обновлением ветки. Миграция `0034_material_languages` прошла на локальной копии рабочей схемы без строк. Затем Neon применил её через прямое подключение владельца. Проверка Alembic подтвердила совпадение схемы. Роль приложения сохранила права чтения и записи новых полей. [PR №35](https://github.com/sapogov1978/AELEV-media-engine/pull/35)

Render завершил выкладку `8fe926e` в 10:08:33 по времени Белграда. Оператор запустил её через Render API. Запросы `/healthz`, `/readyz` и `/openapi.json` вернули HTTP `200`. OpenAPI содержит команду подтверждения языка. [Выкладка Render](https://dashboard.render.com/web/srv-dc7kon15efls739vanug/deploys/dep-dc9t8lrm8hqs739kfeg0)

После входа редактор прочитал список черновиков и предпросмотр внешнего материала. Для прежнего черновика без языка предпросмотр показал `material_language_required`.

### Выкладка автоматической очереди 5 декабря 2026 года

PR №31, №36, №37 и №38 вошли в `main` одним обновлением ветки. На локальной копии рабочей схемы без данных прошли обновление до `0035_approval_without_routes`, откат и повторное обновление. Затем Neon применил ту же миграцию. Alembic подтвердил совпадение схемы. Роль приложения может читать и добавлять согласования, а также менять расписание.

Render завершил выкладку `0d5439b` в 13:26:29 по времени Белграда. Запросы `/healthz`, `/readyz`, `/docs` и `/openapi.json` вернули HTTP `200`. OpenAPI содержит поле для цитаты из доказательства. В API есть команды просмотра фактчекинга, заявок на адаптеры и плана публикаций. [Выкладка Render](https://dashboard.render.com/web/srv-dc7kon15efls739vanug/deploys/dep-dca05dmk1f9s738art50)

Запросы плана публикаций и заявок на адаптеры с учётной записью редактора вернули HTTP `200`. Приложение завершило проверочную сессию с HTTP `204`. Для живой приёмки INT-04 редактор согласует контрольный пост для новой площадки и проверяет, что он вышел.

## Проверки повторов INT-05
На PostgreSQL 18.7 локальная связка Worker и приложения прошла сквозные сценарии `503` до приёма сигнала, во время обработки и после успешной фиксации. В двух прогонах по HTTPS процесс завершён после первой задачи, до и после захвата второй. Worker дождался истечения аренды и завершил тот же сигнал за 60,223 и 60,226 с соответственно при лимите 150 с. Следующее обращение вернуло `duplicate`. В прогоне с захватом второй задачи в PostgreSQL записаны истечение прежней аренды и одна успешная повторная попытка. Прошли 184 теста Python и 12 тестов Worker. [Критерии квалификации](integration-qualification.md#бесплатный-профиль-и-проверка-расписания)

Для загрузки Worker через API нужны права `Workers Scripts Write` на этот Worker или его аккаунт. В штатном прогоне активированной версии проверены идентификатор версии в Cloudflare, HTTP-ответ Render и состояние порции в Neon. Для диагностики повторов сверяются `attempts` в Workers Logs, HTTP-статусы Render и исходы задач по одному идентификатору сигнала. В живом контролируемом прогоне `503` использован локальный запуск того же кода Worker. [Cloudflare API загрузки версии](https://developers.cloudflare.com/api/resources/workers/subresources/scripts/subresources/versions/methods/create/)

## Оценка квот по замерам пилота

INT-05 принят по живым проверкам и расчёту на 31 день на наблюдаемой нагрузке. Для Render использованы два суточных окна с началом 2 декабря в 00:00 и 10:00 UTC, а для Neon — 36,698 часа с начала первого расчётного периода проекта. Суточную нагрузку умножали на 31, а вычисления Neon пересчитали пропорционально 744 часам. Учтены реальные пробуждения, повторные сигналы, трафик приложения и сборки в период пилота.

| Ресурс | Замер и расчёт | Бесплатный лимит |
| --- | --- | --- |
| Время инстансов Render | По минутным точкам памяти AELEV Media Engine активен 20,217 и 20,167 ч за два окна. С добавлением двух минут на границы каждого наблюдавшегося инстанса получается до 22,333 ч за сутки, или около **692,3 ч за 31 день**. В рабочей области видны три бесплатных веб-сервиса. У двух остальных в обоих окнах нет точек активности, один из них приостановлен. | 750 ч на рабочую область. [Условия Render Free](https://render.com/docs/free#free-instance-hours), [API метрик](https://api-docs.render.com/reference/get-memory) |
| Сборки Render | В истории рабочего пространства видны 10 развёртываний с начала декабря. Для оценки каждый интервал от старта развёртывания до его завершения округлён вверх до целой минуты. В самый загруженный день получилось 5 минут, или **155 минут за 31 день** при повторении этого дня. | 500 минут на Hobby. [Build Pipeline](https://render.com/docs/build-pipeline#included-minutes) |
| Исходящий трафик Render | Суточные суммы в двух окнах составили 1,790 и 1,683 МБ. Больший замер даёт **55,50 МБ за 31 день**. | 5 ГБ на текущем Hobby. [Лимиты outbound bandwidth](https://render.com/docs/outbound-bandwidth#monthly-included-bandwidth) |
| Вычисления и хранение PostgreSQL | В 11:59 Europe/Belgrade Neon показал 15 468 CU-секунд, или 4,297 CU-ч. При наблюдаемом темпе расчёт даёт **87,11 CU-ч за 31 день**. В проекте одна ветка с логическим размером 33 873 920 байт. | 100 CU-ч в месяц и 1 ГБ PostgreSQL на проект. [Тариф Neon](https://neon.com/docs/introduction/plans) |
| Сетевой трафик Neon | За тот же период через прокси PostgreSQL прошло 2 549 716 исходящих байт, что даёт **51,69 МБ за 31 день**. Загрузка и чтение S3 проверены синтетическим объектом размером 47 813 байт. Одно чтение такого объекта в сутки добавило бы 1,482 МБ за 31 день. | 5 ГБ публичного исходящего трафика на проект, общих для PostgreSQL, Object Storage и Functions. [Сетевой трафик Neon](https://neon.com/docs/introduction/plans#public-network-transfer), [Neon Object Storage](https://neon.com/docs/introduction/plans#object-storage) |
| Cloudflare Workers | Cron даёт 72 плановых запуска в сутки. По суточному срезу аккаунта GraphQL показал выборочную оценку 80 вызовов Worker проекта. CPU p99 за проверенное окно — 4,150 мс, последний проверенный новый запуск — около 2 мс. | 100 000 вызовов в сутки, для Cron на Free лимит CPU 10 мс на запуск. [Ограничения Workers](https://developers.cloudflare.com/workers/platform/limits/) |

Запас в общем пуле Render по расчёту составляет около 58 ч, а в Neon — около 13 CU-ч. Расчёт относится к текущей нагрузке пилота и видимым сервисам. При росте редакционного трафика, вводе дополнительных сервисов или изменении частоты фоновых задач оценку повторяют на новом суточном срезе. Сводные счётчики **Render → Billing → Monthly Included Usage** и **Neon → Overview → Usage → Network transfer** используются для последующего контроля. Минутные точки активности и интервалы развёртываний дают оценку расхода Render. Счётчик Neon CLI покрывает исходящий трафик прокси PostgreSQL, а чтение S3 оценено отдельно по измеренному объекту. [Учёт Render](https://render.com/docs/free#tracking-usage), [учёт Neon](https://neon.com/docs/introduction/monitor-usage#project-overview), [плановые метрики Neon API](https://neon.com/docs/guides/consumption-metrics)

## Бот, аналитика и резервное копирование 5 декабря 2026 года

Таблица использует время Europe/Belgrade. После выкладки `/healthz` и `/readyz` вернули HTTP `200`.

| Время | Коммит | Проверка |
| --- | --- | --- |
| 16:43:07 | `e4c2c14` | Telegram сохранил вебхук для сообщений и callback. Запрос без `X-Telegram-Bot-Api-Secret-Token` получил `401`. Панель открылась под учётной записью владельца. [Render](https://dashboard.render.com/web/srv-dc7kon15efls739vanug/deploys/dep-dca31k8u01pc73bpbusg) |
| 17:11:21 | `c358174` | Панель и API показали две доставки в истории и в отчётах за неделю и месяц. PostgreSQL сохранила два снимка со статусом `unsupported` для показателей Telegram. [Render](https://dashboard.render.com/web/srv-dc7kon15efls739vanug/deploys/dep-dca3eotg1s2s73aeff10) |
| 17:23:51 | `4f9e5ce` | Подписанный сигнал запустил резервное копирование. `/metrics` показал одну успешную задачу копирования. [Render](https://dashboard.render.com/web/srv-dc7kon15efls739vanug/deploys/dep-dca3khd9el5s7383shmg) |
| 18:24:58 | `f32dee77` | Render запустил версию с промптом отбора `v3`. `/healthz`, `/readyz` и `/manage/login` вернули `200`. После входа API показал две доставки в истории. [Render](https://dashboard.render.com/web/srv-dc7kon15efls739vanug/deploys/dep-dca4hbdg1s2s73ahmtd0), [протокол отбора](release-acceptance.md#проверки-источника-и-доступа-к-боту) |
| 19:26:28 | `35c4a66` | Контрольный `/start` до привязки вернул `200` и подсказку о приглашении. Повтор события вернул `duplicate`. Редактор привязал аккаунт в Telegram. [Render](https://dashboard.render.com/web/srv-dc7kon15efls739vanug/deploys/dep-dca5e6jrjlhs738s5hb0), [PR №45](https://github.com/sapogov1978/AELEV-media-engine/pull/45) |
| 20:17:14 | `d793a90` | Render запустил интерфейс бота с кнопками. Neon принял ревизию `0039_editorial_bot_input`. Привязка редактора и история отправок сохранились. [Render](https://dashboard.render.com/web/srv-dc7kon15efls739vanug/deploys/dep-dca65t17lnhs73afit0g), [PR №46](https://github.com/sapogov1978/AELEV-media-engine/pull/46) |
| 22:53:22 | `e4eba1a` | Telegram подтвердил девять пунктов системного меню. Render вернул `200` на `/readyz` и на семи страницах панели после входа. Панель сохранила переход во внутренние источники. [Render](https://dashboard.render.com/web/srv-dc7kon15efls739vanug/deploys/dep-dca8f5t9el5s738huus0), [PR №47](https://github.com/sapogov1978/AELEV-media-engine/pull/47) |
| 23:39:47 | `cc43fb4` | Render вернул `200` на `/healthz`, `/readyz` и `/docs`. Neon принял миграцию `0040_fact_citation_choice` и сохранил четыре прежних решения. Telegram подтвердил личный предпросмотр с тремя решениями редактора. [Render](https://dashboard.render.com/web/srv-dc7kon15efls739vanug/deploys/dep-dca94suk1f9s7396pncg), [PR №48](https://github.com/sapogov1978/AELEV-media-engine/pull/48) |

Контрольный сигнал `c2802824-299f-4a1b-acea-bbca7bd1cd82` вернул `processed`. Повтор сигнала с тем же ID вернул `duplicate`. Копия от 16:24:50 UTC содержит схему с ревизией `0038_analytics` и одно вложение. Оператор проверил шифрование архива, размер и SHA-256 вложения. [Протокол приёмки](release-acceptance.md#восстановление-и-наблюдение)

После выкладки Cloudflare запустил Worker в 16:40:36 UTC по расписанию `*/20 * * * *`. Render принял сигнал и завершил порцию в 16:40:37 UTC. PostgreSQL сохранила результат под ID этого запуска. [Расписание Worker](https://developers.cloudflare.com/workers/configuration/cron-triggers/)

## Редакторские интерфейсы и приёмка 6 декабря 2026 года

До слияния PR №49 оператор восстановил свежую копию и применил `0041` на отдельной PostgreSQL 18.7. После этого он применил миграцию к рабочей схеме. `alembic check` подтвердил схему. Роль приложения сохранила права на чтение и добавление пересылок.

Render показал режим выкладки по коммиту, но не поставил слияние `b948e6e` в очередь. Оператор указал этот SHA в запросе через API. Render начал выкладку в 01:09:40 и завершил её в 01:10:39 по времени Белграда. Проверки доступности, входа и OpenAPI вернули `200`. [Выкладка Render](https://dashboard.render.com/web/srv-dc7kon15efls739vanug/deploys/dep-dcaafh6k1f9s739ara60)

Контрольный подписанный сигнал `30c09dfb-ca78-86b2-90e5-28e7455a40e7` вернул `processed`. Повтор с тем же ID вернул `duplicate`. Оба ответа показали ноль задач. [Итоговая приёмка](release-acceptance.md#приёмка-редакции-и-выпуска-6-декабря-2026-года)

## Обзор, доступ к площадкам и статистика 6 декабря 2026 года

Перед слиянием оператор восстановил зашифрованную копию Neon в отдельной PostgreSQL 18. Миграции `0044_platform_access_mode` и `0045_platform_token_settings` сохранили площадки, маршруты и задачи. Затем оператор применил миграции в Neon. `alembic check` подтвердил схему. Роль Render сохранила доступ к полям приложения.

PR №60–64 вошли в `main`. Оператор запустил выкладку коммита `d79c5c5` через API. Render завершил её в 23:31 по времени Белграда. `/healthz`, `/readyz`, `/docs` и `/manage/login` вернули `200`. [PR №64](https://github.com/sapogov1978/AELEV-media-engine/pull/64), [выкладка Render](https://dashboard.render.com/web/srv-dc7kon15efls739vanug/deploys/dep-dcau3oh7lnhs73crqha0), [API выкладки](https://api-docs.render.com/reference/create-deploy)

Chrome показал таблицу подписчиков, блок «Сбор статистики», поля токенов и отчёты. Панель показала готовые адаптеры для Telegram Test и Viber Test. Обзор показал «Нет данных» для обеих площадок. Маршрут Telegram Test относился к прежней версии настроек до обновления. В отчётах доступны две записи из истории публикаций.

Прошли 80 целевых тестов и три сценария замены токена по языкам на PostgreSQL 18. Сборка Docker и проверки CodeQL, Ruff и mypy прошли. Два сбоя полного набора воспроизводятся на предыдущей `main`. Один тест запускает текущий код на схеме `0007`. Второй ожидает отказ в чтении списка источников для автора.

## Раздел «Посты» 7 декабря 2026 года

Копия рабочей схемы Neon без строк прошла переход с `0045` до `0048` на PostgreSQL 18. До слияния оператор применил эти миграции в Neon. `alembic check` подтвердил рабочую схему. Роль приложения получила права чтения и записи сеансов обзора. Также проверены права на расписания и подтверждения отправки.

После слияния PR №66 оператор запустил через API выкладку коммита `f3175a0`. Render завершил её в 00:54:36 по времени Белграда. `/healthz`, `/readyz`, Swagger и OpenAPI вернули HTTP `200`. [PR №66](https://github.com/sapogov1978/AELEV-media-engine/pull/66), [выкладка Render](https://dashboard.render.com/web/srv-dc7kon15efls739vanug/deploys/dep-dcavauu7bikc73dtpbm0)

В рабочей панели Chrome показал пять вкладок. Вкладка «Написать свой пост» открыла форму. Запросы ленты, скисших постов и статусов обзора вернули HTTP `200`. [Панель](https://aelev-media-engine.onrender.com/manage/posts)

На PostgreSQL 18 прошли 68 целевых тестов. CodeQL, Ruff, mypy и 12 тестов Cloudflare Worker прошли. Два сбоя полного набора воспроизвелись на исходной ветке `main`. Они относятся к подготовке старой схемы акторов и проверке доступа автора к источникам.

## Карточка поста и внутренние источники 7 декабря 2026 года

Перед слиянием PR №67 оператор применил миграции `0049_post_release_languages` и `0050_archive_editorial_drafts` в Neon PostgreSQL 18. Команда `alembic check` подтвердила схему. Роль приложения прочитала поля языков выпуска и даты архива. [PR №67](https://github.com/sapogov1978/AELEV-media-engine/pull/67)

Render развернул коммит `df62b4d` в 09:37:53 по времени Белграда. Проверки доступности и готовности вернули HTTP `200`. Панель загрузила код карточки из этого коммита. После входа открылись списки постов, обзор черновика и архив. API вернул семь черновиков из внутренних источников и два из внешних. [Выкладка Render](https://dashboard.render.com/web/srv-dc7kon15efls739vanug/deploys/dep-dcb70840916s73dvqd3g), [панель](https://aelev-media-engine.onrender.com/manage/posts)

На PostgreSQL 18 прошли все 596 тестов. Также прошли CodeQL, Ruff, mypy, сборка Docker-образа и 12 тестов Cloudflare Worker.

## Собственные посты 7 декабря 2026 года

Перед слиянием PR №68 оператор применил миграцию `0051_author_approved_own_posts` в Neon PostgreSQL 18. Команда `alembic check` подтвердила схему. Роль приложения прочитала новое поле. Переход с `0050` на тестовой базе сохранил версию, заголовок и текст прежнего черновика. [PR №68](https://github.com/sapogov1978/AELEV-media-engine/pull/68)

Render развернул `e50be69` в 10:54:45 по времени Белграда. Проверки доступности, готовности, Swagger и OpenAPI вернули HTTP `200`. Chrome открыл форму и список собственных постов после входа. API вернул один собственный черновик. Раздел внешних источников открыл список подключений. [Выкладка Render](https://dashboard.render.com/web/srv-dc7kon15efls739vanug/deploys/dep-dcb848k9v7es73cjtj3g), [панель](https://aelev-media-engine.onrender.com/manage/posts)

## Языки и роли редакции 7 декабря 2026 года

Перед слиянием PR №69 оператор сохранил зашифрованную копию схемы `0051` с данными. Отдельная PostgreSQL 18 восстановила копию и прошла миграции `0052`–`0054`. Проверка подтвердила сохранность черновиков, текстов, решений редактора, назначений и задач. Затем оператор применил те же миграции в Neon. Alembic подтвердил схему. Оператор проверил чтение языков и право их изменения у роли приложения. [PR №69](https://github.com/sapogov1978/AELEV-media-engine/pull/69)

Render развернул `c59ea2e` в 13:57:32 по времени Белграда. `/healthz`, `/readyz`, Swagger и OpenAPI вернули HTTP `200`. Chromium подтвердил вход и отдельный пункт «Языки редакции». Панель прочитала три рабочих языка. Telegram подтвердил обновлённое меню бота. [Выкладка Render](https://dashboard.render.com/web/srv-dc7kon15efls739vanug/deploys/dep-dcbaq0c9v7es7386ap1g), [языки редакции](https://aelev-media-engine.onrender.com/manage/languages)

На PostgreSQL 18 прошли 599 тестов. Также прошли CodeQL, Ruff, mypy, сборка Docker-образа и 12 тестов Cloudflare Worker.

## Отбор внешних постов 7 декабря 2026 года

Копия рабочей схемы Neon без строк прошла миграцию с `0054` на `0055_ranked_external_release` в PostgreSQL 18. Оператор применил ту же миграцию в Neon перед слиянием PR №70. `alembic check` подтвердил схему. Роль приложения прочитала таблицу отбора и получила права на добавление и изменение записей. [PR №70](https://github.com/sapogov1978/AELEV-media-engine/pull/70)

Render развернул `71108ad` в 16:00:55 по времени Белграда. Проверки `/healthz`, `/readyz`, Swagger и входа вернули HTTP `200`. Панель загрузила код карточки, медиаплана и языков из этой версии. После входа медиаплан вернул 14 дней. OpenAPI показал оценку, слот, команду срочного выпуска и группу `languages`. [Выкладка Render](https://dashboard.render.com/web/srv-dc7kon15efls739vanug/deploys/dep-dcbcjot9el5s73c7o6l0), [медиаплан](https://aelev-media-engine.onrender.com/manage/distribution)

На PostgreSQL 18 прошли 65 целевых тестов. Заключение CodeQL для PR №70 — `pass`. Сквозной тест использовал управляемые ответы модели и тестовый адаптер отправки. [CodeQL](https://github.com/sapogov1978/AELEV-media-engine/actions/runs/47847897804), [сценарий проверки](adr/20261207-0043-ranked-external-release.md#переход-и-проверка)

## Мастер установки и резервные копии 8 декабря 2026 года

Перед выкладкой проверили архив рабочей схемы `0055` и трёх вложений. Из архива восстановили базу в изолированной PostgreSQL 18 и применили миграции `0056`–`0058`. Число пользователей, задач и записей расходов на ИИ сохранилось. В Neon применили `0058_ai_cost_reporting`. Alembic подтвердил соответствие схемы моделям. Роли приложения и резервного копирования прочитали новую таблицу `installation_bindings`. [PR №71](https://github.com/sapogov1978/AELEV-media-engine/pull/71)

Render развернул коммит `f6ed598`. Действующая редакция продолжила использовать параметры окружения. После выкладки маршруты `/healthz`, `/readyz` и `/manage/login` вернули HTTP 200. Администратор вошёл в панель и прочитал настройки установки через API. Локальные проверки включали 616 тестов Python, 12 тестов Worker и запуск мастера из файла в Chromium. [Выкладка Render](https://dashboard.render.com/web/srv-dc7kon15efls739vanug/deploys/dep-dcbkvqmc6qcc73f0101g) · [Проверки CodeQL](https://github.com/sapogov1978/AELEV-media-engine/actions/runs/47953718080)

## Настройки редакции на Render, 8 декабря 2026 года

Перед миграцией роль копирования получила право чтения последовательности `installation_bindings_id_seq`. Свежую зашифрованную копию рабочей базы восстановили в изолированной PostgreSQL 18. После пробной миграции сохранилось число пользователей, фоновых задач и записей расхода модели. В Neon применили миграцию `0059_environment_installation`. Проверка Alembic подтвердила схему. Роль приложения получила право обновлять поля `configuration` и `version`. [Права для резервного копирования](operations.md#ежедневная-копия)

Render развернул коммит `5e7232e`. Маршруты `/healthz` и `/readyz` вернули HTTP 200. После входа администратор открыл четыре вкладки настроек. API подтвердил возможность изменения параметров. Хеши файлов интерфейса совпали с версией из коммита. Перед слиянием прошли 618 тестов на PostgreSQL 18 и 12 тестов Worker. [PR №72](https://github.com/sapogov1978/AELEV-media-engine/pull/72) · [Выкладка Render](https://dashboard.render.com/web/srv-dc7kon15efls739vanug/deploys/dep-dcbr5eu7bikc738mf870)

## Меню и формы редакционного бота, 8 декабря 2026 года

Перед выпуском сохранили зашифрованную копию рабочей базы Neon. Восстановили её в изолированной PostgreSQL 18 и применили миграцию `0060_telegram_form_sessions`. Число пользователей, сессий, задач и записей настроек сохранилось. Затем применили миграцию в Neon. Alembic подтвердил схему. Роль приложения получила доступ к новому полю сессии.

Render развернул коммит `6b2a1f4` в 09:56 по времени Белграда. Маршруты `/healthz` и `/readyz` вернули HTTP 200. Семь файлов интерфейса совпали с коммитом выпуска. Проверили вход администратора и четыре вкладки настроек. Открыли начальные страницы шести встроенных форм. Сервер отклонил запрос входа в форму без данных запуска Telegram. [PR №73](https://github.com/sapogov1978/AELEV-media-engine/pull/73) · [Выкладка Render](https://dashboard.render.com/web/srv-dc7kon15efls739vanug/deploys/dep-dcbsbumq1p3s73bnn2l0)

Telegram Bot API подтвердил адрес вебхука, начальное меню и команды для двух привязанных личных чатов. Полный локальный прогон включал 619 тестов на PostgreSQL 18. Отдельно прошли 12 тестов Worker и проверки CodeQL. В Chromium проверили открытие форм и сохранение профиля с тестовыми данными запуска. [Проверки CodeQL](https://github.com/sapogov1978/AELEV-media-engine/actions/runs/48023685358)

## Медиаплан по площадкам, 8 декабря 2026 года

Перед выкладкой восстановили свежую зашифрованную копию Neon в отдельной PostgreSQL 18. Проверили переход с `0060` на `0062`. Сверили число пользователей, сессий, задач, настроек, расписаний и попыток отправки. Затем применили обе миграции в рабочей базе. Alembic подтвердил схему. Проверили права приложения и роли резервного копирования.

Render развернул коммит `ec96978` в 13:53 по времени Белграда. Маршруты `/healthz` и `/readyz` вернули HTTP 200. После входа администратора открыли медиаплан и вкладку «Площадки и адаптеры». API вернул отдельные планы на 14 дней для Telegram Test и Viber Test. На обеих площадках действовал общий лимит в одну новость разработки в сутки. Telegram подтвердил вебхук и меню двух привязанных чатов. [PR №74](https://github.com/sapogov1978/AELEV-media-engine/pull/74) · [Выкладка Render](https://dashboard.render.com/web/srv-dc7kon15efls739vanug/deploys/dep-dcbvqsuc6qcc73d439b0)

Локально проверили 626 тестов Python. После исправления тестов повторили проверки срочной отправки, выпуска по расписанию, подготовки новости и аналитики. Отдельно прошли 12 тестов Worker и проверки CodeQL. [Проверки CodeQL](https://github.com/sapogov1978/AELEV-media-engine/actions/runs/48063671537)
