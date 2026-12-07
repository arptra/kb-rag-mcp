# GigaCode / Qwen Code Model API

Самостоятельный HTTP-сервис поверх терминального Qwen Code. Каталог можно скопировать
в отдельный репозиторий: у него собственный `pyproject.toml`, пакет и тесты. Импортов
`corporate_kb`, RAG, LangGraph, портала или настроек родительского проекта нет.

API принимает текстовую историю, модель и усилие рассуждения, запускает CLI и возвращает
ответ в формате Chat Completions. Это **подмножество** такого интерфейса: без streaming,
изображений и function calling. Неподдерживаемые параметры возвращают ошибку, а не
игнорируются.

Сервис поддерживает HTTPS с отдельными файлами полной цепочки сертификатов и приватного
ключа. [Настройка HTTPS](#https-полная-цепочка-и-приватный-ключ) доступна через флаги
`--ssl-certfile` / `--ssl-keyfile` и переменные окружения.

## Запуск

Требования: macOS или Linux, Python 3.12+, настроенный Qwen Code **0.22.0**.
Сначала войдите в CLI обычным способом в терминале и убедитесь, что он отвечает на запросы.
Сервис использует ту же авторизацию и текущий протокол провайдера.

### Готовый скрипт с export и HTTPS

[`start-api.sh`](start-api.sh) содержит все настройки сервера в блоке `export` в начале
файла. Его можно запускать из любого рабочего каталога. Нужен весь каталог модуля:
скрипт использует находящийся рядом `src/`.

1. Положите свою полную цепочку в `modules/gigacode-api/certs/fullchain.pem`,
   а соответствующий приватный ключ — в `modules/gigacode-api/certs/privkey.pem`.
   Если файлы уже лежат в другом месте, поменяйте два пути в начале скрипта.
2. При необходимости задайте точный ID модели и усилие в
   `GIGACODE_API_DEFAULT_MODEL` и `GIGACODE_API_DEFAULT_REASONING_EFFORT`.
   Пустые значения сохраняют выбор из настроек CLI; поля запроса имеют приоритет.
3. Из корня репозитория запустите:

```bash
bash modules/gigacode-api/start-api.sh
```

Уже заполнены: интерфейс `0.0.0.0`, порт `8790`, HTTPS, два параллельных запроса,
таймаут генерации 180 секунд, ожидание очереди 30 секунд и лимиты размеров.
Команда выбирается автоматически: установленный `gigacode`, иначе `qwen`.
Ожидаемая версия остаётся `0.22.0`; требования к совместимому форку приведены ниже.

При первом запуске скрипт создаёт отдельную `.venv` и устанавливает зависимости
модуля через `pip`. При следующих запусках готовое окружение используется повторно.
Для установки применяются ваши настройки pip/Nexus и корпоративного CA; при необходимости
задайте `GIGACODE_API_PYTHON` — путь к Python 3.12+.

Bearer-токен генерируется автоматически один раз и сохраняется рядом со скриптом
в `.api-token` с правами `0600`. Файл исключён из Git. Токен используется повторно
и не выводится в журнал. Заданный через окружение `GIGACODE_API_API_KEY` имеет приоритет.
Пароль зашифрованного HTTPS-ключа передаётся через `GIGACODE_API_SSL_KEYFILE_PASSWORD`.

Проверка настроек и пары сертификат/ключ без открытия порта:

```bash
bash modules/gigacode-api/start-api.sh --check
```

Эта команда также подготавливает окружение и токен. Она не запускает CLI и не проверяет
его версию, вход или доступность модели. Параметры можно менять в начале скрипта
или перед запуском через окружение, например:

```bash
GIGACODE_API_PORT=8791 GIGACODE_API_DEFAULT_REASONING_EFFORT=high \
  bash modules/gigacode-api/start-api.sh
```

Пример обращения к запущенному сервису из корня репозитория
(замените имя сервера на имя из вашего сертификата):

```bash
curl https://api.example.internal:8790/v1/chat/completions \
  -H "Authorization: Bearer $(cat modules/gigacode-api/.api-token)" \
  -H 'Content-Type: application/json' \
  -d '{"messages":[{"role":"user","content":"Привет!"}]}'
```

При собственном токене используйте его вместо содержимого `.api-token`.
Для корпоративного CA добавьте `--cacert /path/to/corporate-root-ca.pem`.
Скрипт работает в foreground; остановка — `Ctrl+C`.

### Ручной запуск

```bash
cd modules/gigacode-api
python3.12 -m venv .venv
.venv/bin/python -m pip install -e .
.venv/bin/gigacode-api
```

Адрес по умолчанию: `http://127.0.0.1:8790`.

```bash
curl http://127.0.0.1:8790/health
curl http://127.0.0.1:8790/v1/capabilities
curl http://127.0.0.1:8790/v1/models
```

Можно запустить через `python -m gigacode_api` либо указать параметры запуска:

```bash
.venv/bin/gigacode-api --command /opt/homebrew/bin/qwen --port 8790
```

Для совместимой сборки GigaCode задайте `GIGACODE_API_COMMAND=gigacode`. Проверка версии
сравнивает точный вывод `--version` с `GIGACODE_API_CLI_VERSION` (по умолчанию `0.22.0`).
Менять эту настройку следует после проверки совместимости сборки: она должна поддерживать
флаги и настройки Qwen 0.22.0, включая `--safe-mode`, `--system-prompt`,
`--max-tool-calls=0`, `--chat-recording=false` и `QWEN_CODE_SYSTEM_SETTINGS_PATH`.
Одного переименования команды для произвольного старого форка недостаточно.

## Запрос к модели

`model` — точный ID модели, доступной текущему провайдеру CLI. В примере замените
`your-model-id` на свой ID; можно вовсе убрать поле и использовать модель по умолчанию.

```bash
curl http://127.0.0.1:8790/v1/chat/completions \
  -H 'Content-Type: application/json' \
  -d '{
    "model": "your-model-id",
    "reasoning_effort": "high",
    "messages": [
      {"role": "system", "content": "Отвечай кратко по-русски."},
      {"role": "user", "content": "Объясни разницу между Kafka и RabbitMQ."}
    ]
  }'
```

Ответ:

```json
{
  "id": "chatcmpl-...",
  "object": "chat.completion",
  "created": 0,
  "model": "your-model-id",
  "choices": [{
    "index": 0,
    "message": {"role": "assistant", "content": "Ответ модели"},
    "finish_reason": "stop"
  }]
}
```

`created` в настоящем ответе — Unix timestamp. `usage` присутствует, если CLI сообщил
число токенов. Ответ возвращается целиком после завершения генерации.

| Поле | Значение |
| --- | --- |
| `messages` | Непустой массив текстовых сообщений `system`, `user`, `assistant`; нужен хотя бы один `user` |
| `model` | Необязательный ID, передаваемый как `--model`; смена протокола авторизации не выполняется |
| `reasoning_effort` | Необязательно: `low`, `medium`, `high`, `xhigh`, `max` |
| `stream` | Только `false`; по умолчанию `false` |

`reasoning_effort` задаёт нативную настройку Qwen, аналогичную `/effort`: временные
`model.reasoningEffort` и `generationConfig.reasoning.effort` выбранной модели. Это
не лимит инструментов и не добавленная фраза в промпте. Конкретный провайдер переводит
уровень в собственные параметры и может ограничивать доступные уровни. У моделей без
поддержки рассуждений настройка не добавляет такую способность.

Если у активной модели есть несовместимые `samplingParams` или поля рассуждений в
`extra_body`, API возвращает `unsupported_reasoning_configuration`: иначе CLI мог бы
незаметно перекрыть переданное усилие. Можно убрать конфликт из настроек CLI или не
передавать `reasoning_effort`. Общие файлы настроек сервис не изменяет.

## Маршруты

| Метод и путь | Назначение |
| --- | --- |
| `GET /health` | Проверка HTTP-процесса; не проверяет вход и доступность модели |
| `GET /v1/capabilities` | Проверка бинарника/версии и поддерживаемые параметры API |
| `GET /v1/models` | ID из локальных настроек активного протокола; это не запрос каталога к провайдеру |
| `POST /v1/chat/completions` | Генерация ответа |

Список включает модель из настроек или переменных окружения активного протокола,
если она явно задана. Он может быть пустым при использовании только встроенного
выбора CLI. Отсутствие ID в списке не запрещает передать его явно.

Ошибки имеют форму `{"error":{"message":"...","type":"...","param":null,"code":"..."}}`.
Некорректный запрос — 400, отсутствие API-токена — 401, превышение тела — 413,
таймаут очереди — 429, ошибка CLI — 502, недоступная/несовместимая версия — 503,
таймаут генерации — 504. Сырые stdout/stderr и настройки с ключами в HTTP-ошибки не попадают.

## Настройки сервера

Настройки читаются только из переменных окружения с префиксом `GIGACODE_API_`.
Родительский `.env` автоматически не загружается.

| Переменная | По умолчанию | Назначение |
| --- | --- | --- |
| `GIGACODE_API_COMMAND` | `qwen` | Путь/имя исполняемого файла без дополнительных аргументов |
| `GIGACODE_API_CLI_VERSION` | `0.22.0` | Ожидаемый точный вывод `--version` |
| `GIGACODE_API_DEFAULT_MODEL` | Настройка CLI | Модель, если поле не передано в запросе |
| `GIGACODE_API_DEFAULT_REASONING_EFFORT` | Настройка CLI | Усилие, если поле не передано |
| `GIGACODE_API_API_KEY` | Не задан | Bearer-токен HTTP API, отдельный от авторизации модели |
| `GIGACODE_API_HOST` | `127.0.0.1` | Интерфейс HTTP |
| `GIGACODE_API_PORT` | `8790` | Порт HTTP |
| `GIGACODE_API_SSL_CERTFILE` | Не задан | PEM-файл полной цепочки сертификатов для HTTPS |
| `GIGACODE_API_SSL_KEYFILE` | Не задан | PEM-файл приватного ключа для HTTPS |
| `GIGACODE_API_SSL_KEYFILE_PASSWORD` | Не задан | Пароль зашифрованного ключа, если нужен; только через окружение |
| `GIGACODE_API_TIMEOUT_SECONDS` | `180` | Таймаут CLI-генерации |
| `GIGACODE_API_PROBE_TIMEOUT_SECONDS` | `10` | Таймаут проверки CLI |
| `GIGACODE_API_MAX_CONCURRENCY` | `2` | Одновременные генерации в одном процессе сервера |
| `GIGACODE_API_QUEUE_TIMEOUT_SECONDS` | `30` | Максимальное ожидание свободного слота |
| `GIGACODE_API_MAX_REQUEST_BYTES` | `1048576` | Размер тела HTTP-запроса |
| `GIGACODE_API_MAX_OUTPUT_BYTES` | `8388608` | Общий предел stdout и stderr одного запуска |
| `GIGACODE_API_SETTINGS_FILE` | Не задан | Дополнительные нативные настройки CLI в JSON |

Нативные настройки читаются из системных defaults, `QWEN_HOME/settings.json`
(обычно `~/.qwen/settings.json`) и системных settings, затем дополнительного файла
`GIGACODE_API_SETTINGS_FILE`. Поддерживается JSON, но не JSONC с комментариями.
Настройки `.qwen` внутри исходного репозитория не читаются. Для однозначного выбора модели
используйте `model` в запросе или `GIGACODE_API_DEFAULT_MODEL`.

Порядок выбора: поле `model` запроса → `GIGACODE_API_DEFAULT_MODEL` → модель в настройках
CLI → переменная модели активного протокола (`OPENAI_MODEL`, `QWEN_MODEL`,
`ANTHROPIC_MODEL`, `GEMINI_MODEL` или `GOOGLE_MODEL`) → встроенный выбор CLI.
При отсутствии поля API сохраняет нативный выбор CLI, включая привязку к endpoint.

Для доступа из сети требуется токен; штатный launcher не запускается на внешнем
интерфейсе без него. HTTPS можно включить непосредственно в сервисе или настроить
на reverse proxy.

```bash
export GIGACODE_API_API_KEY='replace-with-a-long-random-token'
.venv/bin/gigacode-api --host 0.0.0.0
```

Тогда добавляйте `Authorization: Bearer ...` ко всем маршрутам кроме `/health`.

## HTTPS: полная цепочка и приватный ключ

Передайте два PEM-файла:

- `fullchain.pem` — сначала сертификат сервера, затем промежуточные сертификаты CA
  в порядке цепочки. Корневой сертификат обычно не включается.
- `privkey.pem` — приватный ключ, соответствующий первому сертификату в цепочке.

Запуск из каталога установленного модуля:

```bash
export GIGACODE_API_API_KEY='replace-with-a-long-random-token'
.venv/bin/gigacode-api --host 0.0.0.0 --port 8790 \
  --ssl-certfile /path/to/fullchain.pem \
  --ssl-keyfile /path/to/privkey.pem
```

При запуске из корня исходного проекта:

```bash
PYTHONPATH=modules/gigacode-api/src .venv/bin/python -m gigacode_api \
  --ssl-certfile /path/to/fullchain.pem \
  --ssl-keyfile /path/to/privkey.pem
```

Альтернативно задайте пути через окружение:

```bash
export GIGACODE_API_SSL_CERTFILE=/path/to/fullchain.pem
export GIGACODE_API_SSL_KEYFILE=/path/to/privkey.pem
.venv/bin/gigacode-api
```

Флаги имеют приоритет над окружением. Можно задать цепочку через окружение, а ключ
через флаг. Оба файла обязательны для HTTPS: если указан только один, файл отсутствует,
PEM повреждён или ключ не соответствует сертификату, запуск завершается ошибкой.
Сервис не переключается на HTTP при ошибке TLS. Без обоих параметров сохраняется
обычный HTTP-режим. Для зашифрованного ключа задайте
`GIGACODE_API_SSL_KEYFILE_PASSWORD`; интерактивного запроса пароля при старте нет.

После включения TLS используйте `https://имя-из-сертификата:8790/v1/chat/completions`.
Имя сервера должно соответствовать SAN сертификата. При корпоративном CA клиенту
нужно доверять его корневому сертификату, например:

```bash
curl --cacert /path/to/corporate-root-ca.pem https://api.example.internal:8790/health
```

Сервис читает готовые сертификаты; выпуск и продление выполняются вашей инфраструктурой.
После замены файлов перезапустите сервис. Каталог `certs/`, файлы `*.pem` и `*.key`
исключены из Git внутри модуля.

## Python без HTTP

```python
import asyncio
from gigacode_api.config import Settings
from gigacode_api.runner import CliRunner
from gigacode_api.schemas import ChatCompletionRequest

async def main():
    result = await CliRunner(Settings.from_env()).complete(
        ChatCompletionRequest(
            reasoning_effort="medium",
            messages=[{"role": "user", "content": "Что такое идемпотентность?"}],
        )
    )
    print(result.text)

asyncio.run(main())
```

При прямом использовании runner лимит очереди/параллельности HTTP-слоя не применяется.

## Как выполняется запрос

Каждый вызов создаёт новый процесс CLI, временную рабочую директорию и временный
файл настроек с правами `0600`. Общие настройки и история предыдущих запросов не меняются.
Системные сообщения передаются через `--system-prompt`, остальные — как JSON-история
в stdin. Это не нативный массив provider messages: CLI получает один запрос с историей.
`@` экранируется в JSON, чтобы Qwen не прочёл его как команду включения локального файла.

`--safe-mode` отключает MCP, hooks, пользовательский контекст и расширения. Управление
компьютером отключается отдельной настройкой `tools.computerUse.enabled=false`: одного
safe-mode для него недостаточно. Встроенные инструменты исключаются явно,
а `--max-tool-calls=0` дополнительно запрещает исполнение
инструментов. Неожиданные tool events завершают запрос ошибкой. Это настройка CLI,
не отдельная ОС-песочница. При таймауте или отключении HTTP-клиента завершается группа
процессов CLI и удаляются временные файлы.

## Проверки

```bash
.venv/bin/python -m pip install -e '.[dev]'
.venv/bin/python -m pytest -q
.venv/bin/ruff check .
```

Тесты с подменённым исполняемым файлом проверяют управление процессами и ошибки.
Отдельный opt-in тест запускает настоящий Qwen с временными настройками и подменённым
HTTP-транспортом провайдера. Он проверяет сформированный запрос и обработку ответа,
без сетевых соединений и обращений к внешней модели:

```bash
GIGACODE_API_TEST_REAL_CLI=/opt/homebrew/bin/qwen .venv/bin/python -m pytest -q tests/test_real_cli.py
```

Работу конкретной корпоративной сборки GigaCode и её внешнего провайдера нужно проверять
в окружении, где они установлены и авторизованы.
