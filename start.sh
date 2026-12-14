#!/bin/bash
# Старт для платформ, де воркер і API мусять жити в ОДНОМУ контейнері (Render без окремого
# воркера). У docker-compose цей файл не використовується: там api, worker і migrate окремі
# сервіси на тому самому образі (див. command: у docker-compose.yml).
#
# Що робить:
#   1. alembic upgrade head. Якщо впало, скрипт завершується з помилкою і НІЧОГО не стартує.
#   2. Запускає воркер і API.
#   3. Якщо будь-який із них помер, зупиняє другий і завершується з ненульовим кодом, щоб
#      платформа перезапустила контейнер (інакше API відповідав би, а воркер тихо лежав би).
#   4. SIGTERM/SIGINT (docker stop, деплой) передає обом процесам і чекає їх завершення.
#
# bash, а не sh: у dash немає `wait -n`.
set -euo pipefail

PORT="${PORT:-8000}"
pids=()
shutting_down=0

log() { echo "start.sh: $*"; }

stop_all() {
    for pid in "${pids[@]}"; do
        kill -TERM "$pid" 2>/dev/null || true
    done
}

# shellcheck disable=SC2329  # викликається через trap нижче
on_signal() {
    shutting_down=1
    log "отримано сигнал зупинки, передаю його воркеру й API"
    stop_all
}
trap on_signal TERM INT

log "міграції"
# Міграція йде у фоні й чекаємо її через wait, а не запускаємо у foreground: поки в foreground
# працює команда, bash відкладає trap до її завершення. Тоді зупинка під час довгої міграції
# (наприклад, вона чекає блокування таблиці) не діяла б, а після неї скрипт іще й стартував би
# воркер і API, хоча сигнал уже «витрачено». З wait trap виконується одразу й передає
# SIGTERM самому alembic.
alembic upgrade head &
migrate_pid=$!
pids+=("$migrate_pid")
status=0
wait "$migrate_pid" || status=$?

if [ "$shutting_down" -eq 1 ]; then
    wait "$migrate_pid" 2>/dev/null || true # дочекатися, поки alembic справді завершиться
    log "зупинено під час міграцій, воркер і API не стартують"
    exit 0
fi
pids=()
if [ "$status" -ne 0 ]; then
    log "міграція не вдалася (код $status), воркер і API не стартують"
    exit "$status"
fi

log "запускаю воркер і API (порт $PORT)"
arq task_tracker_api.worker.WorkerSettings &
pids+=("$!")
fastapi run --host 0.0.0.0 --port "$PORT" &
pids+=("$!")

# Сигнал міг прийти, поки процеси ще запускались: trap тоді бачив неповний список pids
if [ "$shutting_down" -eq 1 ]; then
    stop_all
fi

# Повертається, коли завершився перший із двох процесів АБО прийшов сигнал (trap)
status=0
wait -n || status=$?

if [ "$shutting_down" -eq 0 ]; then
    log "процес несподівано завершився (код $status), зупиняю решту"
    stop_all
    # Навіть код 0 тут це збій: сервіс не має завершуватись сам
    if [ "$status" -eq 0 ]; then
        status=1
    fi
fi

# Дочекатися, поки зупиниться й другий процес
wait || true

if [ "$shutting_down" -eq 1 ]; then
    log "зупинено за сигналом"
    exit 0
fi
exit "$status"
