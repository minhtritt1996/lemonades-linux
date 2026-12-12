#!/usr/bin/env python3
"""Persistent 4G/LTE data bearer manager for OnePlus 9R SDX55M via pure AF_QRTR + rmnet."""
import ipaddress
import os
import signal
import socket
import struct
import subprocess
import sys
import time

AF_QRTR = getattr(socket, "AF_QRTR", 42)
DEFAULT_AID = bytes.fromhex("A0000000871002FFFFFFFF89")
MODEM_APN = os.environ.get("MODEM_APN", "").strip()
MODEM_METRIC = int(os.environ.get("MODEM_METRIC", "700"))
MODEM_MUX_ID = int(os.environ.get("MODEM_MUX_ID", "1"))
MODEM_EP_IFACE = int(os.environ.get("MODEM_EP_IFACE", "4"))
RMNET_DEV = "rmnet_data0"
MHI_DEV = "mhi_hwip0"

# QMI service IDs on QRTR node 3
SVC_WDS = 1
SVC_DMS = 2
SVC_NAS = 3
SVC_UIM = 11
SVC_WDA = 26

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


def result_ok(tlvs: dict[int, bytes]) -> tuple[bool, int]:
    r = tlvs.get(0x02, b"\x01\x00\x00\x00")
    status, err = struct.unpack("<HH", r[:4])
    return status == 0, err


class QrtrQmiClient:
    def __init__(self, port: int, timeout: float = 15.0):
        self.port = port
        self.sock = socket.socket(AF_QRTR, socket.SOCK_DGRAM)
        self.sock.settimeout(timeout)
        self.txn = 0

    def close(self) -> None:
        try:
            self.sock.close()
        except Exception:
            pass

    def __enter__(self):
        return self

    def __exit__(self, *_args) -> None:
        self.close()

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


def find_qrtr_ports() -> dict[int, int]:
    ports: dict[int, int] = {}
    try:
        out = run_cmd(["qrtr-lookup"], timeout=10).stdout
    except Exception:
        return ports
    for line in out.splitlines():
        parts = line.split()
        if len(parts) >= 5 and parts[0].isdigit() and parts[3] == "3":
            ports[int(parts[0])] = int(parts[4])
    return ports


def wait_for_modem_ready() -> dict[int, int] | None:
    needed = {SVC_WDS, SVC_DMS, SVC_NAS, SVC_UIM, SVC_WDA}
    while not stop_requested:
        ports = find_qrtr_ports()
        if needed.issubset(ports) and os.path.exists(f"/sys/class/net/{MHI_DEV}"):
            return ports
        sleep_check(3)
    return None


def dms_set_online(dms_port: int) -> bool:
    with QrtrQmiClient(dms_port) as c:
        cur = c.req(0x002D)
        mode = (
            cur[0x01][0]
            if result_ok(cur)[0] and 0x01 in cur and len(cur[0x01]) >= 1
            else None
        )
        if mode == 0:
            return True

        tlvs = c.req(0x002E, tlv(0x01, b"\x00"))
        ok, err = result_ok(tlvs)
        if ok:
            return True

        if err == 52:
            log(f"DMS SetOperatingMode(online) returned err=52 (DeviceNotReady, mode={mode}), waiting for modem/EFS sync...")
            return False

        log(f"DMS SetOperatingMode(online) failed: err={err} (mode={mode})")
        return False


def kick_modemmanager_if_needed() -> None:
    marker = "/run/lemonades-modem/.mm-kicked"
    if os.path.exists(marker):
        return
    try:
        active = run_cmd(["systemctl", "is-active", "ModemManager.service"], timeout=5)
        if active.stdout.strip() != "active":
            return
        lst = run_cmd(["mmcli", "-L"], timeout=5)
        if "No modems were found" in (lst.stdout + lst.stderr):
            log("ModemManager missed qrtr3/mhi_hwip0 at boot, restarting ModemManager...")
            run_cmd(["systemctl", "restart", "ModemManager.service"], timeout=25)
            sleep_check(5)
        open(marker, "w").close()
    except FileNotFoundError:
        pass
    except Exception as exc:
        log(f"ModemManager check skipped: {exc}")


def uim_get_slot1_aid(uim_port: int) -> bytes:
    with QrtrQmiClient(uim_port) as c:
        tlvs = c.req(0x002F)
        ok, _ = result_ok(tlvs)
        if not ok or 0x10 not in tlvs:
            return DEFAULT_AID
        buf = tlvs[0x10]
        if len(buf) < 5:
            return DEFAULT_AID
        # TLV 0x10: index_gw_pri(1), index_1x_pri(1), index_gw_sec(1), index_1x_sec(1), num_slots(1)
        off = 4
        num_slots = buf[off]
        off += 1
        if num_slots < 1 or off + 5 > len(buf):
            return DEFAULT_AID
        # Slot 1: card_state(1), upin_state(1), upin_retries(1), upuk_retries(1), error_code(1), num_apps(1)
        if off + 6 > len(buf):
            return DEFAULT_AID
        num_apps = buf[off + 5]
        off += 6
        for _ in range(num_apps):
            if off + 3 > len(buf):
                break
            app_type = buf[off]
            aid_len = buf[off + 2]
            off += 3
            if off + aid_len > len(buf):
                break
            aid = buf[off : off + aid_len]
            off += aid_len
            # USIM == 2
            if app_type == 2 and aid_len > 0:
                return aid
            # Skip remaining app fields if multiple apps exist
            if off + 9 <= len(buf):
                off += 9
    return DEFAULT_AID


def uim_activate_provisioning(uim_port: int, aid: bytes) -> None:
    with QrtrQmiClient(uim_port) as c:
        body = tlv(0x01, struct.pack("<BB", 0, 1)) + tlv(0x10, struct.pack("<BB", 1, len(aid)) + aid)
        tlvs = c.req(0x0038, body)
        ok, err = result_ok(tlvs)
        # err=26 is QMI_ERR_NO_EFFECT (already active)
        if not ok and err != 26:
            log(f"UIM ChangeProvisioningSession warning: err={err}")


def nas_is_registered(nas_port: int) -> bool:
    with QrtrQmiClient(nas_port) as c:
        tlvs = c.req(0x0024)
        ok, _ = result_ok(tlvs)
        if not ok or 0x01 not in tlvs or len(tlvs[0x01]) < 1:
            return False
        # registration_state == 1 (QMI_NAS_REGISTRATION_STATE_REGISTERED)
        return tlvs[0x01][0] == 1


def ensure_online_and_registered(ports: dict[int, int]) -> bool:
    if not dms_set_online(ports[SVC_DMS]):
        return False
    aid = uim_get_slot1_aid(ports[SVC_UIM])
    uim_activate_provisioning(ports[SVC_UIM], aid)

    for _ in range(20):
        if stop_requested:
            return False
        if nas_is_registered(ports[SVC_NAS]):
            log("LTE/3GPP registered")
            return True
        sleep_check(3)

    log("timed out waiting for LTE registration")
    return False


def wda_set_data_format(wda_port: int) -> bool:
    with QrtrQmiClient(wda_port) as c:
        body = (
            tlv(0x11, struct.pack("<I", 2))  # link-layer-protocol: RAW_IP (2)
            + tlv(0x12, struct.pack("<I", 9))  # ul-protocol: QMAPv5 (9)
            + tlv(0x13, struct.pack("<I", 9))  # dl-protocol: QMAPv5 (9)
            + tlv(0x15, struct.pack("<I", 32))  # dl-max-datagrams
            + tlv(0x16, struct.pack("<I", 32768))  # dl-datagram-max-size
            + tlv(0x17, struct.pack("<II", 3, MODEM_EP_IFACE))  # PCIe (3), ep_iface
            + tlv(0x1B, struct.pack("<I", 11))  # ul-max-datagrams
            + tlv(0x1C, struct.pack("<I", 8192))  # ul-datagram-max-size
        )
        tlvs = c.req(0x0020, body)
        ok, err = result_ok(tlvs)
        if not ok:
            log(f"WDA SetDataFormat failed: err={err}")
        return ok


def setup_rmnet_and_wda(wda_port: int) -> bool:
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
    return wda_set_data_format(wda_port)


class QrtrWdsSession(QrtrQmiClient):
    def __init__(self, port: int):
        super().__init__(port)
        self.pkt_handle: int | None = None

    def bind_mux(self) -> bool:
        tlvs = self.req(
            0x00A2,
            tlv(0x10, struct.pack("<II", 3, MODEM_EP_IFACE))
            + tlv(0x11, struct.pack("<B", MODEM_MUX_ID)),
        )
        ok, err = result_ok(tlvs)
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
            ok, err = result_ok(tlvs)
            if ok:
                if 0x01 in tlvs and len(tlvs[0x01]) >= 4:
                    self.pkt_handle = struct.unpack("<I", tlvs[0x01][:4])[0]
                log(
                    f"START_NETWORK({label}) OK handle={self.pkt_handle:#x}"
                    if self.pkt_handle
                    else f"START_NETWORK({label}) OK"
                )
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
        ok, err = result_ok(tlvs)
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
        ok, _ = result_ok(tlvs)
        if not ok or 0x01 not in tlvs or len(tlvs[0x01]) < 1:
            return False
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

        ports = wait_for_modem_ready()
        if ports is None or stop_requested:
            break

        try:
            if not ensure_online_and_registered(ports):
                sleep_check(5)
                continue
        except Exception as exc:
            log(f"modem init error: {exc}")
            sleep_check(5)
            continue

        kick_modemmanager_if_needed()

        try:
            if not setup_rmnet_and_wda(ports[SVC_WDA]):
                sleep_check(5)
                continue
        except Exception as exc:
            log(f"modem init error: {exc}")
            sleep_check(5)
            continue

        sess = QrtrWdsSession(ports[SVC_WDS])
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
