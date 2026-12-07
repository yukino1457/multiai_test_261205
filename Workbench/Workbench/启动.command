#!/bin/sh
set -eu
root=$(CDPATH= cd -P "$(dirname "$0")" && pwd)
python="$root/runtime/macos-arm64/bin/python3.12"
if [ ! -f "$python" ] || [ ! -f "$root/app/start.py" ]; then
    printf '%s\n' '工作台文件不完整。请在 Mac 上重新解压整个发布包，再双击「启动.command」。' >&2
    exit 1
fi

# Invoking this launcher with /bin/sh also works when a copy lost its execute bits.
for file in "$0" "$python"; do
    if [ ! -x "$file" ]; then
        if ! chmod u+x "$file" || [ ! -x "$file" ]; then
            printf '%s\n' "无法设置执行权限：$file" '请将原始压缩包解压到 Mac 本机的可写目录，例如「下载」，再启动。' >&2
            exit 1
        fi
    fi
done
exec "$python" -I -B "$root/app/start.py"
