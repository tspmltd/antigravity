# -*- coding: utf-8 -*-
"""P4: per-peer FeederIpcPublisher drop counters (D2.3 observe)."""
from __future__ import annotations

import errno
import importlib.util
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

# Load feeder_ipc directly — avoid antigravity package __init__ (dotenv etc.).
_FEEDER_IPC = (
    Path(__file__).resolve().parents[1]
    / "antigravity"
    / "quant_pipeline"
    / "feeder_ipc.py"
)
_spec = importlib.util.spec_from_file_location("feeder_ipc_p4", _FEEDER_IPC)
assert _spec and _spec.loader
_mod = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = _mod
_spec.loader.exec_module(_mod)
FeederIpcPublisher = _mod.FeederIpcPublisher
_peer_label = _mod._peer_label
pack_tick_frame = _mod.pack_tick_frame
unpack_tick_frame = _mod.unpack_tick_frame


class TestFeederIpcPerPeerDrops(unittest.TestCase):
    def test_peer_label(self) -> None:
        self.assertEqual(_peer_label("/tmp/agy_feeder_shadow.sock"), "agy_feeder_shadow")
        self.assertEqual(_peer_label("/tmp/agy_feeder_live.sock"), "agy_feeder_live")

    def test_pack_unpack_roundtrip(self) -> None:
        raw = pack_tick_frame(
            seq=7,
            wall_ms=1000,
            board_wall_ms=999,
            bb=1.0,
            ba=2.0,
            mid=1.5,
            bb_sz=0.1,
            ba_sz=0.2,
            bid_depth5=1.0,
            ask_depth5=2.0,
            micro_skew_bp=0.5,
            prints=[("BUY", 1.0, 0.01)],
        )
        fr = unpack_tick_frame(raw)
        self.assertEqual(fr.seq, 7)
        self.assertEqual(fr.prints[0][0], "BUY")

    def test_drops_by_peer_and_reason(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            peers = (
                os.path.join(td, "agy_feeder_shadow.sock"),
                os.path.join(td, "agy_feeder_dryrun.sock"),
                os.path.join(td, "agy_feeder_live.sock"),
            )
            pub = FeederIpcPublisher(peers=peers)
            try:
                # No listeners → ENOENT (or ECONNREFUSED) on each sendto
                ok = pub.publish_book(
                    wall_ms=1,
                    board_wall_ms=1,
                    bb=1.0,
                    ba=2.0,
                    mid=1.5,
                    bb_sz=0.1,
                    ba_sz=0.1,
                    bid_depth5=0.0,
                    ask_depth5=0.0,
                    micro_skew_bp=0.0,
                )
                self.assertEqual(ok, 0)
                self.assertEqual(pub.drops, 3)
                snap = pub.metrics_snapshot()
                self.assertEqual(snap["ipc_drops"], 3)
                by_peer = snap["ipc_drops_by_peer"]
                self.assertEqual(by_peer.get("agy_feeder_shadow"), 1)
                self.assertEqual(by_peer.get("agy_feeder_dryrun"), 1)
                self.assertEqual(by_peer.get("agy_feeder_live"), 1)
                reasons = snap["ipc_drops_by_reason"]
                self.assertGreaterEqual(
                    int(reasons.get("enoent", 0))
                    + int(reasons.get("econnrefused", 0))
                    + int(reasons.get("eagain", 0)),
                    3,
                )
            finally:
                pub.close()

    def test_eagain_reason_bucket(self) -> None:
        path = "/tmp/agy_feeder_shadow_p4_test.sock"
        pub = FeederIpcPublisher(peers=(path,))
        try:
            pub.close()
            sock = mock.Mock()
            sock.sendto.side_effect = OSError(
                errno.EAGAIN, "resource temporarily unavailable"
            )
            sock.close = mock.Mock()
            pub._sock = sock
            ok = pub.publish_book(
                wall_ms=1,
                board_wall_ms=1,
                bb=1.0,
                ba=2.0,
                mid=1.5,
                bb_sz=0.1,
                ba_sz=0.1,
                bid_depth5=0.0,
                ask_depth5=0.0,
                micro_skew_bp=0.0,
            )
            self.assertEqual(ok, 0)
            self.assertEqual(pub.drops_by_reason.get("eagain"), 1)
            self.assertEqual(pub.drops_by_peer.get("agy_feeder_shadow_p4_test"), 1)
        finally:
            pub.close()

    def test_partial_ok_increments_sent(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            good = os.path.join(td, "good.sock")
            bad = os.path.join(td, "missing.sock")
            # Bind a real datagram peer so one send succeeds
            import socket

            srv = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
            try:
                if os.path.exists(good):
                    os.unlink(good)
                srv.bind(good)
                pub = FeederIpcPublisher(peers=(good, bad))
                try:
                    ok = pub.publish_book(
                        wall_ms=1,
                        board_wall_ms=1,
                        bb=1.0,
                        ba=2.0,
                        mid=1.5,
                        bb_sz=0.1,
                        ba_sz=0.1,
                        bid_depth5=0.0,
                        ask_depth5=0.0,
                        micro_skew_bp=0.0,
                    )
                    self.assertEqual(ok, 1)
                    self.assertEqual(pub.sent, 1)
                    self.assertEqual(pub.drops, 1)
                    self.assertEqual(pub.drops_by_peer.get(_peer_label(bad)), 1)
                finally:
                    pub.close()
            finally:
                srv.close()
                if os.path.exists(good):
                    os.unlink(good)


if __name__ == "__main__":
    unittest.main()
