from contextlib import asynccontextmanager, closing
from pathlib import Path
import sqlite3

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles
from starlette.middleware.trustedhost import TrustedHostMiddleware

from projects import router as projects_router, directory_lock
from storage_layout import PROJECTS, ident, migrate_project, restore_stage
import logging
from activity import router as activity_router
from staff import router as staff_router, tasks_router
from task_board import router as task_board_router, alerts_router
from task_space import router as task_space_router
from knowledge import router as knowledge_router
from connections import router as connections_router
from resources import router as resources_router
from mcp_services import router as mcp_router
from starlette.responses import JSONResponse

APP_DIR = Path(__file__).resolve().parent
DATABASE = APP_DIR.parent / "data" / "workbench.sqlite3"


@asynccontextmanager
async def lifespan(app: FastAPI):
    DATABASE.parent.mkdir(exist_ok=True)
    with closing(sqlite3.connect(DATABASE)) as conn, conn:
        conn.execute("CREATE TABLE IF NOT EXISTS metadata (name TEXT PRIMARY KEY, value TEXT NOT NULL)")
        conn.execute("INSERT OR REPLACE INTO metadata VALUES (?, ?)", ("version_label", "测试版本"))
    with directory_lock():
        for parent in (PROJECTS,PROJECTS.parent/"deleted-projects"):
            if parent.is_dir():
                for stage in parent.glob(".layout-*"):
                    uid=ident(stage.name.removeprefix(".layout-"))
                    if uid and (parent/uid).is_dir():
                        restore_stage(stage,parent/uid)
                for project in list(parent.iterdir()):
                    if project.resolve()==project and not project.name.startswith(".") and (project/"project.sqlite3").is_file():
                        try:
                            migrate_project(project)
                        except PermissionError:
                            logging.getLogger(__name__).warning("目录正被占用，下次启动继续迁移 %s",project)
    yield


app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
app.add_middleware(TrustedHostMiddleware, allowed_hosts=["localhost", "127.0.0.1", "[::1]"])
app.include_router(projects_router)
app.include_router(activity_router)
app.include_router(staff_router)
app.include_router(task_board_router)
app.include_router(task_space_router)
app.include_router(alerts_router)
app.include_router(tasks_router)
app.include_router(knowledge_router)
app.include_router(connections_router)
app.include_router(resources_router)
app.include_router(mcp_router)


@app.middleware("http")
async def local_mutations(request, call_next):
    origin = request.headers.get("origin")
    if request.method not in ("GET", "HEAD", "OPTIONS") and origin and origin != str(request.base_url).rstrip("/"):
        return JSONResponse({"detail":"仅接受工作台页面发起的修改。"},status_code=403)
    return await call_next(request)


@app.get("/api/version")
def version():
    with closing(sqlite3.connect(DATABASE)) as conn:
        row = conn.execute("SELECT value FROM metadata WHERE name = ?", ("version_label",)).fetchone()
    return {"label": row[0]}


app.mount("/", StaticFiles(directory=APP_DIR / "web", html=True), name="web")
