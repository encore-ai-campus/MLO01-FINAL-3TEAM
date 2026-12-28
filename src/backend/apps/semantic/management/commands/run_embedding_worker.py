import logging
import select
import time

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import OperationalError, close_old_connections, connection
from psycopg2 import OperationalError as ListenerError

from apps.semantic import client, worker
from apps.semantic.chunking import load_tokenizer

log = logging.getLogger(__name__)


def listen():
    # Register before scanning the queue so a commit during the scan wakes us too.
    with connection.cursor() as cursor:
        cursor.execute("LISTEN voc_embedding_work")
    return connection.connection


def wait_for_work(listener, timeout=2):
    # psycopg2 can already have buffered NOTIFY while executing a queue query.
    if not listener.notifies and select.select([listener], [], [], timeout)[0]:
        listener.poll()
    listener.notifies.clear()


class Command(BaseCommand):
    help = "Encode queued tickets and policy sections and deliver PostgreSQL vectors to the search index."

    def add_arguments(self, parser):
        parser.add_argument("--once", action="store_true", help="Drain currently available jobs then exit")
        parser.add_argument("--document-type", choices=("ticket", "policy"),
                            help="Encode only this source in a dedicated worker")
        parser.add_argument("--index-only", action="store_true", help="Publish saved vectors without using the encoder")
        parser.add_argument("--rebuild-index", action="store_true", help="Replay all current chunks from PostgreSQL")

    def handle(self, *args, **options):
        logging.basicConfig(level=logging.INFO)
        if options["rebuild_index"]:
            self.stdout.write(f"Queued chunks: {worker.queue_rebuild()}")
        if not settings.EMBEDDING_INDEX_URL:
            raise CommandError("VOC_EMBEDDING_INDEX_URL is required by the embedding worker.")
        encode = bool(settings.EMBEDDING_DOCUMENT_URL and settings.EMBEDDING_REVISION) and not options["index_only"]
        if not encode and not options["index_only"]:
            self.stdout.write("Encoder unconfigured; document jobs remain pending.")
        next_revision_check = next_index_check = 0
        scope_after = None
        tokenizer_ready = False
        index_ready = False
        listener = None
        while True:
            # Keep the subscription between scans, including when CONN_MAX_AGE is zero.
            if listener is None:
                close_old_connections()
            try:
                if not options["once"] and (listener is None or connection.connection is not listener):
                    listener = listen()
                now = time.monotonic()
                if encode and now >= next_revision_check:
                    try:
                        load_tokenizer(settings.EMBEDDING_TOKENIZER_FILE)
                        worker.queue_revision(options["document_type"])
                        tokenizer_ready = True
                        next_revision_check = now + 300
                    except client.Unavailable:
                        tokenizer_ready = False
                        next_revision_check = now + 30
                        log.warning("Document tokenizer unavailable; encoding jobs remain pending.")
                encoded = encode and tokenizer_ready and worker.encode_next(options["document_type"])
                if now >= next_index_check:
                    try:
                        client.prepare_index(before_create=worker.queue_rebuild)
                        index_ready = True
                        next_index_check = now + 60
                    except client.Unavailable as error:
                        index_ready = False
                        next_index_check = now + 10
                        log.warning("Search index unavailable: %s", error)
                    if index_ready and options["document_type"] != "policy":
                        try:
                            scope_after = worker.reconcile_ticket_scope(scope_after)
                        except client.Unavailable as error:
                            log.warning("Ticket index metadata check deferred: %s", error)
                indexed = index_ready and worker.index_next()
                if indexed == "missing":
                    next_index_check = 0
                if encoded or indexed:
                    continue
                if options["once"]:
                    if encode and not tokenizer_ready:
                        raise CommandError("Provision the document checkpoint tokenizer before encoding.")
                    if not index_ready:
                        raise CommandError("The search index is unavailable; queued writes are retained.")
                    return
                wait_for_work(listener)
            except (OperationalError, ListenerError, OSError):
                connection.close()
                listener = None
                if options["once"]:
                    raise
                log.warning("Embedding worker database is unavailable; retrying.")
                time.sleep(5)
