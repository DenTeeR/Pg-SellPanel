#!/usr/bin/env bash
set -Eeuo pipefail

SERVICE=pg-sellpanel
APP_DIR=/opt/pg-sellpanel
CONFIG_DIR=/etc/pg-sellpanel
DATA_DIR=/var/lib/pg-sellpanel
ENV_FILE="$CONFIG_DIR/bot.env"
PROJECT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"

if (( EUID != 0 )); then
    printf '%s\n' 'برای نصب، sudo bash ./install.sh رو از پوشهٔ پروژه اجرا کن.' >&2
    exit 1
fi

if [[ ! -f "$PROJECT_DIR/panelbot/__main__.py" || ! -f "$PROJECT_DIR/deploy/pg-sellpanel.service" ]]; then
    printf '%s\n' 'اسکریپت رو از نسخهٔ کامل مخزن اجرا کن.' >&2
    exit 1
fi

if [[ ! -d /run/systemd/system ]] || ! command -v systemctl >/dev/null; then
    printf '%s\n' 'برای نصب سرویس، systemd باید روی اوبونتو فعال باشه.' >&2
    exit 1
fi

if ! dpkg-query -W -f='${Status}\n' python3 ca-certificates 2>/dev/null |
        awk '$0 == "install ok installed" { installed++ } END { exit installed != 2 }'; then
    apt-get update
    DEBIAN_FRONTEND=noninteractive apt-get install --yes --no-install-recommends python3 ca-certificates
fi
if ! /usr/bin/python3 -c 'import sys; sys.exit(sys.version_info < (3, 10))'; then
    printf '%s\n' 'این نسخه به Python 3.10 یا جدیدتر نیاز داره. روی اوبونتو 22.04 به بعد اجراش کن.' >&2
    exit 1
fi

if ! getent passwd "$SERVICE" >/dev/null; then
    useradd --system --user-group --home-dir "$DATA_DIR" --shell /usr/sbin/nologin "$SERVICE"
fi

install -d -m 0755 "$APP_DIR/panelbot" "$CONFIG_DIR"
install -d -m 0700 -o "$SERVICE" -g "$SERVICE" "$DATA_DIR"
install -m 0644 "$PROJECT_DIR"/panelbot/*.py "$APP_DIR/panelbot/"
install -m 0755 "$PROJECT_DIR/deploy/start-bot.sh" "$APP_DIR/start-bot.sh"
install -m 0644 "$PROJECT_DIR/deploy/pg-sellpanel.service" "/etc/systemd/system/$SERVICE.service"

if [[ ! -e "$CONFIG_DIR/plans.json" ]]; then
    install -m 0644 "$PROJECT_DIR/plans.json" "$CONFIG_DIR/plans.json"
fi

if [[ ! -e "$ENV_FILE" ]]; then
    install -m 0600 "$PROJECT_DIR/deploy/bot.env.example" "$ENV_FILE"
fi
chown root:root "$ENV_FILE"
chmod 0600 "$ENV_FILE"

store_bot_setting() {
    local setting="$1" value="$2" line saved=false temporary
    local assignment="^[[:space:]]*${setting}="
    temporary="$(mktemp "$CONFIG_DIR/.bot.env.XXXXXXXX")"
    while IFS= read -r line || [[ -n "$line" ]]; do
        if [[ "$line" =~ $assignment ]]; then
            if [[ "$saved" == false ]]; then
                printf '%s=%s\n' "$setting" "$value"
                saved=true
            fi
        else
            printf '%s\n' "$line"
        fi
    done < "$ENV_FILE" > "$temporary"
    if [[ "$saved" == false ]]; then
        printf '%s=%s\n' "$setting" "$value" >> "$temporary"
    fi
    mv -- "$temporary" "$ENV_FILE"
}

token_pattern="^[[:space:]]*TELEGRAM_BOT_TOKEN=[[:space:]]*['\"]?[0-9]+:[A-Za-z0-9_-]+['\"]?[[:space:]]*$"
token_line="$(grep -E '^[[:space:]]*TELEGRAM_BOT_TOKEN=' "$ENV_FILE" | tail -n 1 || true)"
if [[ -t 0 && ! "$token_line" =~ $token_pattern ]]; then
    while true; do
        read -r -s -p 'توکن ربات آزمایشی تلگرام (Enter برای رد شدن) ' bot_token || bot_token=
        printf '\n'
        if [[ -z "$bot_token" ]]; then
            break
        elif [[ "$bot_token" =~ ^[0-9]+:[A-Za-z0-9_-]+$ ]]; then
            store_bot_setting TELEGRAM_BOT_TOKEN "$bot_token"
            break
        fi
        printf '%s\n' 'قالب توکن درست نیست. دوباره امتحان کن.'
    done
    unset bot_token
fi

admin_line="$(grep -E '^[[:space:]]*TELEGRAM_ADMIN_USER_IDS=' "$ENV_FILE" | tail -n 1 || true)"
if [[ -t 0 && ! "$admin_line" =~ [0-9] ]]; then
    while true; do
        read -r -p 'شناسهٔ عددی مدیر تلگرام (Enter برای رد شدن) ' admin_id || admin_id=
        if [[ -z "$admin_id" ]]; then
            printf '%s\n' 'بعد از راه‌اندازی، شناسه‌ات رو با /id بگیر و نصب‌کننده رو دوباره اجرا کن.'
            break
        elif [[ "$admin_id" =~ ^[1-9][0-9]{0,15}$ ]]; then
            store_bot_setting TELEGRAM_ADMIN_USER_IDS "$admin_id"
            break
        fi
        printf '%s\n' 'شناسه باید عددی باشه.'
    done
fi

systemctl daemon-reload
token_line="$(grep -E '^[[:space:]]*TELEGRAM_BOT_TOKEN=' "$ENV_FILE" | tail -n 1 || true)"
if [[ "$token_line" =~ $token_pattern ]]; then
    systemctl enable "$SERVICE.service"
    systemctl restart "$SERVICE.service"
    printf '%s\n' 'سرویس نصب و راه‌اندازی شد. در تلگرام /start رو بفرست.'
else
    printf '%s\n' "فایل‌ها نصب شدن. توکن رو در $ENV_FILE تنظیم کن و سپس اجرا کن."
    printf '%s\n' "  sudo systemctl enable --now $SERVICE.service"
fi
printf '%s\n' "مشاهدهٔ گزارش اجرا با sudo journalctl -u $SERVICE.service -n 50"
