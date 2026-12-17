#!/usr/bin/env bash
# Установка и обновление бота «Семейный бюджет» на сервере Ubuntu.
# Запуск (от root, например в консоли DigitalOcean):
#   bash <(curl -fsSL https://raw.githubusercontent.com/voroninilia97/family-budget-bot/main/install.sh)
# Повторный запуск той же команды обновляет бота, настройки сохраняются.
# Поменять токены/ключи: RECONFIGURE=1 bash <(curl -fsSL …/install.sh)
set -euo pipefail

REPO="${REPO:-https://github.com/voroninilia97/family-budget-bot.git}"
APP=/opt/budget-bot
DATA=/var/lib/budget-bot
ENVF=/etc/budget-bot.env
SVC=budget-bot

say()  { printf '\n\033[1;34m▶ %s\033[0m\n' "$*"; }
ok()   { printf '  \033[1;32m✓ %s\033[0m\n' "$*"; }
bad()  { printf '  \033[1;31m✖ %s\033[0m\n' "$*"; }
die()  { printf '\n\033[1;31m✖ %s\033[0m\n' "$*"; exit 1; }
ask()  { local v; if [ -n "${2:-}" ]; then read -r -p "$1 [$2]: " v </dev/tty; echo "${v:-$2}"; else read -r -p "$1: " v </dev/tty; echo "$v"; fi; }
ask_secret() {
  local v
  read -r -s -p "$1: " v </dev/tty; echo >&2
  v=$(printf '%s' "$v" | tr -d '[:space:]')
  if [ -n "$v" ]; then
    printf '  (получено %d символов: %s…)\n' "${#v}" "${v:0:6}" >&2
  else
    printf '  (пусто — вставка не сработала: попробуй Cmd+V, Ctrl+Shift+V или правый клик → «Вставить»)\n' >&2
  fi
  echo "$v"
}

[ "$(id -u)" -eq 0 ] || die "Запусти от root (в консоли DigitalOcean ты и так root)."

avail_mb=$(awk '/MemAvailable/ {print int($2/1024)}' /proc/meminfo)
say "Свободно памяти: ${avail_mb} МБ (боту нужно около 40 МБ)"
[ "$avail_mb" -ge 80 ] || die "Свободной памяти меньше 80 МБ — бот не влезет, не рискую остальными программами на сервере."

say "Проверяю системные пакеты"
export DEBIAN_FRONTEND=noninteractive
if dpkg -s git curl python3-venv >/dev/null 2>&1; then
  ok "всё уже стоит"
else
  # Ubuntu часто сама ставит обновления в фоне и держит блокировку apt — ждём её, а не падаем.
  waited=0
  while pgrep -fa unattended-upgrade | grep -qv shutdown; do
    [ "$waited" -eq 0 ] && echo "  ⏳ Ubuntu сейчас ставит свои обновления — жду, пока закончит (обычно 1–5 минут)…"
    sleep 10; waited=$((waited + 10))
    [ "$waited" -ge 900 ] && die "Обновления Ubuntu идут дольше 15 минут. Перезагрузи сервер (reboot) и запусти команду снова."
  done
  apt-get -o DPkg::Lock::Timeout=600 update -qq
  apt-get -o DPkg::Lock::Timeout=600 install -y -qq git python3-venv curl >/dev/null
  ok "готово"
fi

say "Скачиваю код бота"
if [ -d "$APP/.git" ]; then
  git -C "$APP" fetch -q origin && git -C "$APP" reset -q --hard origin/HEAD
else
  git clone -q "$REPO" "$APP"
fi
ok "код в $APP"

say "Ставлю библиотеку Python (около минуты)"
python3 -m venv "$APP/.venv"
"$APP/.venv/bin/pip" install -q --disable-pip-version-check -r "$APP/requirements.txt"
ok "готово"

id -u budgetbot >/dev/null 2>&1 || useradd --system --home "$DATA" --shell /usr/sbin/nologin budgetbot
mkdir -p "$DATA" && chown budgetbot:budgetbot "$DATA" && chmod 700 "$DATA"

if [ ! -f "$ENVF" ] || [ "${RECONFIGURE:-0}" = "1" ]; then
  say "Настройка. Вставляй значения (Ctrl+Shift+V или правая кнопка мыши) и жми Enter"

  while :; do
    BOT_TOKEN=$(ask_secret "1/5 Токен бота от BotFather (при вставке ничего не видно — так и надо)")
    if curl -fsS "https://api.telegram.org/bot${BOT_TOKEN}/getMe" 2>/dev/null | grep -q '"ok":true'; then ok "токен рабочий"; break; fi
    bad "Telegram не принял токен, вставь ещё раз"
  done

  while :; do
    GEMINI_API_KEY=$(ask_secret "2/5 Ключ Gemini (при вставке ничего не видно — так и надо)")
    if curl -fsS -H "x-goog-api-key: ${GEMINI_API_KEY}" \
        "https://generativelanguage.googleapis.com/v1beta/models?pageSize=1" >/dev/null 2>&1; then ok "ключ рабочий"; break; fi
    bad "Google не принял ключ, вставь ещё раз"
  done

  SHEET_SECRET=""
  [ -f "$ENVF" ] && SHEET_SECRET=$(grep '^SHEET_SECRET=' "$ENVF" | cut -d= -f2- || true)
  [ -n "$SHEET_SECRET" ] || SHEET_SECRET=$(head -c 24 /dev/urandom | od -An -tx1 | tr -d ' \n')
  while :; do
    SHEET_URL=$(ask "3/5 Ссылка веб-приложения таблицы (https://script.google.com/macros/s/…/exec)")
    resp=$(curl -fsSL -H 'Content-Type: application/json' \
      -d "{\"secret\":\"${SHEET_SECRET}\",\"action\":\"info\"}" "$SHEET_URL" 2>/dev/null || true)
    if echo "$resp" | grep -q '"ok":true'; then ok "таблица на связи"; break; fi
    bad "Таблица не ответила как надо: ${resp:0:200}"
    echo "    Проверь: ссылка заканчивается на /exec, а при развёртывании выбран доступ «Все»."
  done

  CURRENCY=$(ask "4/5 Основная валюта (USD, EUR, THB, RUB…)" "USD" | tr '[:lower:]' '[:upper:]')
  while :; do
    TIMEZONE=$(ask "5/5 Часовой пояс (Asia/Bangkok, Europe/Moscow, Asia/Dubai, Europe/Berlin…)" "UTC")
    [ -f "/usr/share/zoneinfo/$TIMEZONE" ] && break
    bad "Не знаю такой пояс. Пиши как в примере: Часть_света/Город"
  done

  umask 077
  cat > "$ENVF" <<EOF
BOT_TOKEN=$BOT_TOKEN
GEMINI_API_KEY=$GEMINI_API_KEY
SHEET_URL=$SHEET_URL
SHEET_SECRET=$SHEET_SECRET
CURRENCY=$CURRENCY
TIMEZONE=$TIMEZONE
DB_PATH=$DATA/bot.db
EOF
  chmod 600 "$ENVF"
  umask 022
  ok "настройки сохранены в $ENVF"
fi

say "Запускаю бота"
cat > /etc/systemd/system/$SVC.service <<EOF
[Unit]
Description=Telegram-бот семейного бюджета
After=network-online.target
Wants=network-online.target

[Service]
User=budgetbot
EnvironmentFile=$ENVF
WorkingDirectory=$APP
ExecStart=$APP/.venv/bin/python -m bot.main
Restart=always
RestartSec=5
MemoryHigh=80M
MemoryMax=120M
Nice=5

[Install]
WantedBy=multi-user.target
EOF
systemctl daemon-reload
systemctl enable -q $SVC
systemctl restart $SVC
sleep 8

if systemctl is-active -q $SVC; then
  # shellcheck disable=SC1090
  BOT_USER=$(curl -fsS "https://api.telegram.org/bot$(grep '^BOT_TOKEN=' "$ENVF" | cut -d= -f2-)/getMe" \
    | grep -o '"username":"[^"]*"' | cut -d'"' -f4)
  printf '\n\033[1;32m✅ Бот работает!\033[0m\n\n'
  echo "Открой https://t.me/${BOT_USER} и нажми «Start»."
  echo "Важно: ПЕРВЫМ нажать Start должен ты — первый становится владельцем."
  echo "Потом отправь боту /invite и перешли ссылку жене."
  echo
  echo "Логи:        journalctl -u $SVC -f"
  echo "Перезапуск:  systemctl restart $SVC"
else
  bad "Бот не запустился. Последние строки лога:"
  journalctl -u $SVC -n 30 --no-pager
  exit 1
fi
