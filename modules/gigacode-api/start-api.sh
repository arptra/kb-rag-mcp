#!/usr/bin/env bash
# Запуск: bash modules/gigacode-api/start-api.sh
# Проверка настроек и HTTPS без запуска сервера: bash .../start-api.sh --check
set -euo pipefail

API_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"

# === НАСТРОЙКИ: при необходимости измените значения после :- или задайте env ===
# Автовыбор команды: gigacode, если установлен, иначе qwen.
export GIGACODE_API_COMMAND="${GIGACODE_API_COMMAND:-$(command -v gigacode || command -v qwen || printf '%s' qwen)}"
export GIGACODE_API_CLI_VERSION="${GIGACODE_API_CLI_VERSION:-0.22.0}"
# Пусто = модель/усилие из текущих настроек CLI. Можно указать ID и low/medium/high/xhigh/max.
export GIGACODE_API_DEFAULT_MODEL="${GIGACODE_API_DEFAULT_MODEL:-}"
export GIGACODE_API_DEFAULT_REASONING_EFFORT="${GIGACODE_API_DEFAULT_REASONING_EFFORT:-}"

export GIGACODE_API_HOST="${GIGACODE_API_HOST:-0.0.0.0}"
export GIGACODE_API_PORT="${GIGACODE_API_PORT:-8790}"
# Положите сюда два своих PEM-файла или укажите их абсолютные пути.
export GIGACODE_API_SSL_CERTFILE="${GIGACODE_API_SSL_CERTFILE:-$API_DIR/certs/fullchain.pem}"
export GIGACODE_API_SSL_KEYFILE="${GIGACODE_API_SSL_KEYFILE:-$API_DIR/certs/privkey.pem}"
# Пароль нужен только для зашифрованного приватного ключа.
export GIGACODE_API_SSL_KEYFILE_PASSWORD="${GIGACODE_API_SSL_KEYFILE_PASSWORD:-}"
# Пусто = автоматически создать/прочитать постоянный токен из .api-token рядом со скриптом.
# Это токен нашего HTTP API; вход в модель выполняется отдельно через CLI.
export GIGACODE_API_API_KEY="${GIGACODE_API_API_KEY:-}"

export GIGACODE_API_TIMEOUT_SECONDS="${GIGACODE_API_TIMEOUT_SECONDS:-180}"
export GIGACODE_API_PROBE_TIMEOUT_SECONDS="${GIGACODE_API_PROBE_TIMEOUT_SECONDS:-10}"
export GIGACODE_API_QUEUE_TIMEOUT_SECONDS="${GIGACODE_API_QUEUE_TIMEOUT_SECONDS:-30}"
export GIGACODE_API_MAX_CONCURRENCY="${GIGACODE_API_MAX_CONCURRENCY:-2}"
export GIGACODE_API_MAX_REQUEST_BYTES="${GIGACODE_API_MAX_REQUEST_BYTES:-1048576}"
export GIGACODE_API_MAX_OUTPUT_BYTES="${GIGACODE_API_MAX_OUTPUT_BYTES:-8388608}"
# Необязательно: дополнительный JSON с нативными настройками CLI.
export GIGACODE_API_SETTINGS_FILE="${GIGACODE_API_SETTINGS_FILE:-}"
# Python для создания отдельного .venv; существующее окружение используется повторно.
export GIGACODE_API_PYTHON="${GIGACODE_API_PYTHON:-$(command -v python3.12 || command -v python3 || true)}"
# === КОНЕЦ НАСТРОЕК ===

fail() { printf 'Ошибка: %s\n' "$*" >&2; exit 1; }
case "${1:-}" in
  --help|-h)
    printf 'Запуск: bash %s [--check]\nНастройки export находятся в начале скрипта.\n' "$0"
    exit 0 ;;
  --check|'') ;;
  *) fail 'Поддерживается только --check. Параметры сервера задайте через export выше.' ;;
esac
[[ $# -le 1 ]] || fail 'Передано слишком много аргументов.'

[[ -f "$API_DIR/src/gigacode_api/__main__.py" ]] || fail 'Скрипт должен лежать в каталоге modules/gigacode-api рядом с src/.'
command -v "$GIGACODE_API_COMMAND" >/dev/null 2>&1 || fail 'Не найден CLI. Установите/авторизуйте Qwen Code или задайте GIGACODE_API_COMMAND.'
[[ -f "$GIGACODE_API_SSL_CERTFILE" && -r "$GIGACODE_API_SSL_CERTFILE" ]] || fail "Нет читаемой цепочки сертификатов: $GIGACODE_API_SSL_CERTFILE"
[[ -f "$GIGACODE_API_SSL_KEYFILE" && -r "$GIGACODE_API_SSL_KEYFILE" ]] || fail "Нет читаемого приватного ключа: $GIGACODE_API_SSL_KEYFILE"
if [[ -n "$GIGACODE_API_SETTINGS_FILE" ]]; then
  [[ -f "$GIGACODE_API_SETTINGS_FILE" && -r "$GIGACODE_API_SETTINGS_FILE" ]] || fail "Нет файла настроек CLI: $GIGACODE_API_SETTINGS_FILE"
fi

# Пустые optional-переменные означают отсутствие переопределения.
for name in GIGACODE_API_DEFAULT_MODEL GIGACODE_API_DEFAULT_REASONING_EFFORT \
  GIGACODE_API_SSL_KEYFILE_PASSWORD GIGACODE_API_SETTINGS_FILE GIGACODE_API_API_KEY; do
  [[ -n "${!name}" ]] || unset "$name"
done

API_PYTHON="$API_DIR/.venv/bin/python"
if [[ ! -x "$API_PYTHON" ]]; then
  [[ -n "$GIGACODE_API_PYTHON" ]] || fail 'Нужен Python 3.12+. Укажите GIGACODE_API_PYTHON.'
  "$GIGACODE_API_PYTHON" -c 'import sys; sys.exit(sys.version_info < (3, 12))' || fail 'Нужен Python 3.12+.'
  printf 'Создаю отдельное Python-окружение в %s/.venv\n' "$API_DIR"
  "$GIGACODE_API_PYTHON" -m venv "$API_DIR/.venv"
fi
"$API_PYTHON" -c 'import sys; sys.exit(sys.version_info < (3, 12))' || fail 'Окружение .venv требует Python 3.12+.'
# Собственный src; родительский проект не требуется.
export PYTHONPATH="$API_DIR/src"
if ! "$API_PYTHON" -c 'from gigacode_api.__main__ import main' >/dev/null 2>&1; then
  printf 'Устанавливаю зависимости модуля; используются ваши настройки pip/Nexus.\n'
  "$API_PYTHON" -m pip install -e "$API_DIR" || fail 'Не удалось установить зависимости. Проверьте настройки pip/Nexus и корпоративного CA.'
fi

# Проверка конфигурации и пары сертификат/ключ не вызывает модель и не открывает порт.
"$API_PYTHON" - <<'PY'
from pydantic import ValidationError
from gigacode_api.config import Settings
from gigacode_api.__main__ import validate_tls
try:
    settings = Settings.from_env()
    validate_tls(settings)
    if settings.default_reasoning_effort not in {None, 'low', 'medium', 'high', 'xhigh', 'max'}:
        raise ValueError('Усилие: low, medium, high, xhigh или max')
except ValidationError as exc:
    raise SystemExit('; '.join(str(e['msg']) for e in exc.errors(include_input=False, include_url=False))) from None
except ValueError as exc:
    raise SystemExit(str(exc)) from None
PY

if [[ -z "${GIGACODE_API_API_KEY:-}" ]]; then
  # Файл содержит только токен: он не исполняется и не попадает в командную строку.
  GIGACODE_API_API_KEY="$("$API_PYTHON" - "$API_DIR/.api-token" <<'PY'
import fcntl
import os
import secrets
import sys
fd = os.open(sys.argv[1], os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
with os.fdopen(fd, 'r+') as handle:
    fcntl.flock(handle, fcntl.LOCK_EX)
    os.fchmod(handle.fileno(), 0o600)
    token = handle.read().strip()
    if not token:
        token = secrets.token_urlsafe(32)
        handle.seek(0)
        handle.truncate()
        handle.write(token + '\n')
        handle.flush()
    if any(char.isspace() for char in token) or '\x00' in token:
        raise SystemExit('Некорректный токен в .api-token; задайте GIGACODE_API_API_KEY или замените файл.')
    print(token)
PY
  )"
  export GIGACODE_API_API_KEY
  printf 'Bearer-токен сохранён в %s/.api-token (права 0600).\n' "$API_DIR"
fi

if [[ "${1:-}" == --check ]]; then
  printf 'Настройки и HTTPS проверены. Вход в CLI, его версия и ответ модели этой проверкой не проверяются.\n'
  exit 0
fi
printf 'Запускаю HTTPS API на %s:%s. Для запросов используйте имя из сертификата.\n' "$GIGACODE_API_HOST" "$GIGACODE_API_PORT"
exec "$API_PYTHON" -m gigacode_api
