# Разработка и доставка

Для локальной работы установите Git, Python 3.12, uv, Docker Compose и инструменты проекта `graphify` и `rms-memory`. Выполняйте команды из корня рабочей копии.

```sh
rms-memory projects locate --project AELEVMediaEngine
```

Если проект RMS ещё не зарегистрирован, выполните его инициализацию. Регистрируется отдельное локальное хранилище проекта.

```sh
rms-memory init
rms-memory config --code-index-mode off
sh tools/install_git_hooks.sh
git config --local --get core.hooksPath
```

В уже зарегистрированном клоне достаточно проверить кодовый режим RMS и установить хуки теми же командами. Ожидаемое значение `core.hooksPath` — `.githooks`. Команда `rms-memory projects locate` показывает фактический путь клона и отдельного хранилища.

## Что проверяется

- После правки кода найдите документы, которые описывают изменённое поведение. Сверьте их с кодом и OpenAPI той же ветки. Исправьте расхождения до коммита. [Порядок разработки](../AGENTS.md#порядок-разработки)
- `pre-commit` проверяет индекс и ссылки Markdown, синхронизирует RMS и обновляет локальный граф Graphify. Ошибка инструмента или отсутствие регистрации RMS останавливает коммит.
- Для изменения поведения подготовьте запись в `CHANGELOG.md` вместе с кодом. Опишите, что изменилось для пользователя или оператора. Также можно передать одну строку в `AELEV_MEDIA_CHANGELOG_ENTRY` при вызове `git commit`. Хук добавит эту строку в раздел «Не выпущено» один раз. Если переменная пуста, запись можно внести вручную. Хук сохраняет подготовленный журнал и непроиндексированные правки.
- При изменении Markdown, Mermaid или reStructuredText `pre-commit` ставит отметку для отдельного смыслового обновления `/graphify --update`. Ручная правка графа и его служебных файлов не требуется.
- `pre-push` проверяет `origin`, защищает `main` от удаления и проверяет, что уже существующие ветки обновляются без переписывания истории. При отставании сначала обновите информацию через `git fetch origin` и интегрируйте соответствующие коммиты.
- Граф, заметки и данные RMS, исходный черновик, секреты, резервные копии и рабочие данные хранятся локально или в предназначенных для них хранилищах.

## Работа с ветками

Пока идёт текущая подготовка и согласование документации, отправляйте её проверенные правки напрямую в `main`. Перед пушем проверьте список изменений и состояние `origin/main`.

Создайте ветку для каждой функциональности от свежей `main`, например `feature/source-registry`. Выполните команды в рабочей копии, которую открыл владелец. Правьте файлы в этой копии на новой ветке.

```sh
git fetch origin
git switch main
git merge --ff-only origin/main
git switch -c feature/source-registry
```

После локальных проверок передайте результаты владельцу проекта. Он подтверждает готовность конкретной ветки. После подтверждения слейте ветку в `main` с сохранением истории.

Для непосредственной проверки ссылок подготовьте нужный набор файлов в индексе и запустите команду.

```sh
python3 tools/check_documentation.py
git diff --cached --check
```

Перед передачей PR на ревью сверяйте ченджлог, связанные контракты и руководство оператора с фактическим поведением. После слияния, в том числе через интерфейс GitHub, обновите локальную `main`, состояние цели и ссылки на результаты приёмки и выкладки. При изменении схемы укажите применённую ревизию, способ проверки роли приложения и версию на площадке. [Очередь целей](../GOALS.md), [руководство Render](render-pilot.md)

## Локальный запуск основы приложения

Для запуска проверьте наличие Python 3.12, uv, Docker и Compose. Compose публикует приложение на `127.0.0.1:8080` и PostgreSQL 18 на `127.0.0.1:55432`. Значения портов можно задать через `AELEV_MEDIA_HTTP_PORT` и `AELEV_MEDIA_POSTGRES_PORT`. Подключение к базе для отдельных команд задаётся через `AELEV_MEDIA_DATABASE_URL`, локальный пример есть в [.env.example](../.env.example). Владельцам данных из Compose на PostgreSQL 16 следует начать с [переноса тома](#перенос-локальных-данных-с-postgresql-16).

```sh
uv sync --locked --python 3.12
docker compose config --quiet
docker compose up --build --wait db web
curl -fsS http://127.0.0.1:8080/healthz
curl -fsS http://127.0.0.1:8080/readyz
```

Сервис `db` проверяет готовность PostgreSQL по TCP. После его готовности `migrate` устанавливает схему. При запуске с `--wait` Compose ожидает успешной миграции и HTTP `200` от `/readyz` внутри `web`. `/healthz` проверяет отклик процесса. Для подключения к уже запущенной локальной базе задайте URL и выполните `uv run alembic upgrade head` до запуска веб-приложения.

Проверка очереди через обычную команду приложения ставит задачу чтения PostgreSQL и обрабатывает её отдельным процессом. Повтор команды постановки с тем же ключом возвращает тот же идентификатор задачи.

```sh
docker compose exec web python -m aelev_media_engine enqueue-probe --key local-probe
docker compose run --rm worker
```

Команда `python -m aelev_media_engine worker --once --max-jobs 20 --max-seconds 30` обрабатывает ограниченную порцию задач. При остановке процесса незавершённая попытка остаётся в журнале. Следующий обработчик может принять задачу после истечения аренды. Контрольная задача `enqueue-probe` читает PostgreSQL. Для отправки на площадку действуют отдельные проверки. [Прикладные контракты](application-contracts.md)

### Перенос локальных данных с PostgreSQL 16

PostgreSQL 18 хранит данные в `/var/lib/postgresql/18/docker` в томе, смонтированном в `/var/lib/postgresql`. Старый Compose монтировал том в `/var/lib/postgresql/data`. При подстановке старого физического тома под PostgreSQL 18 entrypoint останавливает запуск, обнаружив старый `PG_VERSION`. Переносите данные через логическую копию в отдельный проект Compose. Имя тома содержит имя проекта, поэтому исходный том остаётся доступен по прежнему имени. [Официальный образ PostgreSQL](https://github.com/docker-library/docs/blob/master/postgres/content.md#pgdata), [обновление кластера](https://www.postgresql.org/docs/18/upgrading.html), [именованные тома Compose](https://docs.docker.com/reference/compose-file/volumes/)

1. Найдите имя исходного проекта через `docker compose ls --all` и сохраните его старый файл Compose. При необходимости запускайте остановленную базу именно прежней конфигурацией. Перед снятием копии остановите `web` и другие процессы, записывающие в исходную базу. Команды ниже рассчитаны на локальную базу `media_engine` с ролью `media_engine` и предполагают, что исходный `db` уже работает. Подставьте имена своих проектов в первые две строки и выберите свободные порты для PostgreSQL 18 и веб-приложения.

   ```sh
   pg16_project=aelevmediaengine
   pg18_project=aelevmediaengine-pg18
   export AELEV_MEDIA_POSTGRES_PORT=55433
   export AELEV_MEDIA_HTTP_PORT=8081

   docker compose -p "$pg16_project" exec -T db \
     psql -X -U media_engine -d media_engine -c 'SHOW server_version'
   docker volume ls --filter "label=com.docker.compose.project=$pg18_project"
   ```

2. Убедитесь, что исходный сервер использует версию `16.x`, а у нового проекта ещё нет томов. Из корня клона с новым Compose снимите копию и поднимите только базу PostgreSQL 18. Восстановление выполняется одной транзакцией в пустой `media_engine`. Для локальной установки владельцем восстановленных объектов становится стандартная роль `media_engine`. Если в исходной базе есть отдельные прикладные роли или гранты, перенесите и проверьте их отдельно перед переключением потребителей.

   ```sh
   mkdir -p runtime-data
   pg16_dump=$(mktemp runtime-data/postgres16.XXXXXX)
   docker compose -p "$pg16_project" stop web &&
   docker compose -p "$pg16_project" exec -T db \
     pg_dump -U media_engine -d media_engine --format=custom > "$pg16_dump" &&
   docker compose -p "$pg18_project" up --wait db &&
   docker compose -p "$pg18_project" exec -T db \
     pg_restore -U media_engine -d media_engine --no-owner --no-privileges \
     --exit-on-error --single-transaction < "$pg16_dump"
   ```

3. После успешного восстановления запустите `web`. Зависимость `migrate` применит недостающие ревизии из текущего клона. Сравните количество задач и их попыток в обеих базах и проверьте необходимые идентификаторы, статусы и ожидающие задачи. Затем направьте локальных потребителей на новые порты и обновите URL PostgreSQL для команд, которые запускаете вне Compose.

   ```sh
   docker compose -p "$pg18_project" up --build --wait web
   docker compose -p "$pg18_project" exec -T web alembic check
   for compose_project in "$pg16_project" "$pg18_project"; do
     docker compose -p "$compose_project" exec -T db \
       psql -X -U media_engine -d media_engine -c 'SHOW server_version' \
       -c 'SELECT (SELECT count(*) FROM jobs) AS jobs, (SELECT count(*) FROM job_attempts) AS attempts'
   done
   curl -fsS "http://127.0.0.1:$AELEV_MEDIA_HTTP_PORT/readyz"
   ```

Сохраните логическую копию, исходный том и старую конфигурацию до приёмки переноса. Для возврата до допуска записей в PostgreSQL 18 остановите записывающие процессы нового проекта и запустите прежние контейнеры командой `docker compose -p "$pg16_project" start db web`. Если прежние контейнеры требуется пересоздать, используйте сохранённый файл PostgreSQL 16 и прежние порты. После появления записей на PostgreSQL 18 решение о возврате должно учитывать их перенос.

### Локальные проверки

```sh
uv run ruff check src migrations tests
uv run ruff format --check src migrations tests
uv run mypy src migrations tests
uv run alembic upgrade head --sql
uv run pytest -q
node --test deploy/cloudflare/worker.test.mjs
```

Для полной проверки укажите `AELEV_MEDIA_TEST_DATABASE_URL` с адресом отдельной тестовой базы PostgreSQL 18. Тестовая роль должна иметь право создавать схемы. Каждый тест создаёт и удаляет свою временную схему. При запуске без этого параметра проверки PostgreSQL отмечаются как пропущенные. [План разработки](implementation-plan.md#контракты-проверки-и-допуск), [развёртывание пилота](render-pilot.md)

```sh
uv run pytest -q --cov=aelev_media_engine --cov-report=term-missing
```

### Результаты проверки DEV-01

На Python 3.12.15 и временной PostgreSQL 16.16 прошли 14 тестов. Покрытие очереди и обработчика составило 92,66%. Проверены готовность до и после миграции, повтор миграции с данными, конкурентный захват, восстановление аренды, отмена транзакции при превышении времени, дубли и предельное число попыток. Отдельный прогон подтвердил, что поставленная задача переживает перезапуск PostgreSQL.

Также выполнены Ruff, mypy, проверка `uv.lock`, генерация SQL миграции, `alembic check`, `docker compose config --quiet` и локальная сборка Docker-образа. Временная PostgreSQL остановлена после проверки. Измерения холодного старта и квот на Render относятся к INT-05.

## Учётные записи и входящие события SEC-02

Для проверки API откройте `/docs`, нажмите **Authorize**, введите имя пользователя и пароль Media Engine и нажмите **Войти**. Swagger сам получает Bearer-токен и передаёт его с защищёнными запросами. Проверить вход можно через `GET /api/v1/auth/session`. Для выхода откройте **Authorize** и нажмите **Выйти**. Swagger держит токен в памяти страницы. Повторный вход нужен через 15 минут или после обновления страницы.

Первый администратор создаётся через `POST /api/v1/auth/bootstrap` по HTTPS. Запрос передаёт JSON с `login`, `password`, `bootstrap_token` и необязательным `telegram_user_id`. Токен берётся из защищённой настройки `AELEV_MEDIA_BOOTSTRAP_TOKEN`. Удалите его из конфигурации после инициализации. `POST /api/v1/auth/login` принимает JSON с `login` и `password`, создаёт серверную сессию на 12 часов и устанавливает cookie `__Host-aelev-session` и `__Host-aelev-csrf`. `GET /api/v1/auth/session` показывает текущего актора, `POST /api/v1/auth/logout` отзывает сессию. Для изменяющих команд передайте значение `__Host-aelev-csrf` в заголовке `X-AELEV-CSRF`.

Запросы с явным `Authorization: Bearer <token>` проверяются по выданному Bearer-токену. Запросы с браузерной сессией проверяют cookie и CSRF на изменениях. Смена пароля и отключение учётной записи отзывают все её сессии и токены. Миграция `0006_bearer_sessions` сохраняет существующие браузерные сессии.

Администратор просматривает учётные записи через `GET /api/v1/auth/actors`, создаёт через `POST /api/v1/auth/actors` и обновляет через `PATCH /api/v1/auth/actors/{actor_id}`. Swagger показывает роли `author`, `editor`, `administrator`, их назначение и примеры JSON. Если в `PATCH` передан массив `roles`, он целиком заменяет прежний набор. Чтобы сохранить роли, опустите поле. В учётной записи хранится числовой ID Telegram-пользователя. [Границы полномочий](security-contracts.md)

Веб-панель создаёт пользователя с приглашением через `POST /api/v1/auth/actors/invitations`. Список запросов в бот открывает `GET /api/v1/telegram/access-requests`. Личный кабинет читает и обновляет данные через `GET` и `PATCH /api/v1/auth/profile`. Запросы личного кабинета используют текущую сессию. [Сценарии доступа](editorial-drafts.md#доступ-к-панели-и-боту)

Хранилище учётных данных привязывает каждый секрет к провайдеру, аккаунту и операции. Версии ключей AES-GCM настраиваются через `AELEV_MEDIA_CREDENTIAL_KEYS_JSON`, текущая версия указывается в `AELEV_MEDIA_CREDENTIAL_ACTIVE_KEY`. Новая версия ключа используется для записи и ротации, а предыдущие версии нужны для чтения ещё действующих записей. Ключи хранятся в защищённой конфигурации, а токены сохраняются зашифрованными в PostgreSQL. HTTP-ответы содержат только разрешённые метаданные. [Документация AES-GCM](https://cryptography.io/en/latest/hazmat/primitives/aead/#cryptography.hazmat.primitives.ciphers.aead.AESGCM)

У GitHub и Telegram раздельные подключения. `POST /webhooks/github` проверяет `X-Hub-Signature-256` по исходному телу, а `POST /webhooks/telegram` проверяет секрет webhook. Входящие сообщения метятся стабильным идентификатором доставки или обновления. Приложение сохраняет метаданные принятия для дедупликации и проверяет права источника при импорте. Для публичных Telegram-каналов с предпросмотром отдельный опрос работает по адресу источника. [Адаптеры](source-adapters.md)

`POST /internal/tick` запускает ограниченную порцию задач через тот же обработчик, который использует команда `worker`. Планировщик посылает пустое тело и заголовки `X-AELEV-Tick-ID`, `X-AELEV-Tick-Timestamp` и `X-AELEV-Tick-Signature`. Идентификатор — канонический UUID, время — Unix-время в секундах, подпись — `sha256=` и нижний шестнадцатеричный HMAC-SHA256. Строка подписи состоит из `v1`, времени, идентификатора и SHA-256 тела, разделённых `\n` без завершающего переноса. Ключ задаётся через `AELEV_MEDIA_TICK_SECRET`. Допуск времени составляет 300 секунд в обе стороны. Подтверждённый повтор возвращает `duplicate`, новая обработка возвращает `processed` и счётчики порции. Неопределённый результат HTTP обрабатывается прежним идентификатором сигнала.

Секреты подключения задают `AELEV_MEDIA_GITHUB_WEBHOOK_SECRET`, `AELEV_MEDIA_TELEGRAM_WEBHOOK_SECRET` и `AELEV_MEDIA_TICK_SECRET`. Маршрут использует свой секрет. Редакторский бот отдельно проверяет `AELEV_MEDIA_EDITORIAL_BOT_WEBHOOK_SECRET` на `/webhooks/telegram-editorial`. Локальные проверки используют фиктивные значения и изолированную PostgreSQL. [Подключение бота](render-pilot.md#подключить-редакторского-бота-telegram)

### Результаты проверки SEC-02

На локальной PostgreSQL 16.16 прошли 43 теста. Проверены миграция с DEV-01 с сохранением задач, права актора, истечение и отзыв веб-сессии, смена и отзыв секрета, отклонение недействительных событий и повтор подписанного сигнала. Ruff, mypy, `alembic check`, валидация Compose и сборка Docker-образа прошли.
