#!/usr/bin/env bash
set -Eeuo pipefail

panel_mode=${PANEL_MODE:-simulator}
case "$panel_mode" in
    simulator) panel_options=() ;;
    pasarguard-test) panel_options=(--pasarguard-test) ;;
    *)
        printf '%s\n' 'PANEL_MODE باید simulator یا pasarguard-test باشه.' >&2
        exit 1
        ;;
esac

exec /usr/bin/python3 -m panelbot --telegram "${panel_options[@]}" \
    --plans /etc/pg-sellpanel/plans.json \
    --data-dir "/var/lib/pg-sellpanel/$panel_mode"
