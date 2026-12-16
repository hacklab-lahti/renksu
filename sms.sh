#!/bin/bash
cd "$(dirname "$0")" || exit 1

if [ "$1" = send ] && [ $# -ge 3 ]; then
    exec venv/bin/python3 src/sms_control.py "${@:2}"
elif [ "$1" = read ] && [ $# -eq 1 ]; then
    tail -n 1000 -F logs/audit.log | grep --line-buffered "SMS from"
else
    echo "Usage: $0 send NUMBER TEXT..." >&2
    echo "       $0 read" >&2
    exit 1
fi
