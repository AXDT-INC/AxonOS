#!/bin/sh
# Called by the stock nginx entrypoint before the master starts, and by
# inotifyd when the issuer has finished writing a certificate and key.
set -eu
legacy="/etc/letsencrypt/live/${FILES_TLS_SERVER_NAME}"
state=/etc/letsencrypt/files-acme
lego="${state}/certificates/${FILES_TLS_SERVER_NAME}"

select_certificate() {
    if [ -s "${state}/${FILES_TLS_SERVER_NAME}.served.pem" ]; then
        chain="${state}/${FILES_TLS_SERVER_NAME}.served.pem"
        key="$chain"
    elif [ -s "${lego}.crt" ] && [ -s "${lego}.key" ]; then
        chain="${lego}.crt"
        key="${lego}.key"
    elif [ -s "${legacy}/fullchain.pem" ] && [ -s "${legacy}/privkey.pem" ]; then
        chain="${legacy}/fullchain.pem"
        key="${legacy}/privkey.pem"
    else
        return 1
    fi
    mkdir -p /run/files-tls
    ln -sf "$chain" /run/files-tls/fullchain.pem
    ln -sf "$key" /run/files-tls/privkey.pem
}

case "${1:-startup}" in
    watch)
        # Only a completed, atomically renamed request triggers a reload.
        exec inotifyd "$0" "${state}:y"
        ;;
    y)
        [ "${3:-}" = reload.request ] || exit 0
        select_certificate && nginx -t && nginx -s reload
        exit $?
        ;;
    startup)
        until select_certificate; do
            echo "files-tls: waiting for certificate for ${FILES_TLS_SERVER_NAME}"
            sleep 15
        done
        if [ -d "$state" ]; then
            "$0" watch &
        fi
        ;;
esac
