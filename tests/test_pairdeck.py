"""Regression tests for pairdeck. Run: python3 -m unittest discover -s tests"""

import os
import shutil
import tempfile
import threading
import unittest

import pairdeck
from pairdeck.core import PAGES, PAGE_SIZE


def _build(directory, fill_a=0x33, fill_b=0x55):
    os.makedirs(directory, exist_ok=True)
    a = bytes([fill_a]) * PAGE_SIZE
    b = bytes([fill_b]) * PAGE_SIZE
    p = bytes(x ^ y for x, y in zip(a, b))
    for name, fill in (("B.img", b), ("P.img", p)):
        fd = os.open(os.path.join(directory, name), os.O_RDWR | os.O_CREAT, 0o600)
        try:
            os.pwrite(fd, fill * PAGES, 0)
            os.fsync(fd)
        finally:
            os.close(fd)
    return a, b


class PairdeckTests(unittest.TestCase):
    def setUp(self):
        self.base = tempfile.mkdtemp()
        self.directory = os.path.join(self.base, "instrument")
        self.a0, self.b0 = _build(self.directory)

    def tearDown(self):
        shutil.rmtree(self.base)

    def test_identity_and_absolute_difference(self):
        deck = pairdeck.open(self.directory)
        a, b, diff = deck.read(0)
        self.assertEqual(a, self.a0)
        self.assertEqual(b, self.b0)
        self.assertEqual(diff, abs(self.a0[0] - self.b0[0]))
        deck.close()

    def test_invalid_arguments_leave_state_untouched(self):
        deck = pairdeck.open(self.directory)
        for bad in (-1, PAGES, "1", 1.5, True):
            with self.assertRaises(ValueError):
                deck.read(bad)
        for bad_lane in ("C", "", 1):
            with self.assertRaises(ValueError):
                deck.replace(0, bad_lane, self.b0)
        for bad_raw in (b"", b"x" * (PAGE_SIZE - 1), b"x" * (PAGE_SIZE + 1), 7):
            with self.assertRaises(ValueError):
                deck.replace(0, "A", bad_raw)
        a, b, _ = deck.read(0)
        self.assertEqual((a, b), (self.a0, self.b0))
        deck.close()

    def test_replace_preserves_other_lane_and_compact_folds(self):
        deck = pairdeck.open(self.directory)
        new_a = bytes([0x77]) * PAGE_SIZE
        deck.replace(3, "A", new_a)
        a, b, _ = deck.read(3)
        self.assertEqual(a, new_a)
        self.assertEqual(b, self.b0)
        # Disks untouched before compaction.
        with open(os.path.join(self.directory, "B.img"), "rb") as fh:
            fh.seek(3 * PAGE_SIZE)
            self.assertEqual(fh.read(PAGE_SIZE), self.b0)
        deck.compact()
        with open(os.path.join(self.directory, "B.img"), "rb") as fh:
            fh.seek(3 * PAGE_SIZE)
            b_disk = fh.read(PAGE_SIZE)
        with open(os.path.join(self.directory, "P.img"), "rb") as fh:
            fh.seek(3 * PAGE_SIZE)
            p_disk = fh.read(PAGE_SIZE)
        self.assertEqual(b_disk, self.b0)
        self.assertEqual(bytes(x ^ y for x, y in zip(b_disk, p_disk)), new_a)
        self.assertEqual(os.path.getsize(os.path.join(self.directory, "pairdeck.journal")), 0)
        deck.close()

        reopened = pairdeck.open(self.directory)
        a, b, _ = reopened.read(3)
        self.assertEqual((a, b), (new_a, self.b0))
        reopened.close()

    def test_half_write_callback_allows_concurrent_read_and_replace(self):
        events = []
        proceed = threading.Event()

        def on_half(filename, page):
            events.append((filename, page))
            if filename == "B.img":
                proceed.wait(10)

        deck = pairdeck.open(self.directory, on_half=on_half)
        deck.replace(7, "B", bytes([0x0F]) * PAGE_SIZE)
        folder = threading.Thread(target=deck.compact)
        folder.start()
        try:
            for _ in range(100):
                if events:
                    break
                threading.Event().wait(0.05)
            self.assertIn(("B.img", 7), events)

            a, b, diff = deck.read(7)
            self.assertEqual(a, self.a0)
            self.assertEqual(b, bytes([0x0F]) * PAGE_SIZE)
            self.assertEqual(diff, 36)

            deck.replace(7, "B", bytes([0x03]) * PAGE_SIZE)
            a, b, diff = deck.read(7)
            self.assertEqual(a, self.a0)
            self.assertEqual(b, bytes([0x03]) * PAGE_SIZE)
            self.assertEqual(diff, 48)
        finally:
            proceed.set()
            folder.join()
            deck.close()

        reopened = pairdeck.open(self.directory)
        a, b, diff = reopened.read(7)
        self.assertEqual(a, self.a0)
        self.assertEqual(b, bytes([0x03]) * PAGE_SIZE)
        self.assertEqual(diff, 48)
        reopened.close()

    def test_reopen_after_journaled_correction_without_compaction(self):
        deck = pairdeck.open(self.directory)
        deck.replace(11, "A", bytes([0x12]) * PAGE_SIZE)
        deck.close()
        reopened = pairdeck.open(self.directory)
        a, b, _ = reopened.read(11)
        self.assertEqual(a, bytes([0x12]) * PAGE_SIZE)
        self.assertEqual(b, self.b0)
        reopened.close()


if __name__ == "__main__":
    unittest.main()
