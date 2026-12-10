"""Implementation of the pairdeck deck.

On-disk layout inside the original instrument directory
-----------------------------------------------

* ``B.img`` / ``P.img`` -- the two fixed instrument disks, each
  ``PAGES * PAGE_SIZE`` bytes.  They are never enlarged or shrunk; the
  direct-reading identity ``A == B XOR P`` is preserved by every fold.
* ``pairdeck.journal`` -- write-ahead log of confirmed corrections plus
  page-rewrite intent/done markers.  All frames carry a CRC32, so a torn
  tail caused by a hard stop is simply truncated away on reopen.

Frame layout (all integers little-endian)::

    magic(4) = b"PDRK"  version(1)  type(1)  length(2)  body(length)  crc32(4)

Frame types and bodies:

* ``CORR``  (1): page(4) lane(1=A,2=B) seq(8) raw(PAGE_SIZE)
* ``INTENT``(2): page(4) seq(8) targetB(PAGE_SIZE) targetP(PAGE_SIZE)
* ``DONE``  (3): page(4) seq(8)

A correction is confirmed as soon as its ``CORR`` frame is persisted
(fsync).  An ``INTENT`` frame declares the exact full-page contents the
next fold of that page is heading for; if the process dies mid rewrite,
reopen re-applies the whole target pages, so an unacknowledged last
correction is either fully present or fully absent, never torn.
"""

import os
import struct
import threading
import zlib

PAGE_SIZE = 4096
PAGES = 1024

_DISK_BYTES = PAGES * PAGE_SIZE
_DISK_B = "B.img"
_DISK_P = "P.img"
_JOURNAL = "pairdeck.journal"
_JOURNAL_TMP = "pairdeck.journal.tmp"

_MAGIC = b"PDRK"
_VERSION = 1
_F_CORR = 1
_F_INTENT = 2
_F_DONE = 3
_LANE_A = 1
_LANE_B = 2
_HEADER = struct.Struct("<4sBBH")
_CRC = struct.Struct("<I")
_CORR_BODY = struct.Struct("<IBQ")          # page, lane, seq
_INTENT_HEAD = struct.Struct("<IQ")         # page, seq
_DONE_BODY = struct.Struct("<IQ")           # page, seq
_HALF = PAGE_SIZE // 2


def _xor(left, right):
    """Byte-wise XOR of two equal-length page buffers."""
    return bytes(a ^ b for a, b in zip(left, right))


def _pwrite_all(fd, data, offset):
    """Write every byte of ``data`` starting at ``offset`` (loop on short writes)."""
    view = memoryview(data)
    done = 0
    total = len(view)
    while done < total:
        written = os.pwrite(fd, view[done:], offset + done)
        if written <= 0:
            raise OSError("short pwrite to instrument disk")
        done += written


def _fsync_dir(path):
    """fsync a directory so a rename/create within it is durable."""
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _encode(frame_type, body):
    head = _HEADER.pack(_MAGIC, _VERSION, frame_type, len(body))
    crc = zlib.crc32(head + body) & 0xFFFFFFFF
    return head + body + _CRC.pack(crc)


def _corr_frame(page, lane, seq, raw):
    return _encode(_F_CORR, _CORR_BODY.pack(page, lane, seq) + bytes(raw))


def _intent_frame(page, seq, target_b, target_p):
    return _encode(
        _F_INTENT,
        _INTENT_HEAD.pack(page, seq)
        + bytes(target_b)
        + bytes(target_p),
    )


def _done_frame(page, seq):
    return _encode(_F_DONE, _DONE_BODY.pack(page, seq))


def open(directory, on_half=None):
    """Open (or reopen) an instrument directory and return a :class:`Deck`.

    On reopen, every previously confirmed correction is preserved:
    dangling page rewrites are rolled forward from their intent records
    and the journal is reconciled with the instrument disks.
    """
    return Deck(directory, on_half=on_half)


class Deck:
    """A shared deck usable serially by collection, compaction and review threads."""

    def __init__(self, directory, on_half=None):
        self._dir = os.path.abspath(directory)
        if on_half is not None and not callable(on_half):
            raise ValueError("on_half must be callable or None")
        self._on_half = on_half

        path_b = os.path.join(self._dir, _DISK_B)
        path_p = os.path.join(self._dir, _DISK_P)
        self._fd_b = os.open(path_b, os.O_RDWR)
        self._fd_p = os.open(path_p, os.O_RDWR)
        if os.fstat(self._fd_b).st_size != _DISK_BYTES:
            raise ValueError("B.img must be exactly %d bytes" % _DISK_BYTES)
        if os.fstat(self._fd_p).st_size != _DISK_BYTES:
            raise ValueError("P.img must be exactly %d bytes" % _DISK_BYTES)

        # One logical lock guards in-memory state and journal metadata.
        # It is never held while user code (on_half) runs, so other
        # threads can read and confirm same-page corrections meanwhile.
        self._lock = threading.Lock()
        # Folds are serialized, but the guard is distinct from the data
        # lock: readers/replacers never need to wait for a whole fold.
        self._compact_guard = threading.Lock()
        self._seq = 0
        # page -> {lane_id: (seq, raw)}
        self._corr = {}
        # page -> (seq, target_b, target_p)
        self._intents = {}

        journal_path = os.path.join(self._dir, _JOURNAL)
        fresh = not os.path.exists(journal_path)
        self._fdj = os.open(
            journal_path,
            os.O_RDWR | os.O_CREAT | os.O_APPEND,
            0o600,
        )
        if fresh:
            os.fsync(self._fdj)
            _fsync_dir(self._dir)
        self._recover()

    # ------------------------------------------------------------------
    # public API
    # ------------------------------------------------------------------
    def close(self):
        """Close the deck and its files."""
        with self._lock:
            if self._closed:
                return
            fdj, fdb, fdp = self._fdj, self._fd_b, self._fd_p
            self._fdj = self._fd_b = self._fd_p = -1
        # Close outside the lock so a blocked syscall cannot hold it.
        for fd in (fdj, fdb, fdp):
            os.close(fd)

    @property
    def _closed(self):
        return getattr(self, "_fd_b", -1) == -1

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()
        return False

    def read(self, i):
        """Return ``(a_raw, b_raw, max_abs_diff)`` for page ``i``.

        The two raw pages are the current logical (post-correction,
        pre- or post-compaction alike) contents.  The difference is the
        maximum absolute unsigned-byte difference at matching positions.
        """
        self._check_page(i)
        with self._lock:
            intent = self._intents.get(i)
            if intent is None:
                b_page = os.pread(self._fd_b, PAGE_SIZE, i * PAGE_SIZE)
                p_page = os.pread(self._fd_p, PAGE_SIZE, i * PAGE_SIZE)
                if len(b_page) != PAGE_SIZE or len(p_page) != PAGE_SIZE:
                    raise OSError("short read from instrument disk")
                iseq = None
            else:
                # A fold of this page is in flight (possibly paused in
                # on_half): the disks may be half written, so the only
                # coherent base is the persisted intent target.  The
                # target already contains every correction with a seq
                # up to and including iseq.
                iseq, b_page, p_page = intent

            all_lanes = self._corr.get(i)
            if iseq is None:
                lanes = all_lanes
            elif all_lanes:
                # Only corrections confirmed after the fold snapshot can
                # still change the logical page on top of the target.
                lanes = {
                    lane: item for lane, item in all_lanes.items() if item[0] > iseq
                }
            else:
                lanes = None

            if lanes:
                b_page = bytearray(b_page)
                a_page = bytearray(_xor(b_page, p_page))
                # Apply lane corrections on top of the (possibly
                # half-written) base, then re-derive P so the identity
                # A == B XOR P always holds for logical reads.
                if _LANE_A in lanes:
                    a_page = bytearray(lanes[_LANE_A][1])
                if _LANE_B in lanes:
                    b_page = bytearray(lanes[_LANE_B][1])
                p_page = _xor(a_page, b_page)
            else:
                a_page = _xor(b_page, p_page)

            b_page = bytes(b_page)
            p_page = bytes(p_page)
            a_page = bytes(a_page)
            diff = max(abs(x - y) for x, y in zip(a_page, b_page))
            return a_page, b_page, diff

    def replace(self, i, lane, raw):
        """Correct one lane of page ``i`` with one page of bytes.

        The other lane is preserved byte for byte.  The correction is
        durable (journaled and fsynced) before this method returns.
        Raises ``ValueError`` for an invalid page, lane or raw length;
        in that case no existing reading changes.
        """
        self._check_page(i)
        if not isinstance(raw, (bytes, bytearray)) or len(raw) != PAGE_SIZE:
            raise ValueError("raw must be exactly %d bytes" % PAGE_SIZE)
        if lane == "A":
            lane_id = _LANE_A
        elif lane == "B":
            lane_id = _LANE_B
        else:
            raise ValueError("lane must be 'A' or 'B'")
        raw = bytes(raw)
        with self._lock:
            self._seq += 1
            seq = self._seq
            self._append(_corr_frame(i, lane_id, seq, raw))
            os.fsync(self._fdj)
            self._corr.setdefault(i, {})[lane_id] = (seq, raw)

    def compact(self):
        """Fold confirmed corrections into the two instrument disks.

        Pages are processed one at a time.  When a page actually needs a
        disk rewrite and ``on_half`` was supplied, it is invoked with
        ``(disk_filename, page_number)`` after the first 2048 bytes of
        each affected disk page are persisted and before the second
        halves are written.  After a successful compaction the current
        values of every page are directly readable from the two
        instrument disks alone (no journal required).
        """
        # Only one fold at a time; replace/read still take the inner
        # lock and are therefore available while on_half is paused.
        with self._compact_guard:
            while True:
                with self._lock:
                    if not self._corr:
                        break
                    page = next(iter(sorted(self._corr)))
                    lanes = self._corr[page]
                    # Snapshot every correction that exists right now.
                    snap = {lane: item for lane, item in lanes.items()}
                self._compact_page(page, snap)
            self._reclaim()

    # ------------------------------------------------------------------
    # internals
    # ------------------------------------------------------------------
    def _compact_page(self, page, snap):
        with self._lock:
            intent = self._intents.get(page)
            if intent is None:
                b_base = os.pread(self._fd_b, PAGE_SIZE, page * PAGE_SIZE)
                p_base = os.pread(self._fd_p, PAGE_SIZE, page * PAGE_SIZE)
            else:
                _, b_base, p_base = intent
            a_base = _xor(b_base, p_base)

            a_target = a_base
            b_target = b_base
            if _LANE_A in snap:
                a_target = snap[_LANE_A][1]
            if _LANE_B in snap:
                b_target = snap[_LANE_B][1]
            p_target = _xor(a_target, b_target)

            if b_target == b_base and p_target == p_base:
                # Nothing physical to do; the snapshot corrections are
                # already reflected (e.g. an identical replacement).
                self._discard_folded(page, max(s[0] for s in snap.values()))
                return

            self._seq += 1
            iseq = self._seq
            self._append(_intent_frame(page, iseq, b_target, p_target))
            os.fsync(self._fdj)
            self._intents[page] = (iseq, b_target, p_target)

        offset = page * PAGE_SIZE
        changed_b = b_target != b_base
        changed_p = p_target != p_base

        if changed_b:
            _pwrite_all(self._fd_b, b_target[:_HALF], offset)
            os.fsync(self._fd_b)
        if changed_p:
            _pwrite_all(self._fd_p, p_target[:_HALF], offset)
            os.fsync(self._fd_p)

        # Both first halves are durable, neither second half written:
        # the exact point on_half is contracted for.  The deck lock is
        # not held, so other threads may read this page and confirm a
        # same-page correction while the callback is paused.
        if self._on_half is not None:
            if changed_b:
                self._on_half(_DISK_B, page)
            if changed_p:
                self._on_half(_DISK_P, page)

        if changed_p:
            _pwrite_all(self._fd_p, p_target[_HALF:], offset + _HALF)
            os.fsync(self._fd_p)
        if changed_b:
            _pwrite_all(self._fd_b, b_target[_HALF:], offset + _HALF)
            os.fsync(self._fd_b)

        with self._lock:
            self._append(_done_frame(page, iseq))
            os.fsync(self._fdj)
            self._intents.pop(page, None)
            folded_seq = max(s[0] for s in snap.values())
            self._discard_folded(page, folded_seq)

    def _discard_folded(self, page, folded_seq):
        """Drop corrections of ``page`` whose seq is at most ``folded_seq``.

        Caller holds the deck lock.  A correction arriving after the
        snapshot (larger seq) survives for the next fold.
        """
        lanes = self._corr.get(page)
        if not lanes:
            self._corr.pop(page, None)
            return
        kept = {
            lane: item for lane, item in lanes.items() if item[0] > folded_seq
        }
        if kept:
            self._corr[page] = kept
        else:
            self._corr.pop(page, None)

    def _append(self, frame):
        """Append one frame to the journal (O_APPEND). Caller holds the lock."""
        view = memoryview(frame)
        total = len(view)
        done = 0
        while done < total:
            written = os.write(self._fdj, view[done:])
            if written <= 0:
                raise OSError("short journal write")
            done += written

    def _reclaim(self):
        """Rewrite the journal keeping only still-unfolded corrections."""
        with self._lock:
            if not self._corr and os.fstat(self._fdj).st_size == 0:
                return
            if not self._corr:
                frames = []
            else:
                frames = []
                for page in sorted(self._corr):
                    for lane_id, (seq, raw) in sorted(
                        self._corr[page].items()
                    ):
                        frames.append(_corr_frame(page, lane_id, seq, raw))
            tmp_path = os.path.join(self._dir, _JOURNAL_TMP)
            fd_tmp = os.open(tmp_path, os.O_RDWR | os.O_CREAT | os.O_TRUNC, 0o600)
            try:
                for frame in frames:
                    view = memoryview(frame)
                    done = 0
                    while done < len(view):
                        written = os.write(fd_tmp, view[done:])
                        if written <= 0:
                            raise OSError("short journal rewrite")
                        done += written
                os.fsync(fd_tmp)
            finally:
                os.close(fd_tmp)
            os.close(self._fdj)
            os.replace(tmp_path, os.path.join(self._dir, _JOURNAL))
            _fsync_dir(self._dir)
            self._fdj = os.open(
                os.path.join(self._dir, _JOURNAL),
                os.O_RDWR | os.O_CREAT | os.O_APPEND,
                0o600,
            )

    # ------------------------------------------------------------------
    # recovery
    # ------------------------------------------------------------------
    def _recover(self):
        """Reconcile journal and disks after open; restore in-memory state."""
        size = os.fstat(self._fdj).st_size
        data = os.pread(self._fdj, size, 0) if size else b""
        pos = 0
        corr = {}          # page -> lane -> (seq, raw)
        intents = {}       # page -> (seq, b, p)
        max_seq = 0

        while pos < len(data):
            if len(data) - pos < _HEADER.size + _CRC.size:
                break  # torn tail
            magic, version, ftype, length = _HEADER.unpack_from(data, pos)
            if magic != _MAGIC or version != _VERSION:
                break  # unrecognised/torn frame: stop, tail is discarded
            end = pos + _HEADER.size + length + _CRC.size
            if end > len(data):
                break
            body = data[pos + _HEADER.size : pos + _HEADER.size + length]
            (stored_crc,) = _CRC.unpack_from(data, end - _CRC.size)
            if stored_crc != (
                zlib.crc32(data[pos : pos + _HEADER.size + length]) & 0xFFFFFFFF
            ):
                break  # torn frame: discard it and everything after
            pos = end

            if ftype == _F_CORR and length >= _CORR_BODY.size:
                page, lane_id, seq = _CORR_BODY.unpack_from(body, 0)
                raw = body[_CORR_BODY.size :]
                if page >= PAGES or len(raw) != PAGE_SIZE:
                    break
                max_seq = max(max_seq, seq)
                corr.setdefault(page, {})[lane_id] = (seq, raw)

            elif ftype == _F_INTENT and length == _INTENT_HEAD.size + 2 * PAGE_SIZE:
                page, seq = _INTENT_HEAD.unpack_from(body, 0)
                if page >= PAGES:
                    break
                target_b = body[_INTENT_HEAD.size : _INTENT_HEAD.size + PAGE_SIZE]
                target_p = body[
                    _INTENT_HEAD.size + PAGE_SIZE : _INTENT_HEAD.size + 2 * PAGE_SIZE
                ]
                max_seq = max(max_seq, seq)
                intents[page] = (seq, target_b, target_p)

            elif ftype == _F_DONE and length == _DONE_BODY.size:
                page, seq = _DONE_BODY.unpack_from(body, 0)
                if page >= PAGES:
                    break
                max_seq = max(max_seq, seq)
                # A completed fold: its target is already on the disks,
                # so every correction up to this seq for that page is
                # reflected and any dangling intent is obsolete.
                intents.pop(page, None)
                lanes = corr.get(page)
                if lanes:
                    kept = {
                        lane: item for lane, item in lanes.items() if item[0] > seq
                    }
                    if kept:
                        corr[page] = kept
                    else:
                        corr.pop(page, None)
            else:
                break  # unknown frame type: treat tail as unusable

        # Roll forward every fold that was in flight when the process
        # died.  Re-applying the whole target page makes the rewrite
        # all-or-nothing at page granularity.
        for page, (iseq, target_b, target_p) in intents.items():
            offset = page * PAGE_SIZE
            b_now = os.pread(self._fd_b, PAGE_SIZE, offset)
            p_now = os.pread(self._fd_p, PAGE_SIZE, offset)
            if b_now != target_b:
                _pwrite_all(self._fd_b, target_b, offset)
                os.fsync(self._fd_b)
            if p_now != target_p:
                _pwrite_all(self._fd_p, target_p, offset)
                os.fsync(self._fd_p)
            lanes = corr.get(page)
            if lanes:
                kept = {
                    lane: item for lane, item in lanes.items() if item[0] > iseq
                }
                if kept:
                    corr[page] = kept
                else:
                    corr.pop(page, None)

        self._seq = max_seq
        self._corr = corr
        self._intents = {}

        if size:
            # Drop torn tail and consumed frames; keep live corrections.
            self._reclaim()

    # ------------------------------------------------------------------
    def _check_page(self, i):
        if not isinstance(i, int) or isinstance(i, bool) or not (0 <= i < PAGES):
            raise ValueError("page number must be in [0, %d)" % PAGES)
