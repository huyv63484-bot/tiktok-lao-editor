#!/bin/bash
# TikTok Lao Auto Editor - file chay cho macOS (nhap dup de mo tool)
# Toan bo noi dung nam trong ham main de file nay co bi cap nhat luc dang chay cung khong loi.

main() {
  cd "$(dirname "$0")" || exit 1
  printf '\033]0;TikTok Lao Auto Editor\007'
  echo "========================================================"
  echo "   TIKTOK LAO AUTO EDITOR (macOS)"
  echo "========================================================"
  echo

  # Tim Python 3.10+ (uu tien ban cai tu python.org / Homebrew)
  PY=""
  for c in \
    /Library/Frameworks/Python.framework/Versions/Current/bin/python3 \
    /opt/homebrew/bin/python3 \
    /usr/local/bin/python3 \
    python3; do
    if command -v "$c" >/dev/null 2>&1 && \
       "$c" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)' >/dev/null 2>&1; then
      PY="$c"
      break
    fi
  done

  if [ -z "$PY" ]; then
    echo "[!] May chua co Python 3.10 tro len."
    echo "    Dang mo trang tai Python... Tai ban 'macOS 64-bit universal2 installer', cai xong mo lai file nay."
    open "https://www.python.org/downloads/macos/"
    read -n 1 -s -r -p "Nhan phim bat ky de dong..."
    exit 1
  fi

  # Tao moi truong ao o lan chay dau tien
  if [ ! -x ".venv/bin/python" ]; then
    echo "[*] Lan dau chay: Dang tu dong cai dat thu vien can thiet (1-3 phut)..."
    if ! "$PY" -m venv .venv; then
      echo "[!] Khong tao duoc moi truong ao .venv. Vui long thu lai."
      read -n 1 -s -r -p "Nhan phim bat ky de dong..."
      exit 1
    fi
  fi

  # Cai / cap nhat thu vien khi requirements.txt thay doi
  if ! cmp -s requirements.txt .venv/req_installed.txt; then
    echo "[*] Dang cai thu vien can thiet..."
    .venv/bin/python -m pip install --upgrade pip --disable-pip-version-check -q
    if ! .venv/bin/python -m pip install -r requirements.txt --disable-pip-version-check; then
      echo "[!] Cai thu vien that bai. Kiem tra ket noi mang roi chay lai."
      read -n 1 -s -r -p "Nhan phim bat ky de dong..."
      exit 1
    fi
    cp requirements.txt .venv/req_installed.txt
    echo "[OK] Cai dat hoan tat!"
    echo
  fi

  # Tat phien ban cu dang chiem cong 5055 (neu co)
  OLD_PIDS=$(lsof -ti tcp:5055 -sTCP:LISTEN 2>/dev/null)
  if [ -n "$OLD_PIDS" ]; then
    kill $OLD_PIDS 2>/dev/null
    sleep 1
  fi

  echo "[*] Dang khoi dong tool tai http://127.0.0.1:5055 ..."
  echo "    (Giu cua so Terminal nay mo trong luc su dung tool)"
  echo
  (sleep 2; open "http://127.0.0.1:5055") &

  .venv/bin/python app.py
  echo
  read -n 1 -s -r -p "Tool da dung. Nhan phim bat ky de dong..."
}

main "$@"; exit
