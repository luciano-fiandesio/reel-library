"""Tests for the automatic Instagram sync. They never contact Instagram: pages are faked.

Run with:  python -m unittest discover tests
"""

import tempfile
import unittest
from pathlib import Path

from instamcp import db, ingest, library, sync


def media(code, kind="clips", user="someone", caption="hello", collections=()):
    return {"media": {"code": code, "product_type": kind, "user": {"username": user},
                      "caption": {"text": caption}, "saved_collection_ids": list(collections)}}


class FakeFeed:
    """Serves the given pages in order and records which cursors were asked for."""

    def __init__(self, *pages):
        self.pages = pages
        self.calls = []

    def __call__(self, cursor):
        i = 0 if cursor is None else int(cursor)
        self.calls.append(cursor)
        more = i + 1 < len(self.pages)
        return {"items": self.pages[i], "more_available": more, "next_max_id": str(i + 1) if more else None}


class SyncTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.conn = db.connect(Path(self.tmp.name) / "t.db")

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def add(self, code, kind="reel"):
        db.upsert_reel(self.conn, f"https://www.instagram.com/{kind}/{code}/")

    def test_adds_new_posts_newest_first_with_details(self):
        feed = FakeFeed([media("NEW1"), media("NEW2", kind="carousel_container", user="bob", caption="ciao")])
        out = sync.run_sync(self.conn, feed)
        self.assertEqual(out["new_ids"], ["NEW1", "NEW2"])
        rows = {r["id"]: r for r in self.conn.execute("SELECT * FROM reels")}
        self.assertEqual(rows["NEW1"]["media_kind"], "reel")
        self.assertEqual(rows["NEW2"]["media_kind"], "post")
        self.assertEqual(rows["NEW2"]["url"], "https://www.instagram.com/p/NEW2/")
        self.assertEqual((rows["NEW2"]["username"], rows["NEW2"]["caption"]), ("bob", "ciao"))
        self.assertGreater(rows["NEW1"]["saved_at"], rows["NEW2"]["saved_at"])  # feed order kept
        self.assertEqual(rows["NEW1"]["status"], "pending")

    def test_stops_once_caught_up(self):
        for i in range(12):
            self.add(f"OLD{i}")
        feed = FakeFeed([media("NEW1")] + [media(f"OLD{i}") for i in range(12)], [media("NEVER")])
        out = sync.run_sync(self.conn, feed, stop_after_known=10)
        self.assertEqual(out["new_ids"], ["NEW1"])
        self.assertEqual(feed.calls, [None])  # second page never requested

    def test_follows_pages_until_caught_up(self):
        for i in range(3):
            self.add(f"OLD{i}")
        feed = FakeFeed([media("A"), media("B")], [media("C"), media("OLD0"), media("OLD1"), media("OLD2")])
        out = sync.run_sync(self.conn, feed, stop_after_known=3)
        self.assertEqual(out["new_ids"], ["A", "B", "C"])
        self.assertEqual(feed.calls, [None, "1"])

    def test_page_cap(self):
        feed = FakeFeed(*[[media(f"P{i}")] for i in range(5)])
        out = sync.run_sync(self.conn, feed, max_pages=2)
        self.assertEqual(out["pages"], 2)
        self.assertEqual(out["new_ids"], ["P0", "P1"])

    def test_deleted_posts_are_skipped_by_sync_and_import(self):
        self.add("GONE")
        library.delete_reel(self.conn, "GONE")
        out = sync.run_sync(self.conn, FakeFeed([media("GONE"), media("NEW")]))
        self.assertEqual(out["new_ids"], ["NEW"])
        self.assertIsNone(db.upsert_reel(self.conn, "https://www.instagram.com/reel/GONE/"))
        # adding it back by hand is allowed
        self.assertEqual(ingest.add_url(self.conn, "https://www.instagram.com/reel/GONE/"), "GONE")

    def test_unknown_collection_gets_placeholder_then_rename_sticks(self):
        sync.run_sync(self.conn, FakeFeed([media("NEW", collections=["17900000123456"])]))
        name = db.collection_by_ig_id(self.conn, "17900000123456")
        self.assertTrue(name.startswith(sync.PLACEHOLDER))
        db.rename_collection(self.conn, name, "Paris")
        sync.run_sync(self.conn, FakeFeed([media("NEW2", collections=["17900000123456"])]))
        self.assertIn("Paris", db.reel_collections(self.conn, "NEW2"))

    def test_collection_name_learned_from_export_membership(self):
        self.add("KNOWN")
        db.add_to_collection(self.conn, "KNOWN", "Paris")  # as the export import would
        db.add_to_collection(self.conn, "KNOWN", "Food")
        self.add("KNOWN2")
        db.add_to_collection(self.conn, "KNOWN2", "Paris")
        feed = FakeFeed([media("NEW", collections=["111"]),
                         media("KNOWN", collections=["111"]),
                         media("KNOWN2", collections=["111"])])
        out = sync.run_sync(self.conn, feed)
        self.assertEqual(out["collections_named"], ["Paris"])
        self.assertEqual(db.collection_by_ig_id(self.conn, "111"), "Paris")
        self.assertEqual(db.reel_collections(self.conn, "NEW"), ["Paris"])  # placeholder merged away
        names = [r[0] for r in self.conn.execute("SELECT name FROM collections")]
        self.assertFalse(any(n.startswith(sync.PLACEHOLDER) for n in names))

    def test_ambiguous_collection_stays_unnamed(self):
        self.add("KNOWN")
        db.add_to_collection(self.conn, "KNOWN", "Paris")
        db.add_to_collection(self.conn, "KNOWN", "Food")
        out = sync.run_sync(self.conn, FakeFeed([media("KNOWN", collections=["111"])]))
        self.assertEqual(out["collections_named"], [])
        self.assertTrue(db.collection_by_ig_id(self.conn, "111").startswith(sync.PLACEHOLDER))

    def test_rename_onto_existing_collection_merges(self):
        self.add("A")
        self.add("B")
        db.add_to_collection(self.conn, "A", "paris trip")
        db.add_to_collection(self.conn, "B", "Paris")
        db.rename_collection(self.conn, "paris trip", "Paris")
        self.assertEqual(db.reel_collections(self.conn, "A"), ["Paris"])
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM collections").fetchone()[0], 1)

    def test_missing_login_is_a_login_error(self):
        with self.assertRaises(sync.LoginError):
            sync.InstagramClient("")


if __name__ == "__main__":
    unittest.main()
