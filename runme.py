#!/usr/bin/env python3

from mininet.net import Mininet
from mininet.node import OVSSwitch
from mininet.link import TCLink
from mininet.log import setLogLevel, info
from mininet.cli import CLI

import time
import os
import csv
import subprocess
import threading
from collections import defaultdict

from scapy.all import sniff, IP, UDP, Raw

# =========================
#  Global Experiment Config
# =========================

TOTAL_RATE_MBIT = 10          # bottleneck capacity (s1-h0) in Mbps
Q0_SHARE = 0.5                # fraction of TOTAL_RATE_MBIT for Q0 (background)
Q1_SHARE = 0.5                # fraction for Q1 (video)
QUEUE_LIMIT_PKTS = 100        # queue size (limit) in packets for fq_codel

RTP_CLOCK_RATE = 90000.0      # default RTP clock for H.264

# Per-queue rates (filled in setup_dual_queue_fqcodel)
Q0_RATE_MBIT = None
Q1_RATE_MBIT = None


# ==================================
#  Queue Setup (dual queue + fq_codel)
# ==================================

def setup_dual_queue_fqcodel(switch, iface,
                             total_rate_mbit=TOTAL_RATE_MBIT,
                             q0_share=Q0_SHARE,
                             q1_share=Q1_SHARE,
                             qlimit_pkts=QUEUE_LIMIT_PKTS):
    """
    Configure dual queues Q0 (1:10) and Q1 (1:20) with fq_codel on iface.
    Q1 is the prioritized queue (video). Q0 is background.
    Shares and queue limit are configurable.
    """
    global Q0_RATE_MBIT, Q1_RATE_MBIT

    info('*** Configuring dual queue + fq_codel on %s\n' % iface)

    # Clean previous
    switch.cmd('tc qdisc del dev {} root 2>/dev/null'.format(iface))

    # Default class is Q0 (1:10) unless matched otherwise
    switch.cmd('tc qdisc add dev {} root handle 1: htb default 10'.format(iface))

    # Root class
    switch.cmd(
        'tc class add dev {} parent 1: classid 1:1 htb rate {}mbit ceil {}mbit'.format(
            iface, total_rate_mbit, total_rate_mbit
        )
    )

    # Compute per-queue rates
    q0_rate = max(1, int(total_rate_mbit * q0_share))
    q1_rate = max(1, int(total_rate_mbit * q1_share))
    if q0_rate + q1_rate > total_rate_mbit:
        q1_rate = total_rate_mbit - q0_rate

    Q0_RATE_MBIT = q0_rate
    Q1_RATE_MBIT = q1_rate

    info('*** Q0 rate: %d mbit, Q1 rate: %d mbit\n' % (q0_rate, q1_rate))

    # Q0: background
    switch.cmd(
        'tc class add dev {} parent 1:1 classid 1:10 '
        'htb rate {}mbit ceil {}mbit quantum 1500'.format(
            iface, q0_rate, total_rate_mbit
        )
    )

    # Q1: video (prioritized)
    switch.cmd(
        'tc class add dev {} parent 1:1 classid 1:20 '
        'htb rate {}mbit ceil {}mbit quantum 1500'.format(
            iface, q1_rate, total_rate_mbit
        )
    )

    # fq_codel qdisc with explicit limit
    switch.cmd(
        'tc qdisc add dev {} parent 1:10 handle 10: fq_codel limit {}'
        .format(iface, qlimit_pkts)
    )
    switch.cmd(
        'tc qdisc add dev {} parent 1:20 handle 20: fq_codel limit {}'
        .format(iface, qlimit_pkts)
    )

    # Classify UDP dst port 5000 (video) into Q1 (1:20)
    switch.cmd(
        'tc filter add dev {} protocol ip parent 1:0 prio 1 u32 '
        'match ip protocol 17 0xff '
        'match ip dport 5000 0xffff '
        'flowid 1:20'.format(iface)
    )

    info('*** Queue configuration on {}:\n'.format(iface))
    info(switch.cmd('tc -s class show dev {}'.format(iface)))
    info(switch.cmd('tc -s qdisc show dev {}'.format(iface)))


# ==================================
#  Queue state from tc (Q0/Q1: 0..3) + depth + delay estimate
# ==================================

def get_queue_states(tcdev, qlimit_pkts):
    """
    Parse `tc -s class show dev <tcdev>` to get backlog (pkts) for:
      1:10 -> Q0
      1:20 -> Q1

    Returns:
      q0_state, q1_state, q0_pkts, q1_pkts, q0_delay_ms, q1_delay_ms

    Congestion state from occupancy (% of qlimit_pkts):
      0: empty or < 50%
      1: [50%, 75%)
      2: [75%, 100%)
      3: >= 100% (full)

    Delay is a simple estimate based on pkts, per-queue rate, and ~1500B packets.
    """
    global Q0_RATE_MBIT, Q1_RATE_MBIT

    try:
        out = subprocess.check_output(
            ["tc", "-s", "class", "show", "dev", tcdev],
            stderr=subprocess.DEVNULL,
            text=True,
        )
    except Exception:
        return 0, 0, 0, 0, 0.0, 0.0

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

    def est_delay_ms(pkts, rate_mbit):
        # crude estimate assuming ~1500B packets and constant service rate
        if pkts <= 0 or rate_mbit is None or rate_mbit <= 0:
            return 0.0
        avg_pkt_bytes = 1500
        bits = pkts * avg_pkt_bytes * 8
        delay_sec = bits / (rate_mbit * 1e6)
        return delay_sec * 1000.0

    q0_state = backlog_to_state(backlog_10)
    q1_state = backlog_to_state(backlog_20)

    q0_delay_ms = est_delay_ms(backlog_10, Q0_RATE_MBIT)
    q1_delay_ms = est_delay_ms(backlog_20, Q1_RATE_MBIT)

    return q0_state, q1_state, backlog_10, backlog_20, q0_delay_ms, q1_delay_ms


# ==============================
#  RTP parsing + feature sniffer
# ==============================

def parse_rtp(payload_bytes):
    """
    Tiny RTP parser: returns (marker_bit, timestamp).
    Assumes no CSRCs and 12-byte RTP base header.
    """
    if len(payload_bytes) < 12:
        return None, None

    b0 = payload_bytes[0]
    b1 = payload_bytes[1]
    cc = (b0 & 0x0F)
    m = (b1 & 0x80) >> 7  # marker bit

    header_len = 12 + 4 * cc
    if len(payload_bytes) < header_len:
        return None, None

    ts_bytes = payload_bytes[4:8]
    ts = int.from_bytes(ts_bytes, byteorder="big")

    return m, ts


def start_feature_sniffer(iface, tcdev, qlimit_pkts, features_csv_path, features_log_path):
    """
    Start a background thread that:
      - sniffs RTP (UDP/5000) on iface,
      - groups packets into frames using RTP marker bit,
      - per frame, computes:
            Q0_state, Q1_state,
            Q0_pkts, Q1_pkts,
            Q0_delay_ms, Q1_delay_ms,
            IFG_Server_ms, IFG_Network_ms,
            FS_pkts, PS_min, PS_max, N_flows
      - writes CSV and logs human-readable lines.
    """

    def sniffer_thread():
        # CSV init
        out_f = open(features_csv_path, "w", newline="")
        writer = csv.writer(out_f)
        writer.writerow([
            "Q0_state", "Q1_state",
            "Q0_pkts", "Q1_pkts",
            "Q0_delay_ms", "Q1_delay_ms",
            "IFG_Server_ms", "IFG_Network_ms",
            "FS_pkts", "PS_min", "PS_max", "N_flows"
        ])
        out_f.flush()

        # also log to a text file
        log_f = open(features_log_path, "w")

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

            # Video traffic: UDP dst port 5000 (video to h0)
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

            # End of frame on marker bit
            if m_bit == 1:
                if prev_rtp_ts is not None and prev_frame_arrival is not None:
                    ts_delta = (rtp_ts - prev_rtp_ts)
                    ifg_server_ms = (ts_delta / RTP_CLOCK_RATE) * 1000.0
                    ifg_network_ms = (now - prev_frame_arrival) * 1000.0
                else:
                    ifg_server_ms = 0.0
                    ifg_network_ms = 0.0

                (q0_state, q1_state,
                 q0_pkts, q1_pkts,
                 q0_delay_ms, q1_delay_ms) = get_queue_states(tcdev, qlimit_pkts)

                ps_min = frame_ps_min if frame_ps_min is not None else 0
                ps_max = frame_ps_max if frame_ps_max is not None else 0

                writer.writerow([
                    q0_state,
                    q1_state,
                    q0_pkts,
                    q1_pkts,
                    round(q0_delay_ms, 3),
                    round(q1_delay_ms, 3),
                    round(ifg_server_ms, 3),
                    round(ifg_network_ms, 3),
                    frame_pkt_count,
                    ps_min,
                    ps_max,
                    n_flows,
                ])
                out_f.flush()

                log_line = (
                    f"Frame: Q0_state={q0_state} ({q0_pkts} pkts, ~{q0_delay_ms:.3f} ms), "
                    f"Q1_state={q1_state} ({q1_pkts} pkts, ~{q1_delay_ms:.3f} ms), "
                    f"IFG_srv={ifg_server_ms:.3f} ms, "
                    f"IFG_net={ifg_network_ms:.3f} ms, "
                    f"FS={frame_pkt_count}, "
                    f"PS_min={ps_min}, PS_max={ps_max}, "
                    f"N_flows={n_flows}\n"
                )
                log_f.write(log_line)
                log_f.flush()

                prev_rtp_ts = rtp_ts
                prev_frame_arrival = now
                frame_pkt_count = 0
                frame_ps_min = None
                frame_ps_max = None

        # Start sniffing
        sniff(
            iface=iface,
            prn=process_packet,
            store=False,
            filter="udp and dst port 5000",
        )

        log_f.close()
        out_f.close()

    t = threading.Thread(target=sniffer_thread, daemon=True)
    t.start()
    info('*** Feature sniffer started on %s (logging frame-based queue state + depth + delay)\n' % iface)


# ========================
#  Traffic configuration
# ========================

def start_video_receiver_h0(h0):
    """
    h0: receive RTP/H.264 and store as MP4 in cache/output.mp4
    """
    info('*** Starting GStreamer video receiver on h0 (save to cache/output.mp4)\n')
    h0.cmd('mkdir -p cache')

    gst_recv_cmd = (
        'gst-launch-1.0 -v '
        'udpsrc port=5000 '
        'caps="application/x-rtp,media=video,encoding-name=H264,clock-rate=90000,payload=96" ! '
        'rtph264depay ! h264parse ! mp4mux ! '
        'filesink location=cache/output.mp4 '
        '> h0_gst_receiver.log 2>&1 &'
    )
    h0.cmd(gst_recv_cmd)


def start_video_sender_h2(h2):
    """
    h2: send RTP/H.264 to h0 (10.0.0.1:5000)
    """
    info('*** Starting GStreamer video sender on h2\n')

    gst_send_cmd = (
        'gst-launch-1.0 -v '
        'videotestsrc is-live=true ! '
        'video/x-raw,width=1280,height=720,framerate=30/1 ! '
        'x264enc tune=zerolatency bitrate=3000 speed-preset=veryfast key-int-max=30 ! '
        'rtph264pay config-interval=1 pt=96 ! '
        'udpsink host=10.0.0.1 port=5000 '
        '> h2_gst_sender.log 2>&1 &'
    )
    h2.cmd(gst_send_cmd)


def start_background_traffic(h0, h1):
    """
    Background UDP: h1 -> h0 using iperf3 at 20 Mbps
    """
    info('*** Starting iperf3 UDP server on h0 (port 6000)\n')
    h0.cmd('iperf3 -s -p 6000 > h0_iperf_server_6000.log 2>&1 &')

    info('*** Starting iperf3 UDP client on h1 -> h0:6000 (20M)\n')
    h1.cmd(
        'iperf3 -c 10.0.0.1 -u -b 20M -p 6000 -t 200 -i 1 '
        '> h1_iperf_client_6000.log 2>&1 &'
    )


# =============
#  Main
# =============

def main():
    setLogLevel('info')

    info('*** Creating network\n')
    net = Mininet(controller=None, switch=OVSSwitch, link=TCLink, build=False)

    info('*** Adding hosts\n')
    # h0: server / bottleneck receiver
    h0 = net.addHost('h0', ip='10.0.0.1/24')
    # h1: background sender
    h1 = net.addHost('h1', ip='10.0.0.2/24')
    # h2: video sender
    h2 = net.addHost('h2', ip='10.0.0.3/24')

    info('*** Adding switch\n')
    s1 = net.addSwitch('s1', failMode='standalone')

    info('*** Creating links\n')
    # All 10 Mbps except s1-h1 which is 20 Mbps
    net.addLink(h0, s1, bw=10, delay='1ms')    # bottleneck
    net.addLink(h1, s1, bw=20, delay='1ms')    # can oversubscribe
    net.addLink(h2, s1, bw=10, delay='1ms')

    info('*** Building and starting network\n')
    net.build()
    net.start()
    time.sleep(1)

    # Bottleneck interface: s1-eth1 (connected to h0, first host added)
    bottleneck_iface = 's1-eth1'
    setup_dual_queue_fqcodel(s1, bottleneck_iface)

    # Paths for feature logging
    base_dir = os.path.dirname(__file__)
    features_csv = os.path.join(base_dir, "features.csv")
    features_log = os.path.join(base_dir, "s1_features.log")

    # Start feature sniffer in background in THIS process
    start_feature_sniffer(
        iface=bottleneck_iface,
        tcdev=bottleneck_iface,
        qlimit_pkts=QUEUE_LIMIT_PKTS,
        features_csv_path=features_csv,
        features_log_path=features_log,
    )

    info('*** Testing connectivity: h2 -> h0\n')
    ping_out = h2.cmd('ping -c 3 10.0.0.1')
    info(ping_out)

    if "3 packets transmitted, 3 received" not in ping_out:
        info('*** WARNING: Ping failed, not starting streams.\n')
    else:
        # Start receiver first, then background, then sender
        start_video_receiver_h0(h0)
        start_background_traffic(h0, h1)
        time.sleep(2)
        start_video_sender_h2(h2)

    info('*** All processes started. Use CLI to inspect.\n')
    info('*** Outputs: features.csv, s1_features.log, '
         'h0_gst_receiver.log, h2_gst_sender.log, '
         'h1_iperf_client_6000.log, h0_iperf_server_6000.log\n')

    CLI(net)

    info('*** Stopping network\n')
    net.stop()


if __name__ == '__main__':
    main()
