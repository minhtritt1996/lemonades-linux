#!/usr/bin/env python3
"""Persistent 4G/LTE data bearer manager for OnePlus 9R SDX55M via AF_QRTR + rmnet."""
import ipaddress
import os
import re
import signal
import socket
import struct
import subprocess
import sys
import time

AF_QRTR = getattr(socket, "AF_QRTR", 42)
DEFAULT_AID = "A0:00:00:00:87:10:02:FF:FF:FF:FF:89"
MODEM_APN = os.environ.get("MODEM_APN", "").strip()
MODEM_METRIC = int(os.environ.get("MODEM_METRIC", "700"))
MODEM_MUX_ID = int(os.environ.get("MODEM_MUX_ID", "1"))
MODEM_EP_IFACE = int(os.environ.get("MODEM_EP_IFACE", "4"))
RMNET_DEV = "rmnet_data0"
MHI_DEV = "mhi_hwip0"

stop_requested = False


def log(msg: str) -> None:
    print(f"[lemonades-4g-data] {msg}", flush=True)


def handle_sig(signum, _frame) -> None:
    global stop_requested
    log(f"received signal {signum}, shutting down...")
    stop_requested = True


signal.signal(signal.SIGTERM, handle_sig)
signal.signal(signal.SIGINT, handle_sig)


def run_cmd(cmd: list[str], timeout: int = 20, check: bool = False) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, check=check)


def sleep_check(seconds: float) -> bool:
    end = time.monotonic() + seconds
    while not stop_requested and time.monotonic() < end:
        time.sleep(min(0.5, end - time.monotonic()))
    return not stop_requested


def find_wds_port() -> int | None:
    try:
        out = run_cmd(["qrtr-lookup"], timeout=10).stdout
    except Exception:
        return None
    for line in out.splitlines():
        parts = line.split()
        if len(parts) >= 5 and parts[0] == "1" and parts[3] == "3":
            return int(parts[4])
    return None


def wait_for_modem_ready() -> int | None:
    while not stop_requested:
        port = find_wds_port()
        if port is not None and os.path.exists(f"/sys/class/net/{MHI_DEV}"):
            return port
        sleep_check(3)
    return None


def ensure_online_and_registered() -> bool:
    r = run_cmd(["qmicli", "-d", "qrtr://3", "--dms-set-operating-mode=online"], timeout=20)
    if r.returncode != 0:
        log(f"dms-set-operating-mode failed: {(r.stderr or r.stdout).strip()}")
        return False

    # Detect USIM AID dynamically from UIM card status
    aid = DEFAULT_AID
    uim = run_cmd(["qmicli", "-d", "qrtr://3", "--uim-get-card-status"], timeout=15)
    m = re.search(r"AID:\s*'([0-9A-Fa-f:]+)'", uim.stdout)
    if m:
        aid = m.group(1)

    prov = run_cmd(
        [
            "qmicli",
            "-d",
            "qrtr://3",
            f"--uim-change-provisioning-session=session-type=primary-gw-provisioning,activate=yes,slot=1,aid={aid}",
        ],
        timeout=20,
    )
    if prov.returncode != 0:
        err = (prov.stderr or prov.stdout).strip()
        if "NoEffect" not in err:
            log(f"uim-change-provisioning-session warning: {err}")

    for _ in range(20):
        if stop_requested:
            return False
        nas = run_cmd(["qmicli", "-d", "qrtr://3", "--nas-get-serving-system"], timeout=15)
        if "Registration state: 'registered'" in nas.stdout:
            log("LTE/3GPP registered")
            return True
        sleep_check(3)

    log("timed out waiting for LTE registration")
    return False


def setup_rmnet_and_wda() -> bool:
    run_cmd(["ip", "link", "set", MHI_DEV, "up"], check=True)
    run_cmd(["ip", "link", "del", RMNET_DEV], check=False)
    r = run_cmd(
        [
            "ip",
            "link",
            "add",
            RMNET_DEV,
            "link",
            MHI_DEV,
            "type",
            "rmnet",
            "mux_id",
            str(MODEM_MUX_ID),
            "ingress-deaggregation",
            "on",
            "ingress-mapv5-checksum",
            "on",
            "egress-mapv5-checksum",
            "on",
        ]
    )
    if r.returncode != 0:
        log(f"ip link add rmnet failed: {r.stderr.strip()}")
        return False
    run_cmd(["ip", "link", "set", RMNET_DEV, "up"], check=True)

    wda = run_cmd(
        [
            "qmicli",
            "-d",
            "qrtr://3",
            "--wda-set-data-format="
            f"link-layer-protocol=raw-ip,ul-protocol=qmapv5,dl-protocol=qmapv5,"
            f"dl-max-datagrams=32,dl-datagram-max-size=32768,"
            f"ul-max-datagrams=11,ul-datagram-max-size=8192,"
            f"ep-type=pcie,ep-iface-number={MODEM_EP_IFACE}",
        ],
        timeout=20,
    )
    if wda.returncode != 0:
        log(f"wda-set-data-format failed: {(wda.stderr or wda.stdout).strip()}")
        return False
    return True


def tlv(t: int, v: bytes) -> bytes:
    return struct.pack("<BH", t, len(v)) + v


def parse_tlvs(buf: bytes) -> dict[int, bytes]:
    res: dict[int, bytes] = {}
    i = 0
    while i + 3 <= len(buf):
        t, l = struct.unpack_from("<BH", buf, i)
        res[t] = buf[i + 3 : i + 3 + l]
        i += 3 + l
    return res


class QrtrWdsSession:
    def __init__(self, port: int):
        self.port = port
        self.sock = socket.socket(AF_QRTR, socket.SOCK_DGRAM)
        self.sock.settimeout(15.0)
        self.txn = 0
        self.pkt_handle: int | None = None

    def close(self) -> None:
        try:
            self.sock.close()
        except Exception:
            pass

    def req(self, msg_id: int, body: bytes = b"") -> dict[int, bytes]:
        self.txn = (self.txn + 1) & 0xFFFF or 1
        pkt = struct.pack("<BHHH", 0x00, self.txn, msg_id, len(body)) + body
        self.sock.sendto(pkt, (3, self.port))
        while True:
            data, _ = self.sock.recvfrom(4096)
            if len(data) < 7:
                continue
            _flags, r_txn, r_msg, r_len = struct.unpack_from("<BHHH", data, 0)
            if r_txn == self.txn and r_msg == msg_id:
                return parse_tlvs(data[7 : 7 + r_len])

    @staticmethod
    def result_ok(tlvs: dict[int, bytes]) -> tuple[bool, int]:
        r = tlvs.get(0x02, b"\x01\x00\x00\x00")
        status, err = struct.unpack("<HH", r[:4])
        return status == 0, err

    def bind_mux(self) -> bool:
        tlvs = self.req(
            0x00A2,
            tlv(0x10, struct.pack("<II", 3, MODEM_EP_IFACE))
            + tlv(0x11, struct.pack("<B", MODEM_MUX_ID)),
        )
        ok, err = self.result_ok(tlvs)
        if not ok:
            log(f"BIND_MUX_DATA_PORT failed: err={err}")
        return ok

    def start_network(self) -> bool:
        attempts: list[tuple[str, bytes]] = []
        if MODEM_APN:
            attempts.append((f"apn={MODEM_APN}", tlv(0x14, MODEM_APN.encode()) + tlv(0x19, b"\x04")))
        else:
            attempts.append(("profile=1", tlv(0x31, b"\x01") + tlv(0x19, b"\x04")))
            attempts.append(("apn=m-wap", tlv(0x14, b"m-wap") + tlv(0x19, b"\x04")))
            attempts.append(("apn=internet", tlv(0x14, b"internet") + tlv(0x19, b"\x04")))

        for label, body in attempts:
            tlvs = self.req(0x0020, body)
            ok, err = self.result_ok(tlvs)
            if ok:
                if 0x01 in tlvs and len(tlvs[0x01]) >= 4:
                    self.pkt_handle = struct.unpack("<I", tlvs[0x01][:4])[0]
                log(f"START_NETWORK({label}) OK handle={self.pkt_handle:#x}" if self.pkt_handle else f"START_NETWORK({label}) OK")
                return True
            log(f"START_NETWORK({label}) failed: err={err}")
        return False

    def stop_network(self) -> None:
        if self.pkt_handle is None:
            return
        try:
            self.req(0x0021, tlv(0x01, struct.pack("<I", self.pkt_handle)))
        except Exception:
            pass
        self.pkt_handle = None

    def get_current_settings(self) -> dict[str, str] | None:
        tlvs = self.req(0x002D, tlv(0x10, struct.pack("<I", 0xFFFF)))
        ok, err = self.result_ok(tlvs)
        if not ok:
            log(f"GET_CURRENT_SETTINGS failed: err={err}")
            return None
        info: dict[str, str] = {}
        for tag, key in [(0x1E, "ip"), (0x20, "gw"), (0x21, "mask"), (0x15, "dns1"), (0x16, "dns2")]:
            if tag in tlvs and len(tlvs[tag]) == 4:
                info[key] = str(ipaddress.IPv4Address(struct.unpack("<I", tlvs[tag])[0]))
        if 0x29 in tlvs and len(tlvs[0x29]) >= 4:
            info["mtu"] = str(struct.unpack("<I", tlvs[0x29][:4])[0])
        return info

    def is_connected(self) -> bool:
        tlvs = self.req(0x0022)
        ok, _ = self.result_ok(tlvs)
        if not ok or 0x01 not in tlvs or len(tlvs[0x01]) < 1:
            return False
        # QMI_WDS_CONNECTION_STATUS_CONNECTED == 2
        return tlvs[0x01][0] == 2


def apply_ip_config(info: dict[str, str]) -> str | None:
    ip = info.get("ip")
    mask = info.get("mask")
    gw = info.get("gw")
    mtu = info.get("mtu", "1500")
    if not ip or not mask:
        log(f"missing IP/mask in WDS settings: {info}")
        return None
    plen = ipaddress.IPv4Network(f"0.0.0.0/{mask}").prefixlen
    cidr = f"{ip}/{plen}"
    run_cmd(["ip", "link", "set", "dev", RMNET_DEV, "mtu", mtu], check=False)
    run_cmd(["ip", "addr", "replace", cidr, "dev", RMNET_DEV], check=True)
    if gw:
        run_cmd(
            ["ip", "route", "replace", "default", "via", gw, "dev", RMNET_DEV, "metric", str(MODEM_METRIC)],
            check=False,
        )
    log(
        f"4G UP on {RMNET_DEV}: ip={cidr} gw={gw} dns={info.get('dns1')},{info.get('dns2')} mtu={mtu} metric={MODEM_METRIC}"
    )
    return ip


def clear_ip_config() -> None:
    run_cmd(["ip", "route", "del", "default", "dev", RMNET_DEV], check=False)
    run_cmd(["ip", "addr", "flush", "dev", RMNET_DEV], check=False)


def has_ip(expected_ip: str) -> bool:
    r = run_cmd(["ip", "-4", "addr", "show", "dev", RMNET_DEV])
    return expected_ip in r.stdout


def wwan_enabled() -> bool:
    try:
        r = run_cmd(["nmcli", "-t", "-f", "WWAN", "radio"], timeout=5)
    except FileNotFoundError:
        return True
    if r.returncode != 0:
        return True
    return r.stdout.strip() == "enabled"


def main() -> int:
    while not stop_requested:
        if not wwan_enabled():
            log("WWAN disabled via NetworkManager, waiting...")
            clear_ip_config()
            while not stop_requested and not wwan_enabled():
                sleep_check(2)
            continue

        wds_port = wait_for_modem_ready()
        if wds_port is None or stop_requested:
            break

        if not ensure_online_and_registered() or not setup_rmnet_and_wda():
            sleep_check(10)
            continue

        sess = QrtrWdsSession(wds_port)
        stopped_by_wwan = False
        try:
            if not sess.bind_mux() or not sess.start_network():
                sleep_check(10)
                continue
            info = sess.get_current_settings()
            if not info:
                sleep_check(10)
                continue
            expected_ip = apply_ip_config(info)
            if not expected_ip:
                sleep_check(10)
                continue

            ticks = 0
            while sleep_check(3):
                if not wwan_enabled():
                    log("WWAN turned off via NetworkManager, stopping bearer...")
                    stopped_by_wwan = True
                    sess.stop_network()
                    clear_ip_config()
                    break
                ticks += 1
                if ticks % 10 == 0:
                    if not sess.is_connected():
                        log("WDS bearer disconnected, reconnecting...")
                        break
                    if not has_ip(expected_ip):
                        log("rmnet_data0 lost IP, reapplying...")
                        apply_ip_config(info)
        except Exception as exc:
            log(f"session error: {exc}")
        finally:
            if stop_requested:
                sess.stop_network()
                clear_ip_config()
            sess.close()

        if not stop_requested and not stopped_by_wwan:
            sleep_check(5)

    return 0


if __name__ == "__main__":
    sys.exit(main())
