#!/bin/sh

# Перечитать сертификат после обновления общим Certbot.
(
    while sleep 21600; do
        nginx -t && nginx -s reload
    done
) </dev/null >/dev/null 2>&1 &
