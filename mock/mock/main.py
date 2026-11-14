from fastapi import FastAPI

from mock.api import admin, public
from mock.middleware.chaos import ChaosMiddleware
from mock.middleware.stats import StatsMiddleware

app = FastAPI(title="mock-kinescope")
# Последний добавленный стоит снаружи: статистика видит и ответы, которые выдали сбои
app.add_middleware(ChaosMiddleware)
app.add_middleware(StatsMiddleware)
app.include_router(public.router)
app.include_router(admin.router)
