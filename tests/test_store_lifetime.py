import sqlite3
import tempfile
import unittest
from pathlib import Path

from storage.store import Store


class StoreLifetime(unittest.TestCase):
    def test_exception_closes_connection_and_close_is_idempotent(self):
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaisesRegex(ValueError, "abort"):
                with Store(str(Path(directory) / "store.db")) as store:
                    store.conn.execute("SELECT 1")
                    raise ValueError("abort")
            store.close()
            with self.assertRaises(sqlite3.ProgrammingError):
                store.conn.execute("SELECT 1")
