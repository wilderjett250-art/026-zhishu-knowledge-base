"""Run with python test_import.py import_a.py (or import_b.py)."""
import importlib.util
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

DATA = [
    ["甲", "1", "收到"],
    ["甲", "1", "收到"],
    ["甲", "2", "收到"],
    ["乙", "1", "收到"],
]


class Cases(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "test.db"

    def write(self, name="run", data=None):
        return impl.ingest(self.path, name, DATA if data is None else data)

    def persisted(self):
        db = sqlite3.connect(self.path)
        try:
            return db.execute("select source,mid,body from messages order by source,mid").fetchall()
        finally:
            db.close()

    def test_duplicate(self):
        self.assertEqual(self.write()["inserted"], 3)
        self.assertEqual(self.write("next")["duplicates"], 4)

    def test_reopen(self):
        self.write()
        self.assertCountEqual(self.persisted(), [tuple(DATA[i]) for i in (0, 2, 3)])

    def test_retry(self):
        self.write()
        self.assertTrue(self.write()["replayed"])
        self.assertEqual(len(self.persisted()), 3)

    def test_conflict(self):
        self.write()
        with self.assertRaises(ValueError):
            self.write(data=[["乙", "3", "a"]])
        self.assertEqual(len(self.persisted()), 3)

    def test_invalid(self):
        with self.assertRaises(ValueError):
            self.write(data=[["甲", "", "正文"]])

    def test_rollback(self):
        self.write()
        with self.assertRaises(ValueError):
            self.write("failed", [["甲", "3", "新消息"], ["乙", "1", "改写"]])
        self.assertEqual(len(self.persisted()), 3)
        self.assertEqual(self.write("failed", [["甲", "3", "新消息"]])["inserted"], 1)

    def test_empty(self):
        self.assertEqual(self.write(data=[])["inserted"], 0)


if __name__ == "__main__":
    spec = importlib.util.spec_from_file_location("sample", sys.argv.pop(1))
    impl = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(impl)
    unittest.main(verbosity=2)
