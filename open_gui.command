#!/bin/zsh
cd "$(dirname "$0")" || exit 1
./.venv/bin/python gms_gui_app.py
