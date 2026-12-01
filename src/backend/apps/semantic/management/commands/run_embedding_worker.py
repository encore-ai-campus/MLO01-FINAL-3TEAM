import logging
import time

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import OperationalError, close_old_connections

from apps.semantic import client, worker

log = logging.getLogger(__name__)


class Command(BaseCommand):
    help = "Encode queued tickets and policy sections and deliver PostgreSQL vectors to the search index."

    def add_arguments(self, parser):
        parser.add_argument("--once", action="store_true", help="Drain currently available jobs then exit")
        parser.add_argument("--index-only", action="store_true", help="Publish saved vectors without using the encoder")
        parser.add_argument("--rebuild-index", action="store_true", help="Replay all current chunks from PostgreSQL")

    def handle(self, *args, **options):
        if options["rebuild_index"]:
            self.stdout.write(f"Queued chunks: {worker.queue_rebuild()}")
        if not settings.KURE_INDEX_URL:
            raise CommandError("VOC_KURE_INDEX_URL is required by the embedding worker.")
        encode = client.enabled() and not options["index_only"]
        if not encode and not options["index_only"]:
            self.stdout.write("Encoder unconfigured; document jobs remain pending.")
        next_revision_check = next_index_check = 0
        index_ready = False
        while True:
            close_old_connections()
            try:
                now = time.monotonic()
                if encode and now >= next_revision_check:
                    worker.queue_revision()
                    next_revision_check = now + 300
                encoded = encode and worker.encode_next()
                if now >= next_index_check:
                    try:
                        client.prepare_index(before_create=worker.queue_rebuild)
                        index_ready = True
                        next_index_check = now + 60
                    except client.Unavailable as error:
                        index_ready = False
                        next_index_check = now + 10
                        log.warning("Search index unavailable: %s", error)
                indexed = index_ready and worker.index_next()
                if indexed == "missing":
                    next_index_check = 0
                if encoded or indexed:
                    continue
                if options["once"]:
                    if not index_ready:
                        raise CommandError("The search index is unavailable; queued writes are retained.")
                    return
                time.sleep(2)
            except OperationalError:
                if options["once"]:
                    raise
                log.warning("Embedding worker database is unavailable; retrying.")
                time.sleep(5)
