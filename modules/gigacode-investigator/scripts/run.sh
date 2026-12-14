#!/bin/sh
# Use the current harness profiles even when this script lives in another checkout.
set -eu
module_dir=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
if [ "$#" -eq 0 ]; then
    echo 'Передайте жалобу или путь к тикету, затем параметры run.' >&2
    exit 2
fi
ticket=$1
shift
if [ -f "$ticket" ]; then
    exec "${PYTHON:-python3}" "$module_dir/app" run --ticket "$ticket" "$@"
fi
exec "${PYTHON:-python3}" "$module_dir/app" run --complaint "$ticket" "$@"
