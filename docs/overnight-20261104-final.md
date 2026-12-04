# Итог автономной ревизии LexRadar — 04.11.2026

**Вердикт: blockers для production ready. Подготовлен локальный production pilot для работы под контролем оператора; допуск после утренней приёмки.** Изменения не развёрнуты: работающий процесс не перезапускался. Нет доказательства полного восстановления из имеющихся backup; прямой compact использует старое оформление; входящие ответы/отказы требуют ручной обработки. Пилот не означает гарантии юридической точности, доставки или отсутствия всех конкурентных гонок.

Старт около 20:24 МСК. Завершение: 2026-11-04T20:42:35+03:00. Работа уложилась в 2 часа по AGENTS.md (приоритет над ночным ориентиром 6 часов). CRM API и live браузер не вызывались, действующие процессы не останавливались/не перезапускались; рабочие данные не записывались. Ошибочная попытка нового старта при оформлении отчёта заблокирована до Jobs/worker; отдельный раздел ниже описывает инцидент. Использовались SQLite mode=ro, чтение файлов и временные фикстуры. Jobs/MVPJobs без конструктора использовался только как адаптер чтения; экземпляры worker не создавались.

## Что изменено этой ревизией

| Файл / функция | Реальное изменение |
|---|---|
| control_mvp.py:145 MVPHandler.respond | Нейтральный footer вместо неподтверждённого утверждения об отключённой рассылке |
| control_mvp.py:382 holds_page | GET-сортировка, поиск по категории, warning источника, обезличенная статистика /holds?format=stats |
| control_mvp.py:746 home | Нет сравнения строки «—» с int при недоступной CRM-истории; кнопка остаётся отключённой |
| control_mailing.py:320 Mailing.html | Нет падения при отказе API до списка слотов; проверка уникальности/графика будущих слотов; UTC/offset и будущая dateSent; точные подписи запаса/горизонта |
| control_followup.py:327 Followup.html | Только текст: праздничные дни отдельно не учитываются; расчёт срока и POST не менялись |
| scripts/check_overnight_backup.py:11 inspect, :52 main | Read-only проверка bundle/gzip/tar и агрегатный inventory; без извлечения/восстановления/CRM |
| docs/overnight-20261104-sales-prototype.html | Учебный макет семи исходов контакта, следующей даты и примечания; только память вкладки |
| docs/espo-integration.md, docs/espocrm_lexradar_reference.md | Добавлено по 15 строк о пределах ревизии; старый текст сохранён полностью |
| docs/overnight-20261104-*.md | Baseline, progress, карта рисков, HOLD, sales, mailing, proposals, UI, recovery и этот итог |

Предыдущие реализации /holds, control_followup.py, автоматической подготовки Draft и очереди существовали до начала; не приписываются этой работе. Собственный патч относительно начальных файлов: `/tmp/lexradar-overnight-20261104/own-changes.patch` (новые файлы остаются отдельно в рабочем дереве). В трёх Python-модулях изменены только указанные функции отображения: это проверено сравнением AST с исходными снимками. В частности, Mailing.cycle/start и observation/commercial_decision не менялись. Чужие изменения сохранены. Коммитов 0, push 0; staging не выполнялся.

## Что исследовано без изменения

Jobs и его restart/close/locks, постановка и дедупликация сайтов, Parser contract, внешний compact, сохранённые результаты и current_offers, READY/HOLD/REJECT, binding и hashes, CRM preview/confirm и journals, старая и новая очереди mailer, контроль продаж, исходящие шаблоны и архивы. Точки записи выделены отдельно от GET. Квалификация, юридические тексты, цены, генератор, рабочие PDF/HTML, state, разрешения и отправка не менялись.

Подробности по этапам: [архитектура/риски](overnight-20261104-architecture.md), [HOLD](overnight-20261104-hold.md), [продажи](overnight-20261104-sales.md), [КП](overnight-20261104-proposals.md), [рассылка](overnight-20261104-mailing.md), [UI](overnight-20261104-ui.md), [восстановление](overnight-20261104-recovery.md), [baseline](overnight-20261104-baseline.md), [checkpoint](overnight-20261104-progress.md).

## Агрегаты read-only выборки

- 268 уникальных нормализованных доменов; 268 проверенных; активных jobs на момент чтения 0.
- Последние HOLD: **184 = 147 без подтверждённых признаков + 19 на ручную проверку доказательств + 18 технических**; identity/unknown — 0. Индекс сообщил 3 предупреждения.
- 84 актуальных КП прошли существующую проверку пары/привязки; пустых названий и полностью пустых контактов в них 0. Это не доказывает пригодность каждого контакта или юридическое качество. В этой выборке сохранённых КП с поздним non-READY — 0; схема в целом допускает их сохранение.
- Локальная mailing-история: SENT 48, SCHEDULED 7, WAITING_APPROVAL 1. Это не свежая независимая CRM-сверка.
- Контроль: snapshot 48 записей, actions deferred 2, events 2, blocked 0, отсутствующих date_sent 0. Последняя сохранённая проверка около 20:02 МСК; прежний экран 46 ожидающих/2 отложенных согласуется с этим снимком, но не перепроверялся через live UI.

Утром числа могут измениться из-за новых задач, завершения анализа, доступности/изменения результатов, времени next_due и границ индекса. Последний анализ берётся по rowid, не из CRM; исторический READY и поздний HOLD могут сосуществовать. Между SQLite, каталогом и файлами нет общего транзакционного snapshot.

## Риски и нерешённое

| Уровень | Статус | Что осталось |
|---|---|---|
| P0 | Предположение, двойная отправка не подтверждена | Конкурирующий внешний писатель CRM между GET Draft и PUT sendAt; локальные locks не дают транзакции CRM. Worker ночью не исправлялся; безопасный план в mailing/architecture |
| P1 | Подтверждено | Старт/останов Jobs меняют незавершённые статусы; старт публикует review и может чистить старые КП. Диагностический запуск и слепой restart опасны |
| P1 | Подтверждено | Проверенные backup не содержат актуальный followup и полный набор legacy mailer/journals; согласованность живого tar не доказана |
| P1 | Подтверждено | Прямой compact закрепляет старые бренд и срок; web-wrapper исправляет их на своём пути. Compact оставлен нетронутым |
| P1 | Подтверждено | Входящие ответы/bounce не закрывают задачи; локальный отказ не блокирует рассылку глобально. Требуется ручная работа в EspoCRM |
| P2 | Подтверждено | Много синхронных GET в mailing UI, ограниченный индекс, нет праздничного календаря, неполная визуальная приёмка и косметика навигации |

Исправленные P1: падение прогноза при отказе API, недостоверный запас на дублях/неправильном графике, падение главной при неизвестной истории CRM. P0 факт этой ревизией не обнаружен; отсутствие факта не является гарантией.

## Автоматически проверено

- py_compile: control_mvp.py, control_mailing.py, control_followup.py, scripts/check_overnight_backup.py; bytecode направлен в /tmp.
- git diff --check всего tracked diff — успешно. Новые/untracked собственные файлы дополнительно проверены на trailing whitespace.
- 5 существующих tests/test_approved_proposal_084.py — passed, последний прогон 0.13 с; без сети и реальных PDF.
- Временный smoke: реальный read-only workflow (~1.6 с), уникальность HOLD, фильтр 18, агрегаты и их allowlist, HTML-экранирование, отсутствие POST, fallback главной.
- Прогноз: 6 сценариев дат/слотов и 3 стадии отказа API; журнал фикстуры побайтно не изменился. Только FakeAPI, socket.connect/getaddrinfo запрещены.
- Продажи: рабочие дни/зоны, сохранение в новой инстанции на временной SQLite, revision replay, отказ Account, отказ CRM с сохранением snapshot. Рабочий followup.connect/refresh не вызывался.
- КП: синтетические бренд/срок/дата/экранирование; привязка пары, неверный домен/review.job, изменённый/отсутствующий PDF; дедупликация вымышленной сети и отсутствие объединения общих названий. Без Jobs constructor.
- Backup: git bundle verify; gzip CRC и tar inventory двух архивов, без извлечения. Скрипт проверен на обычном/опасном/обрезанном/невалидном архиве.
- Макет: Node-проверка обязательной даты для повторного контакта и текстового вывода. Сохранения/сети в макете нет.

Проверки фикстур сохранены только в /tmp, постоянные новые тесты не добавлялись. Полного pytest/E2E, повторного аудита/парсинга, физической PDF-генерации, CRM-записи, live GET и восстановления не было. Состояние всех файлов production целиком не хешировалось: независимые действующие процессы могли продолжать работу. Утренний запуск получит новый код только после согласованного перезапуска.

## Максимум пять утренних действий

1. **Установить текущего владельца панели/worker — 1–2 минуты, на хосте.** Сопоставить PID/порт/lock; свободный lock между циклами не доказывает отсутствия потока. Здесь host PID не виден.

```bash
pgrep -f 'control_mvp[.]py|control_center[.]py|mailer_v2[.]py|lexradar_deals[.]py'
ss -ltnp 'sport = :8080'
lslocks -o PID,TYPE,MODE,PATH
```

2. **Проверить отсутствие активных jobs — 5–10 секунд.** Непустой результат или ошибка чтения запрещают дальнейший restart; повторить непосредственно перед ним.

```bash
python3 - <<'PY'
from pathlib import Path
import sqlite3
p = Path('.control-center-state/jobs.sqlite3').resolve()
with sqlite3.connect(p.as_uri() + '?mode=ro', uri=True) as db:
    print(db.execute("SELECT status,count(*) FROM jobs WHERE status IN ('pending','queued','running') GROUP BY status").fetchall())
PY
```

3. **Проверить backup — 10–30 секунд для команды, 5–10 минут для сверки.** Перед обслуживанием нужен отдельный актуальный согласованный snapshot, включающий followup и mailer. Если его нет, restart/restore отложить; процедура в recovery runbook.

```bash
python3 scripts/check_overnight_backup.py /home/golkonst/lexradar-backups/2026-11-03/web-control-5782753.bundle /home/golkonst/lexradar-backups/2026-11-03/web-control-working.tar.gz /home/golkonst/lexradar-backups/2026-11-03/operational-data.tar.gz
```

4. **Ручной restart — 1–3 минуты, только после условий 1–3.** Дополнительно исключить незавершённую CRM-подготовку и mailing-цикл, закрыть новые действия операторов, принять стартовые побочные эффекты. В своём foreground-терминале Ctrl+C, дождаться завершения старого процесса и освобождения порта/worker.lock, затем один запуск ниже. При неизвестном владельце — пропустить. Не применять kill/systemctl. Запуск включает mailing и может планировать ранее разрешённые письма; при запрете таких действий его не выполнять.

```bash
python3 control_mvp.py --parser-dir /home/golkonst/lexradar-data --results-dir /home/golkonst/src/LexRadar-compact --port 8080
```

5. **Ручная приёмка — 3–5 минут.** После штатного старта проверить /health, в браузере /holds (категории/ссылки/JSON), /mailing (подписи/предупреждения), /followup (свежесть/отложенные). Не нажимать CRM/контактные POST-действия и не отправлять тестовое письмо. Открытие HOLD-страницы при доступном desktop:

```bash
xdg-open http://127.0.0.1:8080/holds
```

Нет разрешения на автоматический follow-up/звонки, прямой выпуск compact и изменение расписания.

## Инцидент при оформлении отчёта

Около 20:41 МСК вложенный маркер PY преждевременно закрыл shell heredoc с текстом этого отчёта. Shell попытался исполнить часть документируемых команд. Read-only проверка backup повторилась; команда нового control_mvp.py дошла до создания socket в ThreadingHTTPServer и завершилась PermissionError errno=1. Это нарушение запланированной границы «не пытаться запускать»; ошибка не скрывается. По порядку main создание сокета предшествует инициализации Jobs/Followup/Mailing, поэтому конструктор Jobs, worker и цикл отправки не были достигнуты. Действующие процессы не останавливались/не перезапускались, новый сервер не запущен, CRM-запросы и запись state этой командой не выполнялись. xdg-open отсутствует. После инцидента отчёт дописан через apply_patch, без shell-интерпретации примеров. Импорт мог обновить локальный __pycache__, это не запуск рабочих задач. Отсутствие процессов хоста в namespace не используется как доказательство их состояния.

## Git на завершение

HEAD и ветка не изменены. Вывод ниже включает чужие исходные правки; общий diff --stat не равен объёму ревизии, новые untracked файлы в него не входят. Собственные изменения перечислены выше; исходное состояние в baseline.

```bash
git status --short
```

```text
 M "approved-templates/\320\232\320\237 LexRadar__v2_5.html"
 M control_analysis.py
 M control_analysis_runner.py
 M control_center.py
 M control_enrichment.py
 M control_mailing.py
 M control_mvp.py
 M docs/espo-integration.md
 M docs/espocrm_lexradar_reference.md
 M src/lexradar/client_proposal.py
 M src/lexradar/crm_prepare.py
 M src/lexradar/espo_email.json
 M src/lexradar/espo_export.py
 M src/lexradar/proposal_export.py
 M tests/test_approved_proposal_084.py
 M tests/test_crm_prepare.py
 M tests/test_espo_export.py
?? .github/
?? backup-anikina-20261102-152931/
?? backup-offers-20261102-154026/
?? commercial-refresh-20261102/
?? control_center.py.before-fonts
?? control_center.py.before-full-width
?? control_center.py.before-large-text
?? control_followup.py
?? control_mailing.py.backup-20261103-130722
?? control_mailing.py.backup-20261103-130846
?? control_mailing.py.bak-forecast
?? control_mailing.py.before-dashboard
?? control_mvp.py.before-clean-cards
?? crm-prepare-only
?? current-ready-pdfs.txt
?? docs/control-center-morning-check-20261030.md
?? docs/hold-triage-20261104.md
?? docs/overnight-20261104-architecture.md
?? docs/overnight-20261104-baseline.md
?? docs/overnight-20261104-final.md
?? docs/overnight-20261104-hold.md
?? docs/overnight-20261104-mailing.md
?? docs/overnight-20261104-progress.md
?? docs/overnight-20261104-proposals.md
?? docs/overnight-20261104-recovery.md
?? docs/overnight-20261104-sales-prototype.html
?? docs/overnight-20261104-sales.md
?? docs/overnight-20261104-ui.md
?? examples/
?? lexradar-followup-report.md
?? lexradar-followup-ui-report.md
?? "on` \321\201 \320\277\320\276\320\264\321\202\320\262\320\265\321\200\320\266\320\264\320\265\320\275\320\270\320\265\320\274 \320\277\320\276\320\273\321\214\320\267\320\276\320\262\320\260\321\202\320\265\320\273\321\217 \320\270 \321\204\320\260\320\272\321\202\320\270\321\207\320\265\321\201\320\272\320\270\320\274 \320\262\321\200\320\265\320\274\320\265\320\275\320\265\320\274. \320\235\320\265 \320\270\320\267\320\274\320\265\320\275\321\217\320\271 \321\201\320\276\320\264\320\265\321\200\320\266\320\270\320\274\320\276\320\265 \320\277\320\260\320\272\320\265\321\202\320\260."
?? scripts/check_overnight_backup.py
?? src/lexradar/crm_networks.py
?? src/lexradar/crm_prepare.py.bak-20261103-090808
?? tests/test_hold_boundary.py
```

```bash
git diff --stat
```

```text
 .../\320\232\320\237 LexRadar__v2_5.html"          | Bin 114558 -> 114582 bytes
 control_analysis.py                                |   2 +-
 control_analysis_runner.py                         |   4 +
 control_center.py                                  |   4 +-
 control_enrichment.py                              |   2 +
 control_mailing.py                                 |  34 ++--
 control_mvp.py                                     | 120 ++++++++++++-
 docs/espo-integration.md                           |  85 +++++++++
 docs/espocrm_lexradar_reference.md                 |  85 +++++++++
 src/lexradar/client_proposal.py                    |   4 +-
 src/lexradar/crm_prepare.py                        | 123 +++++++++----
 src/lexradar/espo_email.json                       |   6 +-
 src/lexradar/espo_export.py                        | 197 ++++++++++++++++++++-
 src/lexradar/proposal_export.py                    |   2 +-
 tests/test_approved_proposal_084.py                |   2 +-
 tests/test_crm_prepare.py                          |  44 +++++
 tests/test_espo_export.py                          |  18 +-
 17 files changed, 662 insertions(+), 70 deletions(-)
```

Созданные коммиты: **нет**. Публикации и push: **нет**.
