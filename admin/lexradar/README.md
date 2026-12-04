# ADMIN-01. Управление LexRadar через SSH

## Однократная установка на сервере

1. Подготовьте отдельную непривилегированную учётную запись `lexradar-operator`
   с входом по SSH-ключу. У неё не должно быть других разрешений sudo, в том
   числе через группы. Закрытый ключ остаётся на Windows. Для ключа с парольной
   фразой загрузите его в SSH-агент перед запуском BAT.
2. В root-сессии перенесите и проверьте три серверных файла в закрытом каталоге
   `/root/lexradar-admin-install`. Выполните `systemctl cat lexradar-web.service`
   и `systemctl show -p User -p ExecStart lexradar-web.service`. Сверьте
   `ExecStart`, пользователя `golkonst` и порт 8080 с шаблоном drop-in.
   Сохраните действующие параметры запуска. Если команда отличается, адаптируйте
   проверенный шаблон под фактическую команду и при другом порте обновите URL
   в скрипте. Если сервис уже запущен с `--maintenance`, задайте это значение
   при создании `mode.env` ниже. Если сервис остановлен, ориентируйтесь на
   действующий `ExecStart`.
3. Убедитесь, что четыре устанавливаемых файла ещё отсутствуют. Проверьте, что
   системный unit, его drop-in и каталоги установки принадлежат root и доступны
   для записи только root. Выполните в root-сессии Bash. При любой ошибке
   прервите установку и устраните её перед выдачей доступа оператору.

   ```bash
   cd /root/lexradar-admin-install
   /bin/bash -n lexradar-admin
   visudo -cf lexradar-admin.sudoers

   install -d -o root -g root -m 0700 /etc/lexradar-admin
   install -d -o root -g root -m 0755 /etc/systemd/system/lexradar-web.service.d
   install -o root -g root -m 0755 lexradar-admin /usr/local/sbin/lexradar-admin
   install -o root -g root -m 0600 /dev/null /etc/lexradar-admin/mode.env
   printf '%s\n' 'LEXRADAR_ADMIN_MODE=' > /etc/lexradar-admin/mode.env
   install -o root -g root -m 0644 90-lexradar-admin.conf \
       /etc/systemd/system/lexradar-web.service.d/90-lexradar-admin.conf
   systemd-analyze verify lexradar-web.service
   systemctl daemon-reload

   install -o root -g root -m 0440 lexradar-admin.sudoers /etc/sudoers.d/lexradar-admin
   visudo -c
   sudo -l -U lexradar-operator
   ```

   Для исходного режима обслуживания строка в `mode.env` должна быть
   `LEXRADAR_ADMIN_MODE=--maintenance`. В выводе `sudo -l` должны быть только
   семь точных вызовов скрипта от root. `daemon-reload` перечитывает unit.
   Изменённый `ExecStart` применяется при следующем запуске процесса.

## Windows

Скопируйте каталог [windows](windows) целиком. В `ssh-config.bat` замените
`lexradar.example.invalid` на DNS-имя или IP сервера. Для нестандартного порта
или отдельного ключа можно указать SSH-алиас из `%USERPROFILE%\.ssh\config`.
В обычном SSH-клиенте сверьте отпечаток ключа сервера с отпечатком,
полученным от администратора, и сохраните ключ сервера в `known_hosts`.
BAT использует строгую проверку ключа и подключается без диалога авторизации.

| BAT | Действие |
| --- | --- |
| `Restart.bat` | Перезапускает сервис в сохранённом режиме |
| `Maintenance-ON.bat` | Сохраняет `--maintenance` и перезапускает сервис |
| `Maintenance-OFF.bat` | Сохраняет обычный режим и перезапускает сервис |
| `Status.bat` | Показывает сохранённый режим и статус systemd |
| `Stop.bat` | Останавливает сервис |
| `Start.bat` | Запускает сервис в сохранённом режиме |
| `Logs.bat` | Показывает последние 100 строк журнала сервиса |

Команды Maintenance и Restart также запускают остановленный сервис. Start,
Restart и обе команды Maintenance ждут HTTP 200 от локального `/health`.
При ошибке возвращается ненулевой код. Выбранный режим сохраняется и при
неуспешном запуске. Stop действует до следующего ручного запуска или
перезагрузки сервера с включённым автозапуском. При обычном режиме запускаются
штатные фоновые процессы LexRadar.
