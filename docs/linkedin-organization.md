# Подключение страницы LinkedIn

Адаптер отправляет текст, ссылки и одно изображение JPEG или PNG от имени организации. Он сверяет отправку через LinkedIn Posts API. Приложение использует версию API `202611`. [Публикация](https://learn.microsoft.com/en-us/linkedin/marketing/community-management/shares/posts-api?view=li-lms-2026-11) · [Версии API](https://learn.microsoft.com/en-us/linkedin/marketing/versioning?view=li-lms-2026-11)

## Получить доступ

1. Откройте кабинет LinkedIn для разработчиков. Создайте приложение для своей организации. Запросите доступ к продукту **Community Management API** на вкладке **Products**. Администратор страницы подтверждает связь с приложением. LinkedIn проверяет заявку. [Кабинет разработчика](https://www.linkedin.com/developers/apps) · [Проверка заявки](https://learn.microsoft.com/en-us/linkedin/marketing/community-management-app-review)
2. Откройте генератор токенов LinkedIn. Выберите приложение после одобрения заявки. Выберите поток **3-legged OAuth**. [Генератор токенов](https://www.linkedin.com/developers/tools/oauth/token-generator) · [Генерация токена](https://learn.microsoft.com/en-us/linkedin/shared/authentication/developer-portal-tools)
3. Добавьте `w_organization_social` для отправки и `r_organization_social` для чтения постов. Добавьте `rw_organization_admin`, чтобы приложение могло проверить роль и читать статистику. Подтвердите доступ с аккаунта администратора страницы. Скопируйте токен. [Права доступа](https://learn.microsoft.com/en-us/linkedin/marketing/increasing-access)
4. После истечения срока или отзыва токена получите новый токен. Сохраните его в панели.

## Подключить страницу

1. Откройте **Настройки → Площадки и адаптеры**. Добавьте площадку. Укажите адрес вида `https://www.linkedin.com/company/example` для нужного языка. Приложение выберет адаптер LinkedIn.
2. Вставьте токен в поле **Токен доступа LinkedIn**. Приложение проверит право на страницу из формы и зашифрует токен. Если языки ведут на разные страницы, настройте доступ для каждой страницы.
3. Откройте **Проверить маршрут**. Согласуйте контрольный текст. Отправьте его. После проверки маршрута выпустите обычный пост с фото. Проверьте его на странице.

## Отправка и статистика

При публикации фото приложение сначала передаёт изображение в Images API. LinkedIn обрабатывает файл в фоновом режиме. Пока LinkedIn обрабатывает фото, очередь проверяет тот же ID изображения при следующем запуске. После обработки приложение отправляет один пост со ссылками, текстом и ID изображения. [Images API](https://learn.microsoft.com/en-us/linkedin/marketing/community-management/shares/images-api?view=li-lms-2026-11)

Если LinkedIn не подтвердил результат создания поста, попытка ждёт сверки. Приложение проверяет автора, текст и вложение по ID поста из ответа LinkedIn.

Адаптер ограничивает длину текста 3 000 единицами UTF-16. В подсчёт входят заголовок, ссылки, теги и знаки экранирования, которые требует LinkedIn. [Формат текста](https://learn.microsoft.com/en-us/linkedin/marketing/community-management/shares/little-text-format?view=li-lms-2026-11)

Приложение читает число подписчиков и счётчики органического поста. В отчёт входят показы, уникальные показы, клики по посту, реакции, комментарии и репосты. Приложение показывает счётчик, когда LinkedIn возвращает число. [Статистика постов](https://learn.microsoft.com/en-us/linkedin/marketing/community-management/organizations/share-statistics?view=li-lms-2026-11)
