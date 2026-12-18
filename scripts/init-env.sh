#!/bin/sh
set -eu

cd "$(dirname "$0")/.."
if [ -e .env ] || [ -L .env ]; then
    printf '%s\n' 'Файл .env уже существует.'
    exit 0
fi

port=${1:-8080}
case "$port" in
    ''|*[!0-9]*) printf '%s\n' 'Укажите целый номер порта.' >&2; exit 2 ;;
esac
if [ "$port" -lt 1024 ] || [ "$port" -gt 65535 ]; then
    printf '%s\n' 'Укажите порт в диапазоне 1024–65535.' >&2
    exit 2
fi

umask 077
set -C
secret=$(od -An -N32 -tx1 /dev/urandom | tr -d ' \n')
if [ "${#secret}" -ne 64 ]; then
    printf '%s\n' 'Не удалось создать секрет.' >&2
    exit 1
fi
printf 'TELEMED_SECRET=%s\nTELEMED_PORT=%s\n' "$secret" "$port" > .env
printf '%s\n' 'Локальная конфигурация создана.'
