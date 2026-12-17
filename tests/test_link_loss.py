#!/usr/bin/env python3
"""Trunk link-loss tests: what the reflector does when part of a link dies.

Each test asserts the CORRECT behaviour, so a failure means the bug exists.
The test_*_control_* cases exercise paths known to work; if one of those
fails, suspect the harness rather than the reflector.

Runs inside the `harness` container, because the reflector must be able to
dial the fake peers defined here:

    cd tests
    python3 generate_configs.py --topology linkloss
    docker compose -f docker-compose.linkloss.yml up -d --build --wait
    docker compose -f docker-compose.linkloss.yml run --rm --use-aliases harness -v
    docker compose -f docker-compose.linkloss.yml --profile harness down -v
"""

import os
import socket
import struct
import sys
import threading
import time
import types
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

# test_trunk.py imports paho for its MQTT tests. The harness image does not
# ship it and nothing here uses MQTT, so an empty stand-in is enough.
try:
    import paho.mqtt.client  # noqa: F401
except ImportError:
    for _name in ("paho", "paho.mqtt", "paho.mqtt.client"):
        sys.modules[_name] = types.ModuleType(_name)
    sys.modules["paho"].mqtt = sys.modules["paho.mqtt"]
    sys.modules["paho.mqtt"].client = sys.modules["paho.mqtt.client"]

import topology as T  # noqa: E402
from test_trunk import (  # noqa: E402
    ClientPeer, UDP_AUDIO, MSG_TRUNK_HELLO, MSG_TRUNK_HEARTBEAT,
    MSG_TRUNK_TALKER_START, MSG_TRUNK_TALKER_STOP,
    CLIENT_CALLSIGN, CLIENT_PASSWORD, CLIENT2_CALLSIGN, CLIENT2_PASSWORD,
    build_audio, build_heartbeat, build_talker_start, build_talker_stop,
    build_trunk_hello,
    get_status, recv_frame, send_frame, unpack_string, wait_for_reflector,
    wait_until,
)

REFLECTOR = T.service_name(T.LINKLOSS_NAME)
MSG_PEER_TG_INTEREST = 129
MSG_CLIENT_HEARTBEAT = 1

RX_TIMEOUT_S = 15          # HEARTBEAT_RX_CNT_RESET
INTEREST_REFRESH_S = 60    # TG_INTEREST_HEARTBEAT_MS
RELEASE_TIMEOUT_S = 30     # generous: twice the heartbeat timeout


def trunk_status(section: str) -> dict:
    return get_status(REFLECTOR, T.INTERNAL_HTTP_PORT)["trunks"][section]


def tg_for(section: str, suffix: str) -> int:
    return int(T.LINKLOSS_TRUNKS[section]["prefix"] + suffix)


class Link:
    """One authenticated trunk connection, in either direction."""

    def __init__(self, sock, section: str, send_hello_first: bool):
        self.sock = sock
        self.frames = []               # (monotonic time, type, payload)
        self.eof_at = None             # when the reflector closed on us
        self._hb_stop = threading.Event()
        self._tx_lock = threading.Lock()

        hello = build_trunk_hello(
            section, T.LINKLOSS_TRUNKS[section]["prefix"], 1000,
            T.linkloss_secret(section))
        sock.settimeout(10.0)
        if send_hello_first:
            send_frame(sock, hello)
        reply = recv_frame(sock)
        got = struct.unpack_from("!H", reply, 0)[0]
        if got != MSG_TRUNK_HELLO:
            raise AssertionError(f"{section}: expected hello, got type {got}")
        if not send_hello_first:
            send_frame(sock, hello)
        sock.settimeout(None)

        threading.Thread(target=self._reader, daemon=True).start()
        threading.Thread(target=self._heartbeat, daemon=True).start()

    @classmethod
    def dial(cls, section: str) -> "Link":
        """Open an inbound link (as seen by the reflector)."""
        sock = socket.create_connection((REFLECTOR, T.INTERNAL_TRUNK_PORT), 5)
        return cls(sock, section, send_hello_first=True)

    def send(self, payload: bytes):
        with self._tx_lock:
            send_frame(self.sock, payload)

    def count(self, msg_type: int, since: float) -> int:
        return sum(1 for t, typ, _ in list(self.frames)
                   if typ == msg_type and t >= since)

    def talker_times(self, msg_type: int, tg: int, since: float) -> list:
        """Arrival times of TalkerStart / TalkerStop frames for `tg`."""
        return [at for at, typ, data in list(self.frames)
                if typ == msg_type and at >= since
                and struct.unpack_from("!I", data, 2)[0] == tg]

    def interest_times(self, tg: int, since: float) -> list:
        """Arrival times of MsgPeerTgInterest frames that list `tg`."""
        times = []
        for at, typ, data in list(self.frames):
            if typ != MSG_PEER_TG_INTEREST or at < since:
                continue
            _peer_id, off = unpack_string(data, 2)
            n = struct.unpack_from("!H", data, off)[0]
            if tg in struct.unpack_from(f"!{n}I", data, off + 2):
                times.append(at)
        return times

    def go_silent(self):
        """Stop sending heartbeats but keep the socket open."""
        self._hb_stop.set()

    def close(self):
        self._hb_stop.set()
        try:
            self.sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        self.sock.close()

    def _reader(self):
        try:
            while True:
                data = recv_frame(self.sock)
                typ = struct.unpack_from("!H", data, 0)[0]
                self.frames.append((time.monotonic(), typ, data))
        except (OSError, ValueError):
            self.eof_at = time.monotonic()

    def _heartbeat(self):
        while not self._hb_stop.wait(3.0):
            try:
                self.send(build_heartbeat())
            except OSError:
                return


class Listener:
    """Accepts the reflector's outbound connections for one trunk section."""

    def __init__(self, section: str):
        self.section = section
        self.links = []
        self._srv = socket.create_server(
            ("0.0.0.0", T.LINKLOSS_TRUNKS[section]["port"]))
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self):
        while True:
            try:
                sock, _ = self._srv.accept()
            except OSError:
                return
            try:
                self.links.append(
                    Link(sock, self.section, send_hello_first=False))
            except (OSError, AssertionError) as e:
                sys.stderr.write(f"  {self.section}: handshake failed: {e}\n")
                sock.close()

    def refuse_reconnects(self):
        try:
            self._srv.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        self._srv.close()

    def shut_down(self):
        """Refuse reconnects, then drop every accepted connection."""
        self.refuse_reconnects()
        for link in self.links:
            link.close()

    def go_silent(self):
        """Refuse reconnects and stop heartbeats, keeping sockets open."""
        self.refuse_reconnects()
        for link in self.links:
            link.go_silent()


class Node(ClientPeer):
    """V2 client that keeps itself alive for longer tests."""

    def __init__(self, callsign: str, password: str):
        super().__init__()
        self._alive = threading.Event()
        self.connect(REFLECTOR, T.INTERNAL_CLIENT_PORT)
        self.authenticate(callsign, password)
        self.setup_udp()
        threading.Thread(target=self._keepalive, daemon=True).start()

    def _keepalive(self):
        while not self._alive.wait(4.0):
            try:
                send_frame(self.tcp, struct.pack("!H", MSG_CLIENT_HEARTBEAT))
                self._send_udp_heartbeat()
            except (OSError, AttributeError):
                return

    def close(self):
        self._alive.set()
        super().close()


class TestLinkLoss(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        wait_for_reflector(REFLECTOR, T.INTERNAL_HTTP_PORT)
        cls.listeners = {
            section: Listener(section)
            for section, trunk in T.LINKLOSS_TRUNKS.items() if trunk["port"]
        }
        for section, listener in cls.listeners.items():
            want = 2 if T.LINKLOSS_TRUNKS[section]["paired"] else 1
            wait_until(lambda: len(listener.links) >= want, timeout=90.0,
                       msg=f"reflector did not dial {section}")
            wait_until(lambda: trunk_status(section)["connected"],
                       msg=f"{section} not connected")

    def _node(self, callsign=CLIENT_CALLSIGN, password=CLIENT_PASSWORD):
        node = Node(callsign, password)
        self.addCleanup(node.close)
        return node

    def _dial(self, section: str) -> Link:
        link = Link.dial(section)
        self.addCleanup(link.close)
        wait_until(lambda: trunk_status(section)["connected"],
                   msg=f"{section} not connected")
        return link

    def _local_audio_passes(self, talker, listener, tg: int) -> bool:
        """True if `talker` can be heard by `listener` on `tg`."""
        talker.select_tg(tg)
        listener.select_tg(tg)
        time.sleep(0.5)
        listener.recv_udp_all(timeout=0.3)
        for _ in range(10):
            talker.send_udp_audio(b"\x5a" * 40)
            time.sleep(0.02)
        talker.send_udp_flush()
        heard = [t for t, _ in listener.recv_udp_all(timeout=1.0)
                 if t == UDP_AUDIO]
        return bool(heard)

    def _check_talker_released(self, section: str, link: Link, drop,
                               link_survives: bool = False):
        """Peer keys up on `link`, then `drop()`: the TG must be freed.

        link_survives: the trunk keeps another live connection after drop().
        """
        tg, free_tg = tg_for(section, "01"), tg_for(section, "02")
        talker = self._node()
        listener = self._node(CLIENT2_CALLSIGN, CLIENT2_PASSWORD)

        self.assertTrue(self._local_audio_passes(talker, listener, free_tg),
                        "precondition: local audio must work on a free TG")

        link.send(build_talker_start(tg, "PEER1"))
        for _ in range(5):
            link.send(build_audio(tg, b"\xa5" * 40))
        wait_until(lambda: str(tg) in trunk_status(section)["active_talkers"],
                   msg=f"TG {tg}: peer talker never became active")
        self.assertFalse(self._local_audio_passes(talker, listener, tg),
                         "precondition: the peer talker must hold the TG")

        drop()
        if not link_survives:
            wait_until(lambda: not trunk_status(section)["connected"],
                       timeout=RX_TIMEOUT_S + 15,
                       msg=f"{section} still connected after the drop")

        dropped_at = time.monotonic()
        while time.monotonic() - dropped_at < RELEASE_TIMEOUT_S:
            if not trunk_status(section)["active_talkers"]:
                break
            time.sleep(0.5)
        waited = time.monotonic() - dropped_at
        status = trunk_status(section)
        stuck = status["active_talkers"]
        self.assertEqual(status["connected"], link_survives,
                         "precondition: unexpected link state after the drop")
        can_talk = self._local_audio_passes(talker, listener, tg)
        self.assertTrue(
            not stuck and can_talk,
            f"{section}: {waited:.0f}s after the link dropped, "
            f"active_talkers={stuck}, local client can talk={can_talk}")

    # --- 1. Talker must be released when the link drops mid-over -----------

    def test_1a_control_inbound_drop_releases_talker(self):
        """Control: plain inbound link drops mid-over."""
        section = "TRUNK_CTL_IN"
        link = self._dial(section)
        self._check_talker_released(section, link, link.close)

    def test_1b_outbound_drop_releases_talker(self):
        """Plain outbound-only link drops mid-over."""
        section = "TRUNK_OUT"
        listener = self.listeners[section]
        self._check_talker_released(section, listener.links[-1],
                                    listener.shut_down)

    def test_1c_paired_outbound_drop_releases_talker(self):
        """Both outbound legs of a PAIRED link drop mid-over."""
        section = "TRUNK_PAIR_OUT"
        listener = self.listeners[section]
        self._check_talker_released(section, listener.links[-1],
                                    listener.shut_down)

    def test_1d_paired_inbound_drop_releases_talker(self):
        """The only inbound leg of a PAIRED link drops mid-over."""
        section = "TRUNK_PAIR_IN"
        link = self._dial(section)
        self._check_talker_released(section, link, link.close)

    def test_1e_silent_outbound_releases_talker(self):
        """Plain outbound-only peer goes silent mid-over."""
        section = "TRUNK_OUT_SILENT"
        listener = self.listeners[section]
        self._check_talker_released(section, listener.links[-1],
                                    listener.go_silent)

    def test_1f_paired_silent_outbound_releases_talker(self):
        """Both outbound peers of a PAIRED link go silent mid-over."""
        section = "TRUNK_PAIR_OUT_SILENT"
        listener = self.listeners[section]
        self._check_talker_released(section, listener.links[-1],
                                    listener.go_silent)

    def test_1g_paired_outbound_half_drop_releases_talker(self):
        """PAIRED: the talker's outbound leg drops, the other leg stays up."""
        section = "TRUNK_PAIR_OUT_HALF"
        listener = self.listeners[section]
        listener.refuse_reconnects()
        link = listener.links[0]
        self._check_talker_released(section, link, link.close,
                                    link_survives=True)

    def test_1h_paired_inbound_half_drop_releases_talker(self):
        """PAIRED: the talker's inbound leg drops, the other leg stays up."""
        section = "TRUNK_PAIR_IN_HALF"
        link = self._dial(section)
        self._dial(section)
        self._check_talker_released(section, link, link.close,
                                    link_survives=True)

    def test_1i_control_paired_other_leg_drop_keeps_talker(self):
        """Control: losing the leg the talker is NOT on must not cut them off."""
        section = "TRUNK_PAIR_CTL_HALF"
        tg = tg_for(section, "01")
        pair = self.listeners[section]
        pair.refuse_reconnects()
        talking, other = pair.links[:2]
        node = self._node()
        node.select_tg(tg)
        time.sleep(0.5)

        def over(seconds: float):
            for _ in range(int(seconds / 0.05)):
                talking.send(build_audio(tg, b"\xa5" * 40))
                time.sleep(0.05)

        talking.send(build_talker_start(tg, "PEER1"))
        over(0.5)
        other.close()
        over(2.0)
        node.recv_udp_all(timeout=0.2)     # discard everything up to here
        over(1.0)
        self.assertIn(str(tg), trunk_status(section)["active_talkers"])
        self.assertTrue(
            any(t == UDP_AUDIO for t, _ in node.recv_udp_all(timeout=0.5)),
            "the rest of the over was cut off")

    def test_1j_control_paired_talker_moved_leg_is_kept(self):
        """Control: an over that moved to the other leg survives the drop."""
        section = "TRUNK_PAIR_CTL_MOVED"
        tg = tg_for(section, "01")
        pair = self.listeners[section]
        pair.refuse_reconnects()
        old, new = pair.links[:2]
        old.send(build_talker_start(tg, "PEER1"))
        old.send(build_audio(tg, b"\xa5" * 40))
        wait_until(lambda: str(tg) in trunk_status(section)["active_talkers"],
                   msg=f"TG {tg}: peer talker never became active")
        new.send(build_audio(tg, b"\xa5" * 40))
        time.sleep(0.5)
        old.close()
        time.sleep(2.0)
        self.assertIn(str(tg), trunk_status(section)["active_talkers"])

    # --- 2. TG interest must keep flowing on the surviving connection ------

    def test_2_interest_refresh_survives_inbound_drop(self):
        """Inbound drops, outbound stays up: the 60 s refresh must go on."""
        section = "TRUNK_BOTH"
        tg = tg_for(section, "01")
        outbound = self.listeners[section].links[-1]
        inbound = self._dial(section)

        start = time.monotonic()
        node = self._node()
        node.monitor_tgs([tg])
        wait_until(lambda: outbound.interest_times(tg, start), timeout=10.0,
                   msg="interest was never advertised on outbound")
        # Control: let the initial edge-triggered sends settle, then require
        # a periodic refresh while both directions are up.
        time.sleep(3.0)
        settled = time.monotonic()
        wait_until(lambda: outbound.interest_times(tg, settled),
                   timeout=INTEREST_REFRESH_S + 10,
                   msg="precondition: no periodic refresh before the drop")

        inbound.close()
        wait_until(lambda: not trunk_status(section)["inbound_connected"],
                   msg="inbound still up after closing it")
        dropped = time.monotonic()
        node_hb = len(node.get_tcp_msgs(MSG_CLIENT_HEARTBEAT))
        time.sleep(2 * INTEREST_REFRESH_S + 10)

        # The outbound link and the monitoring node must both still be fine,
        # otherwise missing refreshes would prove nothing.
        self.assertTrue(trunk_status(section)["outbound_hello"])
        self.assertGreater(outbound.count(MSG_TRUNK_HEARTBEAT, dropped), 0)
        self.assertGreater(
            len(node.get_tcp_msgs(MSG_CLIENT_HEARTBEAT)), node_hb + 5,
            "precondition: the monitoring node lost its connection")

        refreshes = outbound.interest_times(tg, dropped)
        self.assertGreaterEqual(
            len(refreshes), 2,
            f"{len(refreshes)} interest refreshes in "
            f"{2 * INTEREST_REFRESH_S + 10}s after inbound dropped, "
            f"expected 2 (outbound still up)")

    # --- 3. A timed-out inbound must stop counting as connected ------------

    def _check_silent_inbound_dropped(self, section: str):
        link = self._dial(section)
        silent_from = time.monotonic()
        link.go_silent()
        # EOF on our side proves the reflector timed us out and closed.
        wait_until(lambda: link.eof_at is not None, timeout=RX_TIMEOUT_S + 15,
                   msg=f"{section}: reflector never timed out the silent peer")
        closed_after = link.eof_at - silent_from
        time.sleep(5.0)
        self.assertFalse(
            trunk_status(section)["connected"],
            f"{section}: reflector closed the socket after "
            f"{closed_after:.0f}s but 5s later still reports connected=true")

    def test_3a_control_silent_inbound_reported_down(self):
        """Control: plain inbound peer goes silent."""
        self._check_silent_inbound_dropped("TRUNK_CTL_SILENT")

    def test_3b_paired_silent_inbound_reported_down(self):
        """PAIRED inbound peer goes silent."""
        self._check_silent_inbound_dropped("TRUNK_PAIR_SILENT")

    # --- 4. A link drop mid-over must free the TG on the other trunks too --

    def _check_stop_relayed(self, tg: int, end_over, src_survives: bool,
                            src_section: str = "TRUNK_MESH_SRC"):
        """SRC talks on an owned TG that DST follows, then `end_over(src)`.

        The reflector relays the over to DST, so DST must also be told when
        it ends, or the TG stays blocked on DST's side of the mesh.
        A PAIRED SRC gets a second leg, which stays up throughout.
        """
        dst_section = "TRUNK_MESH_DST"
        src = self._dial(src_section)
        if T.LINKLOSS_TRUNKS[src_section]["paired"]:
            self._dial(src_section)
        dst = self._dial(dst_section)

        # A short over from DST records its interest in the TG, which is
        # what makes the reflector relay other peers' traffic on it to DST.
        dst.send(build_talker_start(tg, "PEER2"))
        dst.send(build_talker_stop(tg))
        wait_until(
            lambda: str(tg) not in trunk_status(dst_section)["active_talkers"],
            msg=f"TG {tg}: DST's own over never ended")
        time.sleep(0.5)

        started = time.monotonic()
        src.send(build_talker_start(tg, "PEER1"))
        for _ in range(5):
            src.send(build_audio(tg, b"\xa5" * 40))
        wait_until(
            lambda: dst.talker_times(MSG_TRUNK_TALKER_START, tg, started),
            msg=f"precondition: TG {tg} TalkerStart was not relayed to DST")

        ended = time.monotonic()
        end_over(src)
        wait_until(
            lambda: not trunk_status(src_section)["active_talkers"],
            timeout=RELEASE_TIMEOUT_S,
            msg=f"precondition: TG {tg} was not freed on the reflector")
        self.assertEqual(trunk_status(src_section)["connected"], src_survives,
                         "precondition: unexpected SRC link state")

        deadline = time.monotonic() + RELEASE_TIMEOUT_S
        while time.monotonic() < deadline:
            if dst.talker_times(MSG_TRUNK_TALKER_STOP, tg, ended):
                break
            time.sleep(0.5)
        # A heartbeat after the over ended proves DST could have received
        # the TalkerStop, so a missing one is not a dead link.
        wait_until(lambda: dst.count(MSG_TRUNK_HEARTBEAT, ended) > 0,
                   timeout=RX_TIMEOUT_S,
                   msg="precondition: the DST link is not receiving")
        self.assertIsNone(dst.eof_at, "precondition: the DST link went down")
        self.assertTrue(
            dst.talker_times(MSG_TRUNK_TALKER_STOP, tg, ended),
            f"TG {tg}: the reflector freed the TG but sent no TalkerStop to "
            f"{dst_section} within {RELEASE_TIMEOUT_S}s")

    def test_4a_control_talker_stop_is_relayed(self):
        """Control: the peer ends its over normally."""
        tg = int(T.LINKLOSS_LOCAL_PREFIX + "41")
        self._check_stop_relayed(
            tg, lambda src: src.send(build_talker_stop(tg)),
            src_survives=True)

    def test_4b_link_drop_relays_talker_stop(self):
        """The talking peer's link drops mid-over."""
        tg = int(T.LINKLOSS_LOCAL_PREFIX + "42")
        self._check_stop_relayed(tg, lambda src: src.close(),
                                 src_survives=False)

    def test_4c_paired_half_drop_relays_talker_stop(self):
        """PAIRED (twin pair): the twin carrying the over dies, the other
        twin's leg stays up."""
        tg = int(T.LINKLOSS_LOCAL_PREFIX + "43")
        self._check_stop_relayed(tg, lambda src: src.close(),
                                 src_survives=True,
                                 src_section="TRUNK_MESH_PAIR_SRC")


if __name__ == "__main__":
    unittest.main()
