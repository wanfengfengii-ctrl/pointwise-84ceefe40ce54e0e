"""pairdeck: crash-safe two-disk (B.img / P.img) page correction store.

Invariant of the two instrument disks::

    A[i] == B[i] XOR P[i]      (byte-wise, per page)

Confirmed corrections are durable in a CRC-protected journal before
``replace`` returns.  ``compact`` folds journaled corrections into the
instrument disks one page at a time; an intent record holding the full
target content of both disks makes each page rewrite atomic across
process crashes and supports the half-write ``on_half`` callback.
"""

from .core import Deck, PAGE_SIZE, PAGES, open

__all__ = ["Deck", "PAGE_SIZE", "PAGES", "open"]
