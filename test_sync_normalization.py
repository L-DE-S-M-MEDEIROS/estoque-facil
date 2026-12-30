from __future__ import annotations

import copy
import json
import unittest
from datetime import date
from unittest.mock import patch

from cloud_sync import CloudSync, CloudSyncError
from database_utils import get_sync_state, has_pending_sync
from sync_merge import canonical_payload
import test_conditional_sync as protocol


def firebase_roundtrip(snapshot):
    """REST fixtures: JSON nulls/empty child nodes do not survive storage."""
    return json.loads(json.dumps(snapshot), object_pairs_hook=lambda pairs: {
        key: value for key, value in pairs if value is not None and value != [] and value != {}
    })


class NormalizedSyncTests(unittest.TestCase):
    setUp = protocol.ConditionalSyncTests.setUp
    sale = protocol.ConditionalSyncTests.sale
    note = protocol.ConditionalSyncTests.note
    def common_count(self):
        self.a.add_movement(self.pid, 'inventario', 20, date.today().isoformat(), 'Conferência', 'Teste')
        self.ca.synchronize(self.a.db)
        self.cb.synchronize(self.b.db)

    def normalize_remote(self):
        self.server.snapshot = firebase_roundtrip(self.server.snapshot)
        self.server.generation += 1

    def different_ids_on_b(self):
        with self.b.db:
            self.b.db.execute("UPDATE sqlite_sequence SET seq=1000 WHERE name IN ('movements','movement_batches')")

    def test_null_omission_does_not_block_new_absolute_count(self):
        self.common_count()
        self.a.add_movement(self.pid, 'inventario', 18, date.today().isoformat(), 'Nova conferência', 'Teste')
        self.normalize_remote()
        self.ca.synchronize(self.a.db)
        self.assertFalse(has_pending_sync(self.a.db))
        self.assertEqual(self.a.stock(self.pid), 18)
        self.assertEqual(len(self.server.snapshot['payload']['tables']['movements']), 3)

    def test_idle_wire_roundtrip_does_not_download_or_increment_local_revision(self):
        self.normalize_remote()
        original_revision = get_sync_state(self.a.db)
        writes = len([call for call in self.server.calls if call[0] == 'PUT'])
        with patch.object(self.ca, '_download_snapshot', side_effect=AssertionError('Unchanged inventory must not be replaced')):
            for _ in range(5):
                self.assertEqual(self.ca.synchronize(self.a.db)['action'], 'unchanged')
        self.assertEqual(get_sync_state(self.a.db), original_revision)
        self.assertEqual(len([call for call in self.server.calls if call[0] == 'PUT']), writes)

    def test_three_way_merge_ignores_remote_null_omission_and_old_count(self):
        self.common_count()
        self.sale(self.a, 3)
        self.note(self.b, 'Edição independente')
        self.cb.synchronize(self.b.db)
        self.normalize_remote()
        self.ca.synchronize(self.a.db)
        self.assertEqual(self.a.stock(self.pid), 17)
        self.assertEqual(self.a.product(self.pid)['notes'], 'Edição independente')
        self.assertFalse(has_pending_sync(self.a.db))

    def test_sales_after_shared_historical_count_are_additive(self):
        self.common_count()
        self.different_ids_on_b()
        self.sale(self.a, 3)
        self.sale(self.b, 5)
        self.cb.synchronize(self.b.db)
        self.normalize_remote()
        self.ca.synchronize(self.a.db)
        self.assertEqual(self.a.stock(self.pid), 12)
        self.assertEqual(len(self.server.snapshot['payload']['tables']['movements']), 4)
        self.assertFalse(has_pending_sync(self.a.db))

    def test_actual_concurrent_absolute_count_still_blocks_without_data_loss(self):
        self.common_count()
        self.different_ids_on_b()
        self.a.add_movement(self.pid, 'inventario', 18, date.today().isoformat(), 'Conferência', 'Teste')
        self.sale(self.b, 5)
        self.cb.synchronize(self.b.db)
        self.normalize_remote()
        remote = copy.deepcopy(self.server.snapshot)
        with self.assertRaisesRegex(CloudSyncError, 'Contagem e movimentações simultâneas'):
            self.ca.synchronize(self.a.db)
        self.assertEqual(self.server.snapshot, remote)
        self.assertEqual(self.a.stock(self.pid), 18)
        self.assertTrue(has_pending_sync(self.a.db))

    def test_canonical_fingerprint_handles_wire_shapes_order_and_numeric_types(self):
        original = {'format': 1, 'app': 'Test', 'exported_at': 'before', 'tables': {
            'products': [{'id': 2, 'minimum': 0.0, 'cost': None, 'active': 0, 'name': ''}, {'id': 1, 'cost': 1.0}],
            'monthly_stock_counts': [],
        }, 'photos': []}
        wire = {'format': 1, 'app': 'Test', 'exported_at': 'after', 'tables': {
            'products': [{'id': 1, 'cost': 1}, {'id': 2, 'minimum': 0, 'active': 0, 'name': ''}],
        }}
        self.assertEqual(CloudSync.payload_fingerprint(original), CloudSync.payload_fingerprint(wire))
        changed = copy.deepcopy(wire)
        changed['tables']['products'][1]['minimum'] = 1
        self.assertNotEqual(CloudSync.payload_fingerprint(original), CloudSync.payload_fingerprint(changed))
        self.assertIn('name', canonical_payload(original)['tables']['products'][1])
