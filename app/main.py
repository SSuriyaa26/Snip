from fastapi import FastAPI

from .database import Base, engine
from .routers import auth, links, users, workspaces

Base.metadata.create_all(bind=engine)


app = FastAPI()
app.include_router(auth.router)
app.include_router(users.router)
app.include_router(workspaces.router)
app.include_router(links.router)
app.include_router(links.redirect_router)

