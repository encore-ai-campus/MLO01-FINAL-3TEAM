import time
from contextlib import contextmanager
from pathlib import Path
from threading import Event, Thread

from django.core.management.base import BaseCommand
from django.db import close_old_connections, connection

from apps.skills import runpod
from apps.tickets import softening

READY = Path("/tmp/discord-softening-ready")


@contextmanager
def monitor_runpod(*, once):
    if not runpod.configured():
        yield
        return

    stop = Event()

    def refresh():
        runpod.readiness.refresh(probe_timeout=softening.RUNPOD_ADMISSION_TIMEOUT)

    def monitor():
        if not once:
            refresh()
        while not stop.wait(runpod.HEALTH_INTERVAL):
            refresh()

    # A one-shot process has no previous readiness sample. Check before taking a job lease.
    if once:
        refresh()
    thread = Thread(target=monitor, name="softening-runpod-monitor", daemon=True)
    thread.start()
    try:
        yield
    finally:
        stop.set()


class Command(BaseCommand):
    help = "Process queued Discord inquiry softening jobs."

    def add_arguments(self, parser):
        mode = parser.add_mutually_exclusive_group()
        mode.add_argument("--once", action="store_true")
        mode.add_argument("--enable", action="store_true")

    def handle(self, *args, **options):
        if options["enable"]:
            self.stdout.write(f"Enabled {softening.enable()} Discord intake routes")
            return
        if not options["once"]:
            READY.unlink(missing_ok=True)
            with connection.cursor() as cursor:
                cursor.execute("SELECT softening_state FROM voc.ticket_message_analysis LIMIT 0")
            READY.touch()
        with monitor_runpod(once=options["once"]):
            while True:
                close_old_connections()
                if softening.process_one():
                    continue
                if options["once"]:
                    return
                time.sleep(0.5)
