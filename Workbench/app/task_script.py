"""Run a task's own transformation in a short-lived Lua VM."""
import base64
import json
from pathlib import Path
import subprocess
import sys

from task_results import put, result_file


def transform(directory, program, input_name, output_name):
    if not 1 <= len(program) <= 48000:
        raise ValueError("请提供不超过 48000 字符的 Lua 程序。")
    data = b""
    if input_name:
        path = result_file(directory, input_name)
        if not path.is_file() or path.stat().st_size > 4*1024*1024:
            raise ValueError("输入须为本任务目录内不超过 4 MiB 的文件。")
        data = path.read_bytes()
    message = json.dumps([program,base64.b64encode(data).decode()]).encode()
    try:
        run = subprocess.run([sys.executable,"-I","-B",str(Path(__file__).with_name("task_vm.py"))],
                             input=message,capture_output=True,timeout=8)
    except subprocess.TimeoutExpired as exc:
        raise ValueError("计算超过 8 秒，请拆分脚本。") from exc
    if run.returncode:
        raise ValueError("脚本运行失败："+run.stderr.decode("utf-8",errors="replace")[:800])
    if output_name:
        return put(directory,output_name,data=run.stdout,revise=True)
    return run.stdout.decode("utf-8",errors="replace")[:12000]
