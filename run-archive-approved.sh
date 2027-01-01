#!/usr/bin/env bash
# The one-off 2026 batch has its own journal. Never replay it via a timer.
echo 'Исторический пакет отключён. Сохраните журнал и проверьте его отдельно. Сервисы не изменены.' >&2
exit 2
