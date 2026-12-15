#!/bin/sh
# Render the SearXNG instance secret into the settings at container boot.
#
# On image 2026.10.19-62366b05, searxng/searxng reads the instance secret
# ONLY from /etc/searxng/settings.yml: the stock entrypoint ignores the
# environment (no SEARXNG_SECRET honor path; see deployments/RUNBOOK-deploy.md),
# and with no settings.yml it just generates a throwaway random one from its
# template. The stack therefore mounts the template as settings.yml.src and
# this entrypoint expands @SEARXNG_SECRET@ into the real settings.yml before
# the stock entrypoint runs it.
set -eu
secret="${SEARXNG_SECRET:-}"
case "$secret" in
    '' | change_me)
        echo "SEARXNG_SECRET is required - generate with: openssl rand -hex 32" >&2
        exit 1 ;;
esac
if ! printf '%s' "$secret" | grep -Eq '^[0-9a-f]{64}$'; then
    echo "SEARXNG_SECRET must be 64 lowercase hex chars (openssl rand -hex 32), got a different format" >&2
    exit 1
fi
# The placeholder is @-delimited and the value is hex, so no sed metacharacter
# can appear on either side of the substitution.

brave="${BRAVE_API_KEY:-}"
if [ -z "$brave" ]; then
    echo "BRAVE_API_KEY is required (deployments/.env)" >&2
    exit 1
fi
sed -e "s|@SEARXNG_SECRET@|$secret|" -e "s|@BRAVE_API_KEY@|$brave|" /etc/searxng/settings.yml.src > /etc/searxng/settings.yml
unset secret
exec /usr/local/searxng/entrypoint.sh
