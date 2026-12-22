"""Regression: short topics count title/body hits once and preserve tie order."""
import sqlite3
import sys
import tempfile
import unittest
import zlib
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from ict_track2_mcp.lookup import Corpus


class ShortTopicTest(unittest.TestCase):
    def test_literal_titles_and_ordered_bodies(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "tiny.db"
            db = sqlite3.connect(path)
            db.executescript("""
                CREATE TABLE meta(k TEXT, v TEXT);
                CREATE TABLE docs(doc_idx INTEGER PRIMARY KEY, doc_id TEXT,
                    title TEXT, date TEXT, source TEXT, chunk_count INTEGER);
                CREATE TABLE chunks(id INTEGER PRIMARY KEY, cid TEXT,
                    doc_idx INTEGER, char_offset INTEGER, flags INTEGER, ztext BLOB);
            """)
            docs = [(1, "title", "AB\x00x", "2024", "甲", 2),
                    (2, "body", "other", "2025", "", 2),
                    (3, "unused", None, None, None, 1)]
            db.executemany("INSERT INTO docs VALUES(?,?,?,?,?,?)", docs)
            for rid, did, s in [(1, 2, "AB\x00x"), (2, 1, "AB\x00x"),
                                (3, 2, "AB\x00x"), (4, 1, ""), (5, 3, "z")]:
                db.execute("INSERT INTO chunks VALUES(?,?,?,?,?,?)",
                           (rid, str(rid), did, 0, 0, zlib.compress(s.encode())))
            db.commit()
            db.close()
            c = Corpus(str(path))
            try:
                for q in ("AB", "\x00x"):
                    result = c.sources(q)
                    self.assertEqual(result["matched_chunks"], 4)
                    self.assertEqual(result["matched_docs"], 2)
                    self.assertEqual([x["doc_id"] for x in result["documents"]],
                                     ["title", "body"])
                    self.assertEqual(result["by_year"], {"2024": 2, "2025": 2})
                self.assertEqual(c.sources("ab")["matched_chunks"], 0)
                self.assertEqual(c.sources("z")["matched_docs"], 1)
            finally:
                c.close()


if __name__ == "__main__":
    unittest.main()
