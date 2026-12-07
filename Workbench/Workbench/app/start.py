import asyncio
from pathlib import Path
import socket
import sys
import webbrowser

# Isolated Python ignores user site packages and PYTHONPATH.
sys.path.insert(0, str(Path(__file__).resolve().parent))

import uvicorn
from main import app


async def start():
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        url = f"http://127.0.0.1:{listener.getsockname()[1]}/"
        server = uvicorn.Server(uvicorn.Config(app, access_log=False))
        serving = asyncio.create_task(server.serve(sockets=[listener]))
        while not server.started and not serving.done():
            await asyncio.sleep(0.05)
        if server.started:
            print(f"Workbench: {url}", flush=True)
            await asyncio.to_thread(webbrowser.open, url)
        await serving
        if not server.started:
            raise SystemExit(1)


if __name__ == "__main__":
    try:
        asyncio.run(start())
    except KeyboardInterrupt:
        pass
