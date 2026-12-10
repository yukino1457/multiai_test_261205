import base64
import json
import sys

from lupa.lua54 import LuaRuntime


def main():
    source, data = json.load(sys.stdin.buffer)
    lua = LuaRuntime(encoding=None,register_eval=False,register_builtins=False,max_memory=32*1024*1024)
    # Only Lua values cross this environment. Leave process, file, module and
    # Python access outside it. The parent enforces a separate wall-clock limit.
    execute = lua.eval(b"""function(source, data)
        local env = {input=data, math=math, string=string, table=table, utf8=utf8,
            tonumber=tonumber, tostring=tostring, type=type, pairs=pairs, ipairs=ipairs,
            next=next, select=select, assert=assert, error=error, pcall=pcall}
        local f, msg = load(source, "task", "t", env)
        if not f then error(msg) end
        local result = f()
        assert(type(result) == "string" or type(result) == "number", "use return to output a string or number")
        result = tostring(result)
        assert(#result <= 4194304, "output exceeds 4 MiB")
        return result
    end""")
    sys.stdout.buffer.write(execute(source.encode(),base64.b64decode(data)))


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        sys.stderr.buffer.write(str(exc).encode("utf-8","replace")[:2400])
        sys.exit(1)
