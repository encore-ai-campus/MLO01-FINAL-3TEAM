import time

from django.core.management.base import BaseCommand
from django.db import close_old_connections

from apps.tickets import discord_closure


class Command(BaseCommand):
    help = "Announce closed Discord inquiries and lock their threads."

    def handle(self, *args, **options):
        while True:
            close_old_connections()
            if not discord_closure.process_one():
                time.sleep(5)
