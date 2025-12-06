#!/usr/bin/env python3
import argparse
import csv
import time
import subprocess
from collections import defaultdict

from scapy.all import sniff, IP, UDP, Raw

RTP_CLOCK_RATE = 90000.0  # default for H.264


def parse_args():
    p = argparse.ArgumentParser()
    p.add_argument("--iface", required=True, help="Interface to capture on (e.g., s1-eth1)")
    p.add_argument("--tcdev", required=True, help="Device to read tc stats from (e.g., s1-eth1)")
    p.add_argument("--out", required=True, help="Output CSV file")
    p.add_argument("--qlimit", type=int, required=True,
                   help="Queue size in packets (same as fq_codel limit)")
    return p.parse_args()


# ---------- Queue state (Q0, Q1) from `tc` ----------

def get_queue_states(tcdev, qlimit_pkts):
    """
    Parse `tc -s class show dev <tcdev>` to get backlog (pkts) for:
      1:10 -> Q0
      1:20 -> Q1
    Map backlog to congestion state 0–3 based on percentage of qlimit_pkts:
      0: empty or < 50%
      1: [50%, 75%)
      2: [75%, 100%)
      3: >= 100% (full)
    """
    try:
        out = subprocess.check_output(
            ["tc", "-s", "class", "show", "dev", tcdev],
            stderr=subprocess.DEVNULL,
            text=True,
        )
    except Exception:
        return 0, 0

    backlog_10 = 0
    backlog_20 = 0
    current_class = None

    for line in out.splitlines():
        line = line.strip()
        if "htb 1:10 " in line:
            current_class = "1:10"
        elif "htb 1:20 " in line:
            current_class = "1:20"
        elif "backlog" in line and current_class in ("1:10", "1:20"):
            # example: "backlog  12p  8000b ..."
            parts = line.split()
            if "backlog" in parts:
                idx = parts.index("backlog")
                if idx + 1 < len(parts) and parts[idx + 1].endswith("p"):
                    try:
                        pkts_str = parts[idx + 1][:-1]  # "12p" -> "12"
                        pkts = int(pkts_str)
                    except ValueError:
                        pkts = 0
                    if current_class == "1:10":
                        backlog_10 = pkts
                    else:
                        backlog_20 = pkts

    def backlog_to_state(pkts):
        if qlimit_pkts <= 0:
            return 0
        ratio = float(pkts) / float(qlimit_pkts)
        if pkts == 0 or ratio < 0.5:
            return 0
        elif ratio < 0.75:
            return 1
        elif ratio < 1.0:
            return 2
        else:
            return 3

    return backlog_to_state(backlog_10), backlog_to_state(backlog_20)


# ---------- RTP helpers ----------

def parse_rtp(payload_bytes):
    """
    Tiny RTP parser:
      returns (marker_bit, timestamp)
    Assumes no CSRCs and standard 12-byte RTP header.
    """
    if len(payload_bytes) < 12:
        return None, None

    b0 = payload_bytes[0]
    b1 = payload_bytes[1]
    cc = (b0 & 0x0F)
    m = (b1 & 0x80) >> 7  # marker

    header_len = 12 + 4 * cc
    if len(payload_bytes) < header_len:
        return None, None

    ts_bytes = payload_bytes[4:8]
    ts = int.from_bytes(ts_bytes, byteorder="big")

    return m, ts


def main():
    args = parse_args()

    out_f = open(args.out, "w", newline="")
    writer = csv.writer(out_f)
    writer.writerow(["Q0", "Q1", "IFG_Server_ms", "IFG_Network_ms",
                     "FS_pkts", "PS_min", "PS_max", "N_flows"])
    out_f.flush()

    # Per-frame accumulators
    frame_pkt_count = 0
    frame_ps_min = None
    frame_ps_max = None

    prev_rtp_ts = None
    prev_frame_arrival = None

    flows_last_seen = defaultdict(float)
    active_window = 1.0  # seconds

    def process_packet(pkt):
        nonlocal frame_pkt_count, frame_ps_min, frame_ps_max
        nonlocal prev_rtp_ts, prev_frame_arrival

        if not pkt.haslayer(UDP):
            return
        udp = pkt[UDP]

        # Video traffic: UDP dst port 5000 -> Q1 in tc
        if udp.dport != 5000:
            return

        now = time.time()

        # Flow tracking
        if pkt.haslayer(IP):
            sip = pkt[IP].src
        else:
            sip = "0.0.0.0"
        sport = udp.sport
        flows_last_seen[(sip, sport)] = now

        # Prune old flows
        for key, last in list(flows_last_seen.items()):
            if now - last > active_window:
                del flows_last_seen[key]
        n_flows = len(flows_last_seen)

        if not pkt.haslayer(Raw):
            return
        payload = bytes(pkt[Raw].load)
        m_bit, rtp_ts = parse_rtp(payload)
        if rtp_ts is None:
            return

        pkt_size = len(pkt)

        if frame_pkt_count == 0:
            frame_ps_min = pkt_size
            frame_ps_max = pkt_size
        else:
            if pkt_size < frame_ps_min:
                frame_ps_min = pkt_size
            if pkt_size > frame_ps_max:
                frame_ps_max = pkt_size

        frame_pkt_count += 1

        # End of frame when marker bit = 1
        if m_bit == 1:
            if prev_rtp_ts is not None and prev_frame_arrival is not None:
                ts_delta = (rtp_ts - prev_rtp_ts)
                ifg_server_ms = (ts_delta / RTP_CLOCK_RATE) * 1000.0
                ifg_network_ms = (now - prev_frame_arrival) * 1000.0
            else:
                ifg_server_ms = 0.0
                ifg_network_ms = 0.0

            q0_state, q1_state = get_queue_states(args.tcdev, args.qlimit)

            ps_min = frame_ps_min if frame_ps_min is not None else 0
            ps_max = frame_ps_max if frame_ps_max is not None else 0

            writer.writerow([
                q0_state,
                q1_state,
                round(ifg_server_ms, 3),
                round(ifg_network_ms, 3),
                frame_pkt_count,
                ps_min,
                ps_max,
                n_flows,
            ])
            out_f.flush()

            # Also log a simple line to s1_features.log
            print(
                f"Frame: Q0={q0_state}, Q1={q1_state}, "
                f"IFG_srv={ifg_server_ms:.3f} ms, "
                f"IFG_net={ifg_network_ms:.3f} ms, "
                f"FS={frame_pkt_count}, "
                f"PS_min={ps_min}, PS_max={ps_max}, "
                f"N_flows={n_flows}"
            )

            prev_rtp_ts = rtp_ts
            prev_frame_arrival = now
            frame_pkt_count = 0
            frame_ps_min = None
            frame_ps_max = None

    # Sniff only UDP/5000 toward the bottleneck
    sniff(
        iface=args.iface,
        prn=process_packet,
        store=False,
        filter="udp and dst port 5000",
    )


if __name__ == "__main__":
    main()
