# P0.6: офлайн-проверка повторного контакта

Результат: **PASS** для изолированного P0 и проверенного офлайн-набора. Все три сбоя регрессии воспроизведены на исходном коммите с теми же проверками; новые регрессии в этом наборе не выявлены. Эти старые сбои остаются неисправленными.

## Состав и границы

Исходный HEAD `bd2903d5ef85f899eea605fa50082f95be7c4d43`; при начале третьей попытки присутствовали только два разрешённых неотслеживаемых файла P0.6. История относительно `11d6d84`: `9720ec8` admission, `fabae4c` reservation, `3b14ee7` calendar, `2c92995` CRM evidence adapter, `bd2903d` queue policy. Относительно `9720ec8` добавлены остальные четыре этапа. Изменены только новые модули `src/lexradar/contact_{admission,reservation,calendar,crm_adapter,queue_policy}.py`, соответствующие пять `tests/test_contact_*.py`, документы `docs/contact-{admission,reservation,calendar,crm-adapter,queue-policy}.md` и дополнен `docs/espocrm_lexradar_reference.md`. Существующий производственный код, cron/systemd, production-конфигурация и шаблоны отправки по сравнению с `11d6d84` не изменены. Основной рабочий каталог не открывался и не менялся.

Цепочка: подтверждённый синтетический Sent → локальный утверждённый календарь → fake CRM evidence → admission → SQLite reservation → повторная проверка и PROCESSING → моделируемый эффект → подтверждение. PROCESSING — сохранённое намерение, не гарантия доставки exactly-once. CRM-адаптер принимает нормализованные подтверждённые факты, а не проверяет реальную схему или полноту сам.

## Матрица

| Требование | Покрытие |
|---|---|
| Сквозная цепочка, повторный допуск, новый цикл | `test_repeat_contact_integration.py::test_complete_chain_and_new_cycle` |
| Параллельные процессы, атомарность | `test_contact_reservation.py::test_concurrent_processes_have_one_winner` |
| Crash до/после эффекта, потеря подтверждения | `test_actual_process_crash_boundaries`, `test_lost_confirmation_unknown_and_reconciliation` |
| UNKNOWN и ручная сверка | `test_documented_reconciliation_and_retry`, `test_lost_confirmation_unknown_and_reconciliation` |
| Lease, устаревший владелец | `test_expired_reserved_cannot_start_and_fences_old_owner`, `test_pause_expiry_and_stale_owner` |
| Ответ, отказ, пауза после reservation | `test_changed_evidence_stops_before_effect`, `test_pause_expiry_and_stale_owner`, `test_pause_and_fact_change_before_start` |
| Общий адрес/сетевой дубль | `test_changed_evidence_stops_before_effect`, `test_duplicates_and_shared_recipient` (переданные факты, не реальное выявление дублей) |
| Нет правомерности, история/календарь/хранилище недоступны | `test_missing_prerequisites_block`, `test_storage_unavailable_blocks_without_recreation` |
| Часовые зоны, устаревшие снимки | `test_moscow_day_boundaries`, `test_offsets_and_validity_boundary`, `test_recheck_current_facts` |
| Флаги, недопустимые переходы, Final Offer | `test_flags_and_hard_blocks`, `test_completed_is_terminal_and_invalid_transitions`, `test_final_offer_stays_blocked` |

При исключении CRM evidence в start транзакция откатывается и reservation остаётся RESERVED до отмены или истечения; это блокировка, а не разрешение эффекта. Между финальной проверкой и внешним действием остаётся гонка; согласованность внешних систем и idempotency не доказаны. Флаги включались только в тестовых экземплярах; Legal Red Team не активировалась в приложении.

## Проверки

Все команды pytest: `PYTHONPATH=src PYTHONDONTWRITEBYTECODE=1 /home/golkonst/src/LexRadar/.venv/bin/python -m pytest -p no:cacheprovider -q` плюс перечисленные файлы.

Проверка выполнена с указанным Python и `PYTHONPATH=/tmp/p06-validation/guard:src`: временный `sitecustomize.py` запрещал сетевые соединения и DNS, в том числе в дочерних Python-процессах. Пропусков нет; тесты не отключались и production-код не изменялся.

- `tests/test_repeat_contact_integration.py tests/test_contact_admission.py tests/test_contact_calendar.py tests/test_contact_crm_adapter.py tests/test_contact_reservation.py tests/test_contact_queue_policy.py`: **143 passed, 0 failed, 0 skipped**.
- `tests/test_crm_prepare.py tests/test_control_mailing_settings.py tests/test_control_workflow.py tests/test_hold_boundary.py`: **74 passed, 3 failed, 0 skipped, 33 subtests passed**. `test_web_unknown_email_post_holds_then_recovers_without_duplicate`: HOLD вместо DRAFT_VERIFIED — известный сбой, описанный в `docs/contact-crm-adapter.md`. Дополнительно `WorkflowTest::test_pages_and_real_counters_no_placeholder` ожидает ссылку `/jobs` на каждой странице, а `WorkflowTest::test_preview_submit_actual_worker_and_restart` ожидает текст `succeeded`, когда страница показывает «Успешно». На чистой временной копии `11d6d84`, созданной через `git archive`, все три теста повторно упали на тех же assertion: HOLD вместо DRAFT_VERIFIED, отсутствующий `href="/jobs"`, отсутствующий `succeeded`. Код и тесты этих сценариев не менялись относительно `11d6d84`. Причины и исправления не исследованы; это известные исходные сбои, а не подтверждённые новые регрессии.
- Исходная копия: та же команда pytest с `--tb=short` и тремя адресами `tests/test_crm_prepare.py::PrepareTests::test_web_unknown_email_post_holds_then_recovers_without_duplicate`, `tests/test_control_workflow.py::WorkflowTest::test_pages_and_real_counters_no_placeholder`, `tests/test_control_workflow.py::WorkflowTest::test_preview_submit_actual_worker_and_restart`: **3 failed**, те же assertion, что и в текущем дереве. Копия создана командой `git archive 11d6d84 | tar -x -C /tmp/p06-validation/base`.
- `git diff --check` и проверка двух неотслеживаемых файлов через `git diff --no-index --check /dev/null <файл>`: замечаний к пробелам нет.
- Полный набор проекта не запускался: среди тестов есть локальные HTTP-серверы и подпроцессы, безопасность всего набора без аудита не подтверждена при запрете сетевых операций и обращения к рабочим данным.

## Условия дальнейшей работы

До отдельного внедрения необходимы подтверждённый календарь, проверка реальной схемы CRM и полноты истории, юридическое основание для каждого контакта, план миграции и отката с проверкой восстановления, наблюдаемость и сверка неизвестных исходов, ручное разрешение и испытания в staging. Изолированный P0 не является разрешением на рассылку и не готов к production без отдельной проверки. Реальные сервисы и данные не использовались; никаких писем, публикации, развёртывания, миграций, коммитов или сетевых запросов не выполнялось.

P0_GATE: PASS
