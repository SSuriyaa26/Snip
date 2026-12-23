from fastapi import FastAPI

from .database import init_db
from .routers import audit, auth, emails, links, notifications, redirect, reports, users, workspaces

init_db()

app = FastAPI()
app.include_router(auth.router)
app.include_router(users.router)
app.include_router(workspaces.router)
app.include_router(links.router)
app.include_router(reports.router)
app.include_router(notifications.router)
app.include_router(audit.router)
app.include_router(emails.router)
app.include_router(redirect.router)

