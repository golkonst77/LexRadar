# Отраслевые обзоры LexRadar

Из корня проекта в окружении с установленными зависимостями LexRadar и Chromium:

```bash
PYTHONPATH=src python3 scripts/render_industry_review.py industry-reviews/MED.json /home/golkonst/Industry_Review_MED_v1.0.pdf
```

Скрипт использует Chromium Playwright или бинарник из `LEXRADAR_CHROMIUM_PATH`.
Он создаёт новый локальный PDF в пределах двух страниц A4.
Для BEAUTY, FITNESS, BUILD и REALTY добавьте по JSON-файлу по образцу MED.
В `impact` указывайте фактическое последствие, в необязательном
`statutory_penalty` — отдельно подтверждённую санкцию по закону.
До юридического утверждения сохраняйте `HOLD`. После утверждения укажите
`APPROVED`, имя ответственного в `approved_by` и дату в `approved_on`
в формате ДД.ММ.ГГГГ. Генератор работает локально и не отправляет материалы.

## Проверка кандидатов MED · 04.12.2026

| Кандидат | Результат |
| --- | --- |
| НАКФФ, дело № 5-1258/252/2026, судебный участок № 252 | HOLD. Октябрьская публикация описывает ч. 16 ст. 13.11 КоАП РФ. Постановление и назначенная сумма по первоисточнику не сверены. Эпизод исключён. [Публикация от 09.10.2026](https://originsecurity.ru/2026/10/09/chastnuyu-kliniku-nakff-oshtrafovali-za-utechku-dannyh-paczientov-posle-kiberataki/) |
| № 05-1066/66/2026 и связанные постановления | HOLD. Официальная карточка недоступна для сверки, полный комплект постановлений о клинике и главвраче не проверен. Эпизод исключён. [Карточка участка № 66](https://mos-sud.ru/66/cases/admin/details/0ad843a5-e28e-4670-85de-3d67253643ed), [разбор](https://kpib.ru/stati/shtraf-klinike-za-politiku-i-soglasiya/) |
| Челябинск, № 2а-1122/2026 | Сверены решение, карточка и сообщение от 09.06.2026 об итогах дела. [Решение](https://zpp.rospotrebnadzor.ru/Show/File/64529), [карточка](https://zpp.rospotrebnadzor.ru/adjudications/regional/574695), [сообщение](https://zpp.rospotrebnadzor.ru/news/federal/574696) |
| № 2-2422/2025 | Включена резолютивная часть по доступной копии. Официальная карточка и вступление решения в силу требуют сверки. [Копия решения](https://sudact.ru/regular/doc/ZeqIboSxkgQP/) |

Для финансового примера добавлено дело № 2-2392/2022. В обзоре указан итог
первой инстанции по [тексту решения](https://zpp.rospotrebnadzor.ru/adjudications/federal/41RS0001-01-2022-001754-63).
