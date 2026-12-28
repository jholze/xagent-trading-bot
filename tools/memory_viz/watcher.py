"""Background poller: new memory_rag_chunks → store upsert + curation → WebSocket broadcast."""

from __future__ import annotations

import logging
import os
import threading
import time
from collections import OrderedDict
from typing import Any, Callable

from tools.memory_viz.mongo_source import (
    chunk_doc_to_node,
    fetch_rag_docs,
    mongo_configured,
)
from tools.memory_viz.store import CortexStore
from tools.memory_viz.ws_hub import get_hub

log = logging.getLogger(__name__)

DEFAULT_KNOWN_MULTIPLIER = 4
MIN_KNOWN_CAP = 1000


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name) or default)
    except (TypeError, ValueError):
        return default


class MemoryWatcher:
    def __init__(
        self,
        store: CortexStore,
        *,
        poll_sec: float | None = None,
        fetch_fn: Callable[..., list[dict[str, Any]]] | None = None,
        broadcast_fn: Callable[[dict[str, Any]], int] | None = None,
        max_known: int | None = None,
    ) -> None:
        self.store = store
        self.poll_sec = poll_sec if poll_sec is not None else _env_float("MEMORY_VIZ_POLL_SEC", 5.0)
        self._fetch = fetch_fn or fetch_rag_docs
        self._broadcast = broadcast_fn or (lambda ev: get_hub().broadcast(ev))
        self.max_known = (
            max(1, int(max_known))
            if max_known is not None
            else max(self.store.max_nodes * DEFAULT_KNOWN_MULTIPLIER, MIN_KNOWN_CAP)
        )
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._known: OrderedDict[str, None] = OrderedDict()
        self._last_created = ""
        self._evicted_floor_ts = ""
        self._evicted_floor_ids: set[str] = set()
        self.polls = 0
        self.added_total = 0
        self.curations = 0
        self.last_error = ""

    def _remember(self, cid: str) -> None:
        if not cid:
            return
        if cid in self._known:
            self._known.move_to_end(cid)
            return
        self._known[cid] = None
        while len(self._known) > self.max_known:
            self._known.popitem(last=False)

    def _sync_floor(self) -> None:
        store_floor = self.store.evicted_floor_ts
        store_ids = set(self.store.evicted_floor_ids)
        if store_floor > self._evicted_floor_ts:
            self._evicted_floor_ts = store_floor
            self._evicted_floor_ids = store_ids
            return
        if store_floor and store_floor == self._evicted_floor_ts:
            self._evicted_floor_ids.update(store_ids)

    def _is_stale_evicted(self, created_at: str, cid: str = "") -> bool:
        """Reject already-evicted chunks without dropping brand-new same-second ids.

        `created_at` is second-resolution, so a timestamp-only `<=` floor cannot
        tell an evicted id at T from a new id at T. Older-than-floor timestamps
        stay blocked; ids evicted at the floor second stay blocked by id.
        """
        self._sync_floor()
        if cid and self.store.is_blocked_id(cid):
            return True
        if created_at and self._evicted_floor_ts:
            if created_at < self._evicted_floor_ts:
                return True
            if created_at == self._evicted_floor_ts and cid and cid in self._evicted_floor_ids:
                return True
        if not created_at:
            return False
        if self.store.node_count >= self.store.max_nodes:
            oldest = self.store.oldest_created_at
            if oldest and created_at < oldest:
                return True
        return False

    def seed_known_from_store(self) -> None:
        pub = self.store.public_cortex()
        self._known.clear()
        times: list[str] = []
        for n in pub.get("nodes") or []:
            cid = str(n.get("id") or "")
            if cid:
                self._remember(cid)
            ca = str(n.get("created_at") or "")
            if ca:
                times.append(ca)
        self._last_created = max(times) if times else ""
        self._sync_floor()

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self.seed_known_from_store()
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="memory-viz-watcher", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=2.0)

    def poll_once(self) -> list[dict[str, Any]]:
        """One poll + curation cycle; returns public nodes that were newly added."""
        self.polls += 1
        before = self.store.health()
        evicted_before = int(before.get("evicted_total") or 0)
        deduped_before = int(before.get("deduped_total") or 0)
        known_ids = set(self._known.keys())
        docs: list[dict[str, Any]] = []
        primary_ok = False
        try:
            docs = self._fetch(
                limit=200,
                since_created_at=self._last_created or None,
                exclude_ids=known_ids,
            )
            primary_ok = True
            self.last_error = ""
        except Exception as e:
            self.last_error = str(e)[:200]
            docs = []

        # Also catch inserts with same/older created_at but new ids,
        # without re-loading entries already evicted past the floor.
        if primary_ok and not docs:
            try:
                recent = self._fetch(limit=80, exclude_ids=known_ids)
                docs = [
                    d
                    for d in recent
                    if not self._is_stale_evicted(
                        str(d.get("created_at") or ""),
                        str(d.get("chunk_id") or d.get("_id") or ""),
                    )
                ]
            except Exception as e:
                self.last_error = str(e)[:200]
                docs = []

        added_ids: list[str] = []
        for doc in docs:
            cid = str(doc.get("chunk_id") or doc.get("_id") or "")
            if not cid or cid in self._known:
                continue
            ca = str(doc.get("created_at") or "")
            if self._is_stale_evicted(ca, cid):
                self._remember(cid)
                continue
            # provisional index; store reindexes
            node, vec, text = chunk_doc_to_node(doc, index=0)
            added = self.store.add_node(node, vec, text)
            self._remember(cid)
            if ca > self._last_created:
                self._last_created = ca
            self._sync_floor()
            if not added:
                continue
            added_ids.append(cid)
            self.added_total += 1

        # Periodic curation on every poll cycle so the cap and dedupe hold even without restarts.
        try:
            curation = self.store.curate()
        except Exception as e:
            log.warning("memory watcher curation failed: %s", e, exc_info=True)
            self.last_error = str(e)[:200]
            curation = {"evicted_ids": [], "deduped_ids": [], "node_count": self.store.node_count}
        self.curations += 1
        evicted_ids = list(curation.get("evicted_ids") or [])
        deduped_ids = list(curation.get("deduped_ids") or [])
        for eid in evicted_ids:
            self._remember(eid)
        for did in deduped_ids:
            self._remember(did)
        self._sync_floor()

        new_public: list[dict[str, Any]] = []
        for cid in added_ids:
            full = self.store.get_node(cid)
            if not full:
                continue
            new_public.append(
                {
                    "i": full.get("i"),
                    "id": full.get("id"),
                    "pos": full.get("pos"),
                    "col": full.get("col"),
                    "lobe": full.get("lobe"),
                    "symbol": full.get("symbol"),
                    "source": full.get("source"),
                    "type": full.get("type"),
                    "title": full.get("title"),
                    "preview": full.get("preview"),
                    "created_at": full.get("created_at"),
                    "repeat_count": full.get("repeat_count", 1),
                    "nbs": full.get("nbs") or [],
                }
            )

        after = self.store.health()
        evicted_delta = int(after.get("evicted_total") or 0) - evicted_before
        deduped_delta = int(after.get("deduped_total") or 0) - deduped_before
        snapshot_changed = bool(evicted_ids or deduped_ids or evicted_delta or deduped_delta)
        ts = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        if snapshot_changed:
            # Eviction/dedupe reindexes the server snapshot. Clients must reload
            # instead of appending, or the open dashboard grows without bound
            # and query highlights use stale indices.
            self._broadcast(
                {
                    "type": "cortex_sync",
                    "revision": self.store.revision,
                    "node_count": self.store.node_count,
                    "max_nodes": self.store.max_nodes,
                    "evicted": max(len(evicted_ids), evicted_delta),
                    "deduped": max(len(deduped_ids), deduped_delta),
                    "ts": ts,
                }
            )
        elif new_public:
            all_links: list[dict] = []
            for p in new_public:
                all_links.extend(self.store.graph_links_for_id(str(p.get("id") or "")))
            self._broadcast(
                {
                    "type": "nodes_added",
                    "nodes": new_public,
                    "links": all_links,
                    "node_count": self.store.node_count,
                    "max_nodes": self.store.max_nodes,
                    "revision": self.store.revision,
                    "ts": ts,
                }
            )
        return new_public

    def _loop(self) -> None:
        while not self._stop.is_set():
            if mongo_configured() or self._fetch is not fetch_rag_docs:
                try:
                    self.poll_once()
                except Exception as e:
                    log.warning("memory watcher poll failed: %s", e, exc_info=True)
                    self.last_error = str(e)[:200]
            self._stop.wait(max(1.0, float(self.poll_sec)))


_WATCHER: MemoryWatcher | None = None


def get_watcher() -> MemoryWatcher | None:
    return _WATCHER


def start_watcher(store: CortexStore, **kwargs) -> MemoryWatcher | None:
    global _WATCHER
    if not mongo_configured() and kwargs.get("fetch_fn") is None:
        # only auto-start for real mongo unless test injects fetch_fn
        if not kwargs.get("force"):
            return None
    _WATCHER = MemoryWatcher(store, **{k: v for k, v in kwargs.items() if k != "force"})
    _WATCHER.start()
    return _WATCHER


def stop_watcher() -> None:
    global _WATCHER
    if _WATCHER:
        _WATCHER.stop()
        _WATCHER = None
