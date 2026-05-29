#!/bin/zsh

PROJECT_DIR="$(cd "$(dirname "$0")" && pwd)"
PY_BIN="$PROJECT_DIR/.venv/bin/python"
BASE_URL='https://www.myworkday.com/georgetown/d/home.html'

cd "$PROJECT_DIR" || exit 1

if [[ ! -x "$PY_BIN" ]]; then
  echo "Python virtual env not found: $PY_BIN"
  echo "Please create .venv first."
  read -r "_?Press Enter to exit..."
  exit 1
fi

echo "[1/3] Running auto monitor..."
"$PY_BIN" gms_job_monitor.py run --base-url "$BASE_URL" --notify email --verbose
code=$?

if [[ $code -eq 3 ]]; then
  echo ""
  echo "Session expired. Opening login flow now..."
  "$PY_BIN" gms_job_monitor.py login --base-url "$BASE_URL"

  echo ""
  echo "[2/3] Login completed. Running auto monitor again..."
  "$PY_BIN" gms_job_monitor.py run --base-url "$BASE_URL" --notify email --verbose
  code=$?
fi

echo ""
if [[ $code -eq 0 ]]; then
  echo "[3/3] Done."
else
  echo "[3/3] Finished with exit code: $code"
fi

read -r "_?Press Enter to close..."
exit $code
