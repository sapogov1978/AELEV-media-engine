# Подключение профиля Threads

Адаптер использует официальный API Meta. Он отправляет в профиль текст, ссылки и одну фотографию JPEG или PNG с подписью. Прямой API Meta указывает квоту публикаций. На дату проверки в документации Meta отсутствует тариф за пост. [Квота API](https://developers.facebook.com/documentation/threads/troubleshooting#retrieve-quota-limits)

## Настроить приложение Meta

1. Откройте кабинет разработчика Meta. Создайте приложение с вариантом «Access the Threads API». [Кабинет Meta](https://developers.facebook.com/apps/)
2. В настройках Threads добавьте разрешения `threads_content_publish` и `threads_manage_insights`. Разрешение `threads_basic` входит в этот вариант приложения. [Разрешения и настройки](https://developers.facebook.com/documentation/development/create-an-app/threads-use-case)
3. Откройте **App roles → Roles**. Добавьте тестовый профиль как **Threads Tester**. Войдите в этот профиль и примите приглашение в разделе **Website permissions**. Для подключения пользователей без роли Meta требует проверку разрешений и публикацию приложения. [Настройки профиля Threads](https://www.threads.com/settings/account) · [Режим тестирования](https://developers.facebook.com/documentation/threads/get-started#threads-testers)

## Подключить профиль

1. В Media Engine откройте **Настройки → Площадки и адаптеры**. Добавьте площадку. Включите нужный язык и сохраните адрес профиля вида `https://www.threads.com/@editor`. Вместо `editor` укажите имя своего профиля.
2. Для разных профилей по языкам выберите отдельный доступ. Если выбран один профиль для всех используемых языков, можно использовать общий доступ.
3. Раскройте «Подключить аккаунт». Скопируйте адрес возврата из формы. В кабинете Meta добавьте его в **Settings → Client OAuth Settings** именно у варианта Threads.
4. Возьмите **Threads App ID** и **Threads App Secret** из настроек варианта Threads. Вставьте эти данные в форму Media Engine. Нажмите «Подключить через Threads». Войдите в профиль, адрес которого сохранён в площадке, и подтвердите разрешения. [Поля приложения Threads](https://developers.facebook.com/documentation/development/create-an-app/threads-use-case#settings)
5. Откройте «Проверить маршрут». Согласуйте контрольный текст и отправьте его. Проверьте, что он появился в нужном профиле. После подтверждения маршрута выпустите обычный пост с фотографией.

Статистика использует доступ профиля. При выданном `threads_manage_insights` приложение может читать число подписчиков и счётчики своих постов. Данные зависят от ответа Meta. При истекшем или отозванном доступе откройте «Обновить доступ». [Статистика Threads](https://developers.facebook.com/documentation/threads/insights) · [Срок доступа](https://developers.facebook.com/documentation/threads/get-started/long-lived-tokens)

## Публикация и проверка

Приложение считает до 500 единиц в итоговом тексте. В расчёт входят заголовок, подпись, ссылки и теги. Эмодзи считаются по длине UTF-8. Meta скачивает фото по ссылке с временной подписью. Она открывает только выбранный файл на 15 минут. Бакет редакции остаётся закрытым. [Форматы и ограничения](https://developers.facebook.com/documentation/threads/posts)

При потере ответа после запроса на публикацию приложение проверяет состояние созданного контейнера. Если Meta подтвердила публикацию без ID поста, приложение завершает доставку. Для этого поста статистика по ID недоступна. При неизвестном результате очередь ожидает сверки. [Состояния контейнера](https://developers.facebook.com/documentation/threads/troubleshooting)
