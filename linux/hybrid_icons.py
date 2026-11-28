"""One bounded background icon decode; USB heartbeats never wait for SVG/PNG.

Only catalog-owned entries reach this worker. A request change never queues more
threads or publishes the result for a stale generation. Pixel wire chunks remain
pull-driven by the ESP and are served by Link, not by this thread.
"""
from concurrent.futures import ThreadPoolExecutor

PENDING = object()


class IconWorker:
    def __init__(self, store=None):
        self.store = store
        self._own_store = store is None
        self._revision, self._store_revision = 0, -1
        self.pool = self.future = self.key = None
        self.result = None

    def _render(self, revision, entry):
        # Discover theme paths off the USB thread, and discover them again on
        # list refresh. Startup may precede a theme/package becoming available.
        if self._own_store and self._store_revision != revision:
            from desktop_icons import DesktopIconStore
            self.store = DesktopIconStore(size=64)
            self._store_revision = revision
        return self.store.render(entry)

    def request(self, generation, entry):
        key = (self._revision, generation, entry)
        if self.future is not None:
            if not self.future.done():
                return PENDING
            try:
                self.result = self.future.result()
            except Exception:
                self.result = None
            self.future = None
        if key == self.key:
            return self.result
        if self.pool is None:
            self.pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix='mixos-icon')
        self.key, self.result = key, None
        self.future = self.pool.submit(self._render, self._revision, entry)
        return PENDING

    def invalidate(self):
        # Running decoder finishes in its own worker. No queued or stale work
        # is accepted after the catalog is refreshed, even with identical IDs.
        self._revision += 1
        self.key = None
        self.result = None
