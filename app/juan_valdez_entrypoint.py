"""Mount the report without replacing the KFC production application."""
from contextlib import asynccontextmanager

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger
from starlette.middleware.gzip import GZipMiddleware

from app.main import app
from app.config import get_settings
from app.database import engine
from app.juan_valdez_report import report_options, start_refresh
from app.juan_valdez_report_models import ReportEntry, ReportSource, ReportWeeklyAnalysis, share_metadata
from app.juan_valdez_report_router import router

app.include_router(router)


class ReportCompression:
    """Compress only this report; leave the other production modules untouched."""
    def __init__(self, app):
        self.app = app
        self.compressed = GZipMiddleware(app, minimum_size=1024, compresslevel=5)

    async def __call__(self, scope, receive, send):
        path = scope.get("path", "")
        use_gzip = scope["type"] == "http" and path.startswith(("/api/juan-valdez/report", "/api/public/juan-valdez/"))
        await (self.compressed if use_gzip else self.app)(scope, receive, send)


app.add_middleware(ReportCompression)
original_lifespan = app.router.lifespan_context


@asynccontextmanager
async def report_lifespan(application):
    # Only additive tables; existing KFC data, links and production modules stay intact.
    for table in (ReportSource.__table__, ReportEntry.__table__, ReportWeeklyAnalysis.__table__):
        table.create(bind=engine, checkfirst=True)
    share_metadata.create_all(bind=engine)
    async with original_lifespan(application):
        settings, options = get_settings(), report_options()
        scheduler = None
        if settings.scheduler_enabled:
            if options.cron:
                scheduler = BackgroundScheduler(timezone="UTC")
                scheduler.add_job(lambda: start_refresh(settings, force=True),
                                  CronTrigger.from_crontab(options.cron),
                                  id="juan-valdez-report", max_instances=1, coalesce=True)
                scheduler.start()
            start_refresh(settings)
        try:
            yield
        finally:
            if scheduler:
                scheduler.shutdown(wait=False)


app.router.lifespan_context = report_lifespan
