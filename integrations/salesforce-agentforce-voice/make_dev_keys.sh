#!/bin/sh
# Generates a local RSA key pair for testing against mock_afv.py (never use for Salesforce).
set -e
cd "$(dirname "$0")"
mkdir -p keys
[ -f keys/dev-private.pem ] && { echo "keys/dev-private.pem already exists"; exit 0; }
openssl genrsa -out keys/dev-private.pem 2048 2>/dev/null
openssl req -new -x509 -key keys/dev-private.pem -out keys/dev-public.crt -days 365 -subj "/CN=afv-serializer-dev" 2>/dev/null
chmod 600 keys/dev-private.pem
echo "created keys/dev-private.pem and keys/dev-public.crt"
