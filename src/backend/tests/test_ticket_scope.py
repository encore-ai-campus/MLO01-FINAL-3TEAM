import os
import unittest
from unittest.mock import patch
from uuid import uuid4

from django.test import override_settings

from apps.semantic import client
from apps.semantic.ticket_text import TICKET_SCOPE_FIELDS


@unittest.skipUnless(os.environ.get("VOC_TEST_INDEX_URL"), "Requires isolated Qdrant")
class TicketScopeTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(client, "COLLECTION", "test_" + uuid4().hex))
        self.enterContext(override_settings(EMBEDDING_INDEX_URL=os.environ["VOC_TEST_INDEX_URL"],
                                            EMBEDDING_QUERY_REVISION="scope-test"))
        client.prepare_index()
        self.addCleanup(client.index_request, "DELETE", allow_missing=True)

    def test_before_group_limit_and_microsecond_ties(self):
        us = 1798412700123456
        vector = [1.0] + [0.0] * (client.DIMENSION - 1)
        points = []

        def add(distance=0, *, legacy=False, **fields):
            payload = dict(company="a", model=client.MODEL, kind="ticket", revision="scope-test",
                           source=str(uuid4()))
            if not legacy:
                payload.update(ticket_domain="d", created_us=us - 1, ticket_no=99)
            payload.update(fields)
            point_id = str(uuid4())
            points.append({"id": point_id, "payload": payload, "vector": [1.0, distance] + vector[2:]})
            return point_id

        for _ in range(client.SEARCH_GROUP_LIMIT + 1):
            add(created_us=us + 1, ticket_no=1)
        add(ticket_domain="other")
        add(company="b")
        add(source="self")
        add(kind="policy", legacy=True)
        add(revision="wrong")
        add(created_us=us, ticket_no=51)
        add(created_us=us, ticket_no=50)
        earlier = add(.1)
        tie = add(.2, created_us=us, ticket_no=49)
        legacy = add(.3, legacy=True)
        client.index_request("PUT", "/points?wait=true", {"points": points})
        schema = client.index_request("GET")["result"]["payload_schema"]
        self.assertEqual({k: schema[k]["data_type"] for k in TICKET_SCOPE_FIELDS}, TICKET_SCOPE_FIELDS)
        unfiltered = client.search_index(vector, "a", "ticket", exclude="self")
        self.assertEqual(len(unfiltered), client.SEARCH_GROUP_LIMIT)
        self.assertTrue(set(unfiltered).isdisjoint([earlier, tie, legacy]))
        self.assertEqual(client.search_index(vector, "a", "ticket", exclude="self", ticket_scope=("d", us, 50)),
                         [earlier, tie, legacy])
