"""Ticket and policy semantic retrieval."""


class Unavailable(Exception):
    """A payload-free error safe to store with a retryable job."""
