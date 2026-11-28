"""Icon worker cold-start/refresh tests; no display, USB or installed theme needed."""
from concurrent.futures import Future
from dataclasses import replace
from pathlib import Path
import sys
from threading import Event
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'linux'))
from desktop_catalog import CatalogEntry
from hybrid_icons import IconWorker, PENDING


class IconWorkerTests(unittest.TestCase):
    entry = CatalogEntry('editor', 'Editor', 0, ('/usr/bin/editor',), icon_name='editor')

    def worker(self, store=None):
        worker = IconWorker(store)
        self.addCleanup(lambda: worker.pool.shutdown(wait=True) if worker.pool else None)
        return worker

    def completed(self, worker, generation=7, entry=None):
        entry = entry or self.entry
        self.assertIs(worker.request(generation, entry), PENDING)
        worker.future.result(timeout=5)
        return worker.request(generation, entry)

    def test_refresh_recreates_default_store_and_recovers_same_generation_miss(self):
        first, ready = Mock(), Mock()
        first.render.return_value = None
        ready.render.return_value = b'pixels after theme available'
        with patch('desktop_icons.DesktopIconStore', side_effect=[first, ready]) as constructor:
            worker = self.worker()
            self.assertIsNone(self.completed(worker))
            self.assertIsNone(worker.request(7, self.entry))  # One miss per snapshot.
            worker.invalidate()
            self.assertEqual(self.completed(worker), ready.render.return_value)
            self.assertEqual(constructor.call_count, 2)
            first.render.assert_called_once_with(self.entry)
            ready.render.assert_called_once_with(self.entry)

    def test_store_discovery_is_background_and_single_worker(self):
        started, release = Event(), Event()
        def constructor(**kwargs):
            started.set()
            self.assertTrue(release.wait(timeout=5))
            return Mock(render=Mock(return_value=b'pixels'))
        with patch('desktop_icons.DesktopIconStore', side_effect=constructor) as make:
            worker = self.worker()
            try:
                self.assertIs(worker.request(7, self.entry), PENDING)
                self.assertTrue(started.wait(timeout=5))
                for n in range(50):
                    self.assertIs(worker.request(8, replace(self.entry, id='editor-%d' % n)), PENDING)
                self.assertEqual(make.call_count, 1)
            finally:
                release.set()
            worker.future.result(timeout=5)
            self.assertEqual(worker.request(7, self.entry), b'pixels')

    def test_invalidation_drops_stale_result_even_for_identical_entry_and_generation(self):
        store = Mock(render=Mock(return_value=b'fresh'))
        worker = self.worker(store)
        stale = Future()
        worker.future, worker.key = stale, (0, 7, self.entry)
        worker.invalidate()
        self.assertIs(worker.request(7, self.entry), PENDING)
        stale.set_result(b'stale')
        self.assertEqual(self.completed(worker), b'fresh')
        store.render.assert_called_once_with(self.entry)

    def test_decode_failure_can_recover_after_invalidate(self):
        store = Mock(render=Mock(side_effect=[RuntimeError('decoder starting'), b'recovered']))
        worker = self.worker(store)
        self.assertIs(worker.request(7, self.entry), PENDING)
        with self.assertRaises(RuntimeError):
            worker.future.result(timeout=5)
        self.assertIsNone(worker.request(7, self.entry))
        worker.invalidate()
        self.assertEqual(self.completed(worker), b'recovered')


if __name__ == '__main__':
    unittest.main()
