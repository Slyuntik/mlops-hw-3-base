# NimbusDesk

Агент поддержки с поиском по документации, памятью между диалогами и подтверждением заявок. [Условие](ASSIGNMENT.md) · [Отчёт и результаты](reports/REPORT.md)

## Запуск

На Apple Silicon нужны Docker Desktop, Python 3.14 и около 3 ГиБ для весов Qwen и E5. При первой загрузке весов нужен интернет. Из корня репозитория запустите сервер моделей.

```bash
python3.14 -m venv .venv
.venv/bin/pip install -r requirements-model.txt
.venv/bin/python model.py
```

Во втором терминале

```bash
make up
make seed
make health
make test
```

После `make seed` в индексе 22 фрагмента. Повторный запуск сохраняет это число и существующие заявки. Токены создаются при запуске в локальном `.env`. API доступен на [localhost:8080/docs](http://127.0.0.1:8080/docs). Для тестов без весов достаточно `make up test`.

`make down` сохраняет том. `make clean` удаляет контейнеры, сеть и том PostgreSQL проекта nimbus-hw3 со всеми диалогами, памятью, трассами и созданными заявками. Выгрузки в reports и локальные токены остаются на диске. Сервер моделей завершается Ctrl+C в первом терминале.

## Живая демонстрация

```bash
cli() { docker compose exec -T agent python client.py "$@"; }
cli "Можно ли на Team загрузить файл 1025 МиБ?"
cli "Есть ли массовый сбой загрузки?"
cli --memory client_os Linux
cli --session next "Для какой ОС я просил инструкции?"
cli --session next "Подготовь обращение: медленная загрузка"
```

В первом ответе ожидается ссылка на upload_limits v2, во втором — upload/eu и INC-17. Новый диалог использует Linux. Скопируйте UUID из строки «Черновик» в переменную proposal. Первой строкой CLI печатает отдельный идентификатор запроса.

```bash
read proposal
cli --session next --confirm "$proposal" --key "confirm-$proposal"
cli --session next --confirm "$proposal" --key "confirm-$proposal"
cli "Покажи T200"
cli --memory client_os Windows
cli --memory client_os ""
cli --traces
```

Повтор вернёт прежний номер. Alice получит отказ для T200. Пустое значение удаляет факт. Для просмотра шагов одного запроса используйте `cli --traces UUID`. Клиент показывает сохранённый JSON из PostgreSQL. В POST /chat нужны Bearer-токен из .env, session, key и одно поле text или proposal. SSE передаёт объекты id, text и state. При ошибке после части текста результат неполный. Повтор с тем же ключом начинает новый поток с начала. Сохранённый успешный ответ возвращается целиком.

```bash
docker compose exec -T agent python -m pytest -q -k 'action or documents'
make up CONFIG=candidate
make health
cli --traces
make up CONFIG=baseline
make health
cli --traces
```

Тест action обрывает HTTP-ответ после записи и сверяет номер и количество строк. Тест documents заменяет версию в откатываемой транзакции и проверяет доступ двух ролей. При переключении конфигурации старые запросы остаются доступны по UUID.

## Оценка

```bash
make eval CONFIG=baseline
make eval CONFIG=candidate
make load CONFIG=baseline CONCURRENCY=1
make load CONFIG=baseline CONCURRENCY=4
make load CONFIG=baseline CONCURRENCY=8
make release
```

Запускайте команды последовательно. Каждый прогон перезаписывает свой файл в `reports/`. После новой оценки обновите ручную разметку в `reports/review.jsonl` перед запуском `make release`.
