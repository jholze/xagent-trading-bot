"""Unit tests for memory-cortex hard cap, deduplication, periodic curation, and bounded watcher."""

from __future__ import annotations

import json
import os
import subprocess
import threading
import time
import unittest
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

from tools.memory_viz.mongo_source import chunk_doc_to_node
from tools.memory_viz.server import CortexHandler, ensure_store_loaded, reset_boot_for_tests
from tools.memory_viz.store import (
    DEFAULT_MAX_NODES,
    CortexStore,
    reset_store_for_tests,
    resolve_max_nodes,
)
from tools.memory_viz.watcher import MemoryWatcher
from tools.memory_viz.ws_hub import reset_hub_for_tests


def _make_doc(
    cid: str,
    text: str,
    *,
    created_at: str,
    symbol: str = "BTC/USDT",
    chunk_type: str = "dca_decision",
    title: str = "dca_decision",
    source: str = "dca_policy",
) -> dict:
    return {
        "_id": cid,
        "chunk_id": cid,
        "text": text,
        "metadata": {
            "type": chunk_type,
            "symbol": symbol,
            "title": title,
            "source": source,
        },
        "created_at": created_at,
        "embedding": [],
    }


class TestCortexStoreCapAndDedupe(unittest.TestCase):
    def test_default_and_env_max_nodes(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("MEMORY_VIZ_MAX_CHUNKS", None)
            self.assertEqual(resolve_max_nodes(), DEFAULT_MAX_NODES)
            self.assertEqual(CortexStore().max_nodes, 3000)

        with mock.patch.dict(os.environ, {"MEMORY_VIZ_MAX_CHUNKS": "42"}, clear=False):
            self.assertEqual(resolve_max_nodes(), 42)
            self.assertEqual(CortexStore().max_nodes, 42)

        with mock.patch.dict(os.environ, {"MEMORY_VIZ_MAX_CHUNKS": "not-a-number"}, clear=False):
            self.assertEqual(resolve_max_nodes(), DEFAULT_MAX_NODES)

    def test_hard_cap_evicts_oldest_and_keeps_indexes_consistent(self):
        store = CortexStore(max_nodes=5)
        for k in range(12):
            doc = _make_doc(
                f"c_{k:02d}",
                f"Unique BTC decision number {k}",
                created_at=f"2026-12-27T10:00:{k:02d}Z",
            )
            node, vec, text = chunk_doc_to_node(doc, index=0)
            self.assertTrue(store.add_node(node, vec, text))

        self.assertEqual(store.node_count, 5)
        pub = store.public_cortex()
        self.assertEqual(pub["node_count"], 5)
        self.assertEqual(pub["max_nodes"], 5)
        ids = [n["id"] for n in pub["nodes"]]
        self.assertEqual(ids, ["c_07", "c_08", "c_09", "c_10", "c_11"])

        # Indexes, vectors, texts, get_node, and query must all match 0..4
        self.assertEqual([n["i"] for n in pub["nodes"]], [0, 1, 2, 3, 4])
        self.assertEqual(len(store._vectors), 5)
        self.assertEqual(len(store._texts), 5)
        for idx, cid in enumerate(ids):
            fetched = store.get_node(cid)
            self.assertIsNotNone(fetched)
            self.assertEqual(fetched["i"], idx)
            self.assertIn(f"number {idx + 7}", fetched["text"])
        self.assertIsNone(store.get_node("c_00"))
        self.assertIsNone(store.get_node("c_06"))

        q = store.query("Unique BTC decision number 11", top_k=5)
        self.assertEqual(len(q["hits"]), 5)
        self.assertTrue(all(0 <= i < 5 for i in q["indices"]))

        h = store.health()
        self.assertEqual(h["node_count"], 5)
        self.assertEqual(h["max_nodes"], 5)
        self.assertEqual(h["evicted_total"], 7)

    def test_duplicate_content_collapses_keeping_newest_and_repeat_count(self):
        store = CortexStore(max_nodes=10)
        same_text = "DCA decision BTC/USDT: action=skip applied=apply live reasons=[dca_guard_below_avg]"

        d1 = _make_doc("dup_1", same_text, created_at="2026-12-27T10:00:01Z")
        d2 = _make_doc("dup_2", same_text, created_at="2026-12-27T10:00:05Z")
        d3 = _make_doc("dup_3", same_text, created_at="2026-12-27T10:00:03Z")  # older out-of-order

        n1, v1, t1 = chunk_doc_to_node(d1, index=0)
        n2, v2, t2 = chunk_doc_to_node(d2, index=0)
        n3, v3, t3 = chunk_doc_to_node(d3, index=0)

        self.assertTrue(store.add_node(n1, v1, t1))
        self.assertFalse(store.add_node(n2, v2, t2))
        self.assertFalse(store.add_node(n3, v3, t3))

        self.assertEqual(store.node_count, 1)
        self.assertIsNone(store.get_node("dup_1"))
        self.assertIsNone(store.get_node("dup_3"))
        kept = store.get_node("dup_2")
        self.assertIsNotNone(kept)
        self.assertEqual(kept["created_at"], "2026-12-27T10:00:05Z")
        self.assertEqual(kept["repeat_count"], 3)
        self.assertEqual(store.health()["deduped_total"], 2)

    def test_install_curates_initial_load_duplicates_and_overflow(self):
        store = CortexStore(max_nodes=3)
        docs = [
            _make_doc("init_1", "same body", created_at="2026-12-27T09:00:01Z"),
            _make_doc("init_2", "same body", created_at="2026-12-27T09:00:02Z"),
            _make_doc("init_3", "unique A", created_at="2026-12-27T09:00:03Z"),
            _make_doc("init_4", "unique B", created_at="2026-12-27T09:00:04Z"),
            _make_doc("init_5", "unique C", created_at="2026-12-27T09:00:05Z"),
        ]
        nodes, vecs, texts = [], [], []
        for i, d in enumerate(docs):
            n, v, t = chunk_doc_to_node(d, index=i)
            nodes.append(n)
            vecs.append(v)
            texts.append(t)
        store._install({"nodes": nodes, "texts": texts, "demo": False}, vecs, source="mongo")
        self.assertEqual(store.node_count, 3)
        ids = [n["id"] for n in store.public_cortex()["nodes"]]
        # init_1 deduped into init_2 (oldest of the 4 unique), then init_2 evicted to meet cap=3
        self.assertEqual(ids, ["init_3", "init_4", "init_5"])

    def test_demo_neighbor_indices_stay_valid_after_eviction(self):
        store = CortexStore(max_nodes=12)
        store.load_demo(variants_per_seed=2)
        self.assertEqual(store.node_count, 12)
        pub = store.public_cortex()
        for n in pub["nodes"]:
            for nb in n["nbs"]:
                self.assertGreaterEqual(nb, 0)
                self.assertLess(nb, 12)
                self.assertNotEqual(nb, n["i"])


class TestWatcherCurationAndBoundedKnown(unittest.TestCase):
    def test_evicted_ids_do_not_return_on_fallback_even_after_known_rotates(self):
        store = CortexStore(max_nodes=4)
        all_docs = [
            _make_doc(
                f"doc_{k:02d}",
                f"Distinct memory event {k}",
                created_at=f"2026-12-27T12:00:{k:02d}Z",
            )
            for k in range(10)
        ]

        # Simulate a Mongo collection that returns newest docs on both primary and fallback fetches.
        def fake_fetch(*, limit=200, since_created_at=None, exclude_ids=None):
            skip = exclude_ids or set()
            out = []
            for d in reversed(all_docs):
                if since_created_at and d["created_at"] <= since_created_at:
                    continue
                if d["chunk_id"] in skip:
                    continue
                out.append(d)
                if len(out) >= limit:
                    break
            return out

        events = []
        # Deliberately tiny max_known=5 so evicted IDs (doc_00..doc_04) fall out of _known!
        w = MemoryWatcher(
            store,
            poll_sec=60,
            fetch_fn=fake_fetch,
            broadcast_fn=lambda ev: events.append(ev) or 1,
            max_known=5,
        )

        # Poll 1: ingests all 10 docs (reversed order newest-first, then cap evicts oldest 6).
        w.poll_once()
        self.assertEqual(store.node_count, 4)
        self.assertLessEqual(len(w._known), 5)
        kept_ids_1 = [n["id"] for n in store.public_cortex()["nodes"]]
        self.assertEqual(sorted(kept_ids_1), ["doc_06", "doc_07", "doc_08", "doc_09"])

        # Poll 2 & 3: primary returns [], fallback returns newest 80 including evicted doc_00..doc_05
        # whose IDs have already rotated out of _known. Floor timestamp must block them!
        added_2 = w.poll_once()
        added_3 = w.poll_once()
        self.assertEqual(added_2, [])
        self.assertEqual(added_3, [])
        self.assertEqual(store.node_count, 4)
        self.assertLessEqual(len(w._known), 5)
        self.assertEqual(sorted(n["id"] for n in store.public_cortex()["nodes"]), ["doc_06", "doc_07", "doc_08", "doc_09"])
        self.assertEqual(w.curations, 3)

    def test_watcher_dedupes_repeated_content_without_inflating_store_or_broadcast(self):
        store = CortexStore(max_nodes=10)
        batch_num = {"n": 0}
        same_text = "DCA decision ETH/USDT: action=skip reasons=[dca_guard_below_avg]"

        def fake_fetch(*, limit=200, since_created_at=None, exclude_ids=None):
            batch_num["n"] += 1
            if batch_num["n"] == 1:
                return [
                    _make_doc("eth_1", same_text, created_at="2026-12-27T13:00:01Z", symbol="ETH/USDT"),
                    _make_doc("eth_2", same_text, created_at="2026-12-27T13:00:02Z", symbol="ETH/USDT"),
                    _make_doc("eth_3", same_text, created_at="2026-12-27T13:00:03Z", symbol="ETH/USDT"),
                ]
            return []

        events = []
        w = MemoryWatcher(
            store,
            poll_sec=60,
            fetch_fn=fake_fetch,
            broadcast_fn=lambda ev: events.append(ev) or 1,
        )
        added = w.poll_once()
        self.assertEqual(store.node_count, 1)
        kept = store.get_node("eth_3")
        self.assertIsNotNone(kept)
        self.assertEqual(kept["repeat_count"], 3)
        self.assertLessEqual(len(added), 1)

    def test_same_second_burst_after_floor_keeps_new_ids_and_cap(self):
        store = CortexStore(max_nodes=3)
        seed = [
            _make_doc("a", "seed A", created_at="2026-12-28T10:00:00Z"),
            _make_doc("b", "seed B", created_at="2026-12-28T10:00:01Z"),
            _make_doc("c", "seed C", created_at="2026-12-28T10:00:01Z"),
        ]
        live = {"docs": list(seed)}
        for doc in seed:
            node, vec, text = chunk_doc_to_node(doc, index=0)
            self.assertTrue(store.add_node(node, vec, text))

        def fake_fetch(*, limit=200, since_created_at=None, exclude_ids=None):
            skip = exclude_ids or set()
            out = []
            for d in reversed(live["docs"]):
                if since_created_at and d["created_at"] <= since_created_at:
                    continue
                if d["chunk_id"] in skip:
                    continue
                out.append(d)
                if len(out) >= limit:
                    break
            return out

        w = MemoryWatcher(
            store,
            poll_sec=60,
            fetch_fn=fake_fetch,
            broadcast_fn=lambda ev: 1,
            max_known=20,
        )
        w.seed_known_from_store()
        self.assertEqual(sorted(n["id"] for n in store.public_cortex()["nodes"]), ["a", "b", "c"])

        live["docs"].append(_make_doc("d", "burst D", created_at="2026-12-28T10:00:01Z"))
        w.poll_once()
        self.assertEqual(sorted(n["id"] for n in store.public_cortex()["nodes"]), ["b", "c", "d"])
        self.assertEqual(store.evicted_floor_ts, "2026-12-28T10:00:00Z")

        live["docs"].append(_make_doc("e", "burst E", created_at="2026-12-28T10:00:01Z"))
        w.poll_once()
        self.assertEqual(sorted(n["id"] for n in store.public_cortex()["nodes"]), ["c", "d", "e"])
        self.assertEqual(store.evicted_floor_ts, "2026-12-28T10:00:01Z")
        self.assertIn("b", store.evicted_floor_ids)

        live["docs"].append(_make_doc("f", "burst F", created_at="2026-12-28T10:00:01Z"))
        w.poll_once()
        kept = [n["id"] for n in store.public_cortex()["nodes"]]
        self.assertEqual(store.node_count, 3)
        self.assertEqual(sorted(kept), ["d", "e", "f"])
        self.assertFalse(w._is_stale_evicted("2026-12-28T10:00:01Z", "f"))
        self.assertTrue(w._is_stale_evicted("2026-12-28T10:00:01Z", "b"))
        self.assertIsNone(store.get_node("b"))
        self.assertIsNotNone(store.get_node("f"))

        # Already-evicted same-second ids must not return after _known rotation.
        w._known.clear()
        w.poll_once()
        self.assertEqual(sorted(n["id"] for n in store.public_cortex()["nodes"]), ["d", "e", "f"])
        self.assertEqual(store.node_count, 3)

    def test_same_second_window_accepts_newer_chunk_after_cap(self):
        store = CortexStore(max_nodes=5)
        live = {
            "docs": [
                _make_doc(f"b{k}", f"same second {k}", created_at="2026-12-28T11:00:00Z")
                for k in range(5)
            ]
        }
        for doc in live["docs"]:
            node, vec, text = chunk_doc_to_node(doc, index=0)
            self.assertTrue(store.add_node(node, vec, text))

        def fake_fetch(*, limit=200, since_created_at=None, exclude_ids=None):
            skip = exclude_ids or set()
            out = []
            for d in reversed(live["docs"]):
                if since_created_at and d["created_at"] <= since_created_at:
                    continue
                if d["chunk_id"] in skip:
                    continue
                out.append(d)
                if len(out) >= limit:
                    break
            return out

        w = MemoryWatcher(
            store,
            poll_sec=60,
            fetch_fn=fake_fetch,
            broadcast_fn=lambda ev: 1,
        )
        w.seed_known_from_store()
        self.assertEqual(store.node_count, 5)

        live["docs"].append(_make_doc("b5", "same second 5", created_at="2026-12-28T11:00:00Z"))
        w.poll_once()
        self.assertEqual(store.node_count, 5)
        self.assertIsNotNone(store.get_node("b5"))
        self.assertEqual(store.evicted_floor_ts, "2026-12-28T11:00:00Z")

        live["docs"].append(_make_doc("b6", "same second 6", created_at="2026-12-28T11:00:00Z"))
        w.poll_once()
        kept = [n["id"] for n in store.public_cortex()["nodes"]]
        self.assertEqual(store.node_count, 5)
        self.assertIn("b6", kept)
        self.assertNotIn("b0", kept)
        self.assertIsNone(store.get_node("b0"))

    def test_same_second_dedupe_sibling_does_not_replace_kept_id_after_known_rotation(self):
        store = CortexStore(max_nodes=3)
        same = "identical same-second memory body"
        live = {
            "docs": [
                _make_doc("a", same, created_at="2026-12-28T15:00:00Z"),
                _make_doc("c", same, created_at="2026-12-28T15:00:00Z"),
            ]
        }
        for doc in live["docs"]:
            node, vec, text = chunk_doc_to_node(doc, index=0)
            store.add_node(node, vec, text)

        def fake_fetch(*, limit=200, since_created_at=None, exclude_ids=None):
            skip = exclude_ids or set()
            out = []
            for d in reversed(live["docs"]):
                if since_created_at and d["created_at"] <= since_created_at:
                    continue
                if d["chunk_id"] in skip:
                    continue
                out.append(d)
                if len(out) >= limit:
                    break
            return out

        w = MemoryWatcher(
            store,
            poll_sec=60,
            fetch_fn=fake_fetch,
            broadcast_fn=lambda ev: 1,
            max_known=2,
        )
        w.seed_known_from_store()
        kept_before = [n["id"] for n in store.public_cortex()["nodes"]]
        self.assertEqual(store.node_count, 1)
        self.assertEqual(len(kept_before), 1)
        kept_id = kept_before[0]
        self.assertIn(kept_id, {"a", "c"})
        sibling = "c" if kept_id == "a" else "a"
        self.assertTrue(store.is_retired_id(sibling))

        w._known.clear()
        w.poll_once()
        kept_after = [n["id"] for n in store.public_cortex()["nodes"]]
        self.assertEqual(store.node_count, 1)
        self.assertEqual(kept_after, [kept_id])
        self.assertIsNotNone(store.get_node(kept_id))
        self.assertIsNone(store.get_node(sibling))
        self.assertLessEqual(len(store.retired_ids), max(store.max_nodes * 4, 1000))

    def test_resurrected_same_second_sibling_does_not_displace_unique_node(self):
        store = CortexStore(max_nodes=2)
        dup = "duplicate same-second body"
        live = {
            "docs": [
                _make_doc("a", dup, created_at="2026-12-28T15:00:00Z"),
                _make_doc("b", "unique body B", created_at="2026-12-28T15:00:00Z"),
                _make_doc("c", dup, created_at="2026-12-28T15:00:00Z"),
                _make_doc("d", "unique body D", created_at="2026-12-28T15:00:00Z"),
            ]
        }
        for doc in live["docs"]:
            node, vec, text = chunk_doc_to_node(doc, index=0)
            store.add_node(node, vec, text)

        def fake_fetch(*, limit=200, since_created_at=None, exclude_ids=None):
            skip = exclude_ids or set()
            out = []
            for d in reversed(live["docs"]):
                if since_created_at and d["created_at"] <= since_created_at:
                    continue
                if d["chunk_id"] in skip:
                    continue
                out.append(d)
                if len(out) >= limit:
                    break
            return out

        w = MemoryWatcher(
            store,
            poll_sec=60,
            fetch_fn=fake_fetch,
            broadcast_fn=lambda ev: 1,
            max_known=2,
        )
        w.seed_known_from_store()
        kept_before = sorted(n["id"] for n in store.public_cortex()["nodes"])
        self.assertEqual(store.node_count, 2)
        self.assertIn("b", kept_before)
        self.assertIn("d", kept_before)

        w._known.clear()
        w.poll_once()
        kept_after = sorted(n["id"] for n in store.public_cortex()["nodes"])
        self.assertEqual(store.node_count, 2)
        self.assertEqual(kept_after, kept_before)
        self.assertIsNotNone(store.get_node("b"))
        self.assertIsNotNone(store.get_node("d"))
        self.assertIsNone(store.get_node("a"))
        self.assertIsNone(store.get_node("c"))
        self.assertLessEqual(store.node_count, store.max_nodes)

    def test_collapsed_sibling_stays_blocked_after_retired_set_rotates(self):
        store = CortexStore(max_nodes=2)
        dup = "duplicate same-second body"
        live = {
            "docs": [
                _make_doc("a", dup, created_at="2026-12-28T15:00:00Z"),
                _make_doc("b", "unique body B", created_at="2026-12-28T15:00:00Z"),
                _make_doc("c", dup, created_at="2026-12-28T15:00:00Z"),
                _make_doc("d", "unique body D", created_at="2026-12-28T15:00:00Z"),
            ]
        }
        for doc in live["docs"]:
            node, vec, text = chunk_doc_to_node(doc, index=0)
            store.add_node(node, vec, text)

        def fake_fetch(*, limit=200, since_created_at=None, exclude_ids=None):
            skip = exclude_ids or set()
            out = []
            for d in reversed(live["docs"]):
                if since_created_at and d["created_at"] <= since_created_at:
                    continue
                if d["chunk_id"] in skip:
                    continue
                out.append(d)
                if len(out) >= limit:
                    break
            return out

        w = MemoryWatcher(
            store,
            poll_sec=60,
            fetch_fn=fake_fetch,
            broadcast_fn=lambda ev: 1,
            max_known=2,
        )
        w.seed_known_from_store()
        self.assertEqual(sorted(n["id"] for n in store.public_cortex()["nodes"]), ["b", "d"])
        self.assertTrue(store.is_retired_id("c"))

        retire_cap = max(store.max_nodes * 4, 1000)
        with store._lock:
            for i in range(retire_cap + 5):
                store._retire_id_locked(f"rotate_{i}", "2026-12-28T15:00:00Z")
        self.assertFalse(store.is_retired_id("c"))
        self.assertTrue(store.is_blocked_id("c"))
        self.assertLessEqual(len(store.retired_ids), retire_cap)

        node_c, vec_c, text_c = chunk_doc_to_node(live["docs"][2], index=0)
        self.assertFalse(store.add_node(node_c, vec_c, text_c))
        self.assertEqual(sorted(n["id"] for n in store.public_cortex()["nodes"]), ["b", "d"])

        w._known.clear()
        w.poll_once()
        kept_after = sorted(n["id"] for n in store.public_cortex()["nodes"])
        self.assertEqual(store.node_count, 2)
        self.assertEqual(kept_after, ["b", "d"])
        self.assertIsNotNone(store.get_node("b"))
        self.assertIsNone(store.get_node("c"))
        self.assertLessEqual(store.node_count, store.max_nodes)


class TestLiveUiFollowsCappedSnapshot(unittest.TestCase):
    def test_watcher_broadcasts_cortex_sync_after_eviction(self):
        store = CortexStore(max_nodes=3)
        seed = [
            _make_doc(f"n{k}", f"live snapshot {k}", created_at=f"2026-12-28T12:00:0{k}Z")
            for k in range(3)
        ]
        live = {"docs": list(seed)}
        for doc in seed:
            node, vec, text = chunk_doc_to_node(doc, index=0)
            self.assertTrue(store.add_node(node, vec, text))

        def fake_fetch(*, limit=200, since_created_at=None, exclude_ids=None):
            skip = exclude_ids or set()
            out = []
            for d in reversed(live["docs"]):
                if since_created_at and d["created_at"] <= since_created_at:
                    continue
                if d["chunk_id"] in skip:
                    continue
                out.append(d)
                if len(out) >= limit:
                    break
            return out

        events = []
        w = MemoryWatcher(
            store,
            poll_sec=60,
            fetch_fn=fake_fetch,
            broadcast_fn=lambda ev: events.append(ev) or 1,
        )
        w.seed_known_from_store()
        live["docs"].append(
            _make_doc("n3", "live snapshot 3", created_at="2026-12-28T12:00:03Z")
        )
        w.poll_once()
        self.assertEqual(store.node_count, 3)
        self.assertTrue(events)
        self.assertEqual(events[-1]["type"], "cortex_sync")
        self.assertEqual(events[-1]["node_count"], 3)
        self.assertEqual(events[-1]["max_nodes"], 3)
        pub = store.public_cortex()
        self.assertEqual(pub["node_count"], 3)
        self.assertEqual([n["i"] for n in pub["nodes"]], [0, 1, 2])
        self.assertEqual(sorted(n["id"] for n in pub["nodes"]), ["n1", "n2", "n3"])
        q = store.query("live snapshot 3", top_k=3)
        self.assertTrue(all(0 <= i < 3 for i in q["indices"]))
        hit_ids = {h["id"] for h in q["hits"]}
        kept_ids = {n["id"] for n in pub["nodes"]}
        self.assertTrue(hit_ids <= kept_ids)
        self.assertLessEqual(pub["node_count"], pub["max_nodes"])

    def test_snapshot_sync_helper_and_main_reload_contract(self):
        root = Path(__file__).resolve().parents[2]
        helper = root / "tools/memory_viz/static/js/snapshot_sync.js"
        main_js = (root / "tools/memory_viz/static/js/main.js").read_text(encoding="utf-8")
        self.assertIn("cortex_sync", main_js)
        self.assertIn("/api/cortex", main_js)
        self.assertIn("clientNeedsSnapshot", main_js)
        script = """
import { clientNeedsSnapshot, cortexHitIndices } from %s;
const reload = clientNeedsSnapshot({
  messageType: "nodes_added",
  clientCount: 3,
  clientRevision: 4,
  clientMaxNodes: 3,
  incomingCount: 1,
  serverNodeCount: 3,
  serverRevision: 6,
  serverMaxNodes: 3,
});
const append = clientNeedsSnapshot({
  messageType: "nodes_added",
  clientCount: 2,
  clientRevision: 2,
  clientMaxNodes: 3,
  incomingCount: 1,
  serverNodeCount: 3,
  serverRevision: 3,
  serverMaxNodes: 3,
});
const sync = clientNeedsSnapshot({ messageType: "cortex_sync", clientCount: 3 });
const mapped = cortexHitIndices(
  [{ id: "keep", i: 0 }, { id: "new", i: 1 }],
  [{ id: "new", i: 9 }],
  [9],
);
if (!reload || append || !sync) {
  throw new Error(JSON.stringify({ reload, append, sync }));
}
if (mapped.length !== 1 || mapped[0] !== 1) {
  throw new Error("hit mapping " + JSON.stringify(mapped));
}
console.log("ok");
""" % json.dumps(helper.as_uri())
        proc = subprocess.run(
            ["node", "--input-type=module", "-e", script],
            check=False,
            capture_output=True,
            text=True,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)
        self.assertIn("ok", proc.stdout)


class TestCurationFailClosed(unittest.TestCase):
    def test_curate_caps_when_vectors_are_shorter_than_nodes(self):
        store = CortexStore(max_nodes=2)
        docs = [
            _make_doc(f"short_{k}", f"short vec {k}", created_at=f"2026-12-28T13:00:0{k}Z")
            for k in range(5)
        ]
        nodes, vecs, texts = [], [], []
        for i, d in enumerate(docs):
            n, v, t = chunk_doc_to_node(d, index=i)
            nodes.append(n)
            vecs.append(v)
            texts.append(t)
        store._install({"nodes": nodes, "texts": texts, "demo": False}, vecs[:2], source="mongo")
        self.assertLessEqual(store.node_count, 2)
        self.assertEqual(len(store._vectors), store.node_count)
        self.assertEqual(len(store._texts), store.node_count)

        store._vectors = store._vectors[:1]
        store._texts = store._texts[:1]
        store._cortex["nodes"] = list(store._cortex.get("nodes") or []) + [
            dict(nodes[3], id="extra_a"),
            dict(nodes[4], id="extra_b"),
        ]
        result = store.curate()
        self.assertLessEqual(store.node_count, 2)
        self.assertLessEqual(result["node_count"], 2)
        self.assertEqual(len(store.public_cortex()["nodes"]), store.node_count)

    def test_watcher_loop_survives_curation_exception(self):
        store = CortexStore(max_nodes=3)
        w = MemoryWatcher(
            store,
            poll_sec=1,
            fetch_fn=lambda **kwargs: [],
            broadcast_fn=lambda ev: 1,
        )

        def boom():
            raise RuntimeError("curate boom")

        store.curate = boom  # type: ignore[method-assign]
        w.start()
        try:
            deadline = time.time() + 3.0
            while time.time() < deadline and "curate boom" not in (w.last_error or ""):
                time.sleep(0.05)
            self.assertGreaterEqual(w.polls, 1)
            self.assertTrue(w._thread is not None and w._thread.is_alive())
            self.assertIn("curate boom", w.last_error)
        finally:
            w.stop()


class TestHttpEndpointsRespectCap(unittest.TestCase):
    def test_health_and_cortex_report_capped_node_count(self):
        reset_boot_for_tests()
        reset_hub_for_tests()
        with mock.patch.dict(
            os.environ,
            {"MEMORY_VIZ_DEMO": "1", "MEMORY_VIZ_WATCHER": "0", "MEMORY_VIZ_MAX_CHUNKS": "6"},
            clear=False,
        ):
            store = reset_store_for_tests()
            store.load_demo(variants_per_seed=2)
            ensure_store_loaded()
            httpd = ThreadingHTTPServer(("127.0.0.1", 0), CortexHandler)
            port = httpd.server_address[1]
            t = threading.Thread(target=httpd.serve_forever, daemon=True)
            t.start()
            try:
                conn = HTTPConnection("127.0.0.1", port, timeout=5)
                conn.request("GET", "/api/health")
                h = json.loads(conn.getresponse().read())
                conn.close()
                self.assertTrue(h["ok"])
                self.assertEqual(h["node_count"], 6)
                self.assertEqual(h["max_nodes"], 6)

                conn = HTTPConnection("127.0.0.1", port, timeout=5)
                conn.request("GET", "/api/cortex")
                c = json.loads(conn.getresponse().read())
                conn.close()
                self.assertEqual(c["node_count"], 6)
                self.assertEqual(len(c["nodes"]), 6)
                self.assertEqual(c["max_nodes"], 6)
                self.assertTrue(all(n.get("repeat_count", 0) >= 1 for n in c["nodes"]))
            finally:
                httpd.shutdown()
                httpd.server_close()
                reset_boot_for_tests()


if __name__ == "__main__":
    unittest.main()
