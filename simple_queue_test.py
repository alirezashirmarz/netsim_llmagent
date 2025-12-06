#!/usr/bin/env python3

from mininet.net import Mininet
from mininet.node import OVSSwitch
from mininet.link import TCLink
from mininet.cli import CLI
from mininet.log import setLogLevel, info

import time
import threading
import re

# ------------------------
# Parse tc class stats
# ------------------------

def parse_tc_class_stats(raw):
    """
    Parse `tc -s class show dev h1-eth0` output.
    Returns dict:
      stats['1:10'] = { 'sent_pkts': ..., 'dropped': ..., 'overlimits': ... }
      stats['1:20'] = { ... }
    """
    stats = {}
    current = None

    for line in raw.splitlines():
        line = line.strip()
        if line.startswith("class htb"):
            # Example: class htb 1:10 parent 1:1 ...
            m = re.search(r'class htb ([0-9:]+)', line)
            if m:
                current = m.group(1)  # e.g. "1:10"
                stats[current] = {
                    "sent_pkts": 0,
                    "sent_bytes": 0,
                    "dropped": 0,
                    "overlimits": 0,
                }
            continue

        if current is None:
            continue

        if "Sent" in line and "dropped" in line:
            # Example:
            # Sent 25043376 bytes 16833 pkt (dropped 10108, overlimits 16815 requeues 0)
            m = re.search(
                r"Sent\s+(\d+)\s+bytes\s+(\d+)\s+pkt\s+\(dropped\s+(\d+),\s+overlimits\s+(\d+)",
                line,
            )
            if m:
                stats[current]["sent_bytes"] = int(m.group(1))
                stats[current]["sent_pkts"] = int(m.group(2))
                stats[current]["dropped"] = int(m.group(3))
                stats[current]["overlimits"] = int(m.group(4))

    return stats


def compute_congestion_state(delta_sent, delta_drop, delta_over):
    """
    Map recent drops/overlimits to congestion state 0..3.
    Very heuristic, but good enough for LLM features.
    """
    if delta_sent <= 0:
        return 0

    drop_ratio = delta_drop / float(delta_sent)
    over_ratio = delta_over / float(delta_sent)

    # Extreme congestion: many drops
    if drop_ratio > 0.1:
        return 3
    # Congestion: some drops or a lot of overlimits
    if drop_ratio > 0.01 or over_ratio > 0.5:
        return 2
    # Light congestion: some overlimits
    if over_ratio > 0.1:
        return 1
    # No congestion
    return 0


def start_queue_state_logger(host, iface, interval=0.2):
    """
    Periodically (every interval seconds) read `tc -s class show dev iface`
    inside `host`, compute per-class deltas, derive congestion state 0..3,
    and write CSV: time, Q0_state, Q1_state, Q0_sent, Q0_drop, Q1_sent, Q1_drop, ...
    """
    def logger():
        prev = None
        f = open("queue_states.csv", "w")
        f.write("time,Q0_state,Q1_state,Q0_sent,Q0_drop,Q0_over,"
                "Q1_sent,Q1_drop,Q1_over\n")
        f.flush()

        while True:
            raw = host.cmd(f"tc -s class show dev {iface}")
            stats = parse_tc_class_stats(raw)

            # We care about 1:10 (Q0) and 1:20 (Q1)
            s10 = stats.get("1:10")
            s20 = stats.get("1:20")

            if s10 and s20 and prev:
                d10_sent = s10["sent_pkts"] - prev["1:10"]["sent_pkts"]
                d10_drop = s10["dropped"] - prev["1:10"]["dropped"]
                d10_over = s10["overlimits"] - prev["1:10"]["overlimits"]

                d20_sent = s20["sent_pkts"] - prev["1:20"]["sent_pkts"]
                d20_drop = s20["dropped"] - prev["1:20"]["dropped"]
                d20_over = s20["overlimits"] - prev["1:20"]["overlimits"]

                Q0_state = compute_congestion_state(d10_sent, d10_drop, d10_over)
                Q1_state = compute_congestion_state(d20_sent, d20_drop, d20_over)

                t = time.time()
                f.write(f"{t:.3f},{Q0_state},{Q1_state},"
                        f"{d10_sent},{d10_drop},{d10_over},"
                        f"{d20_sent},{d20_drop},{d20_over}\n")
                f.flush()

            prev = stats
            time.sleep(interval)

    t = threading.Thread(target=logger, daemon=True)
    t.start()


def main():
    setLogLevel("info")

    info("*** Creating topology (dual queue on h1-eth0)\n")
    net = Mininet(controller=None, switch=OVSSwitch, link=TCLink)

    h0 = net.addHost("h0", ip="10.0.0.1/24")
    h1 = net.addHost("h1", ip="10.0.0.2/24")
    s1 = net.addSwitch("s1")

    # simple links
    net.addLink(h1, s1)  # h1-eth0 <-> s1-eth1
    net.addLink(s1, h0)  # s1-eth2 <-> h0-eth0

    net.start()
    time.sleep(1)

    iface = "h1-eth0"
    info(f"*** Configuring HTB + 2 pfifo queues on {iface}\n")

    # clean qdisc
    h1.cmd(f"tc qdisc del dev {iface} root 2>/dev/null")

    # root HTB
    h1.cmd(f"tc qdisc add dev {iface} root handle 1: htb default 10")
    h1.cmd(
        f"tc class add dev {iface} parent 1: classid 1:1 "
        f"htb rate 10mbit ceil 10mbit"
    )

    # Q0: 3 Mbit
    h1.cmd(
        f"tc class add dev {iface} parent 1:1 classid 1:10 "
        f"htb rate 3mbit ceil 10mbit"
    )
    # Q1: 7 Mbit
    h1.cmd(
        f"tc class add dev {iface} parent 1:1 classid 1:20 "
        f"htb rate 7mbit ceil 10mbit"
    )

    # pfifo for each class
    h1.cmd(f"tc qdisc add dev {iface} parent 1:10 handle 10: pfifo limit 200")
    h1.cmd(f"tc qdisc add dev {iface} parent 1:20 handle 20: pfifo limit 200")

    # classify dport 6000 -> Q0
    h1.cmd(
        f"tc filter add dev {iface} protocol ip parent 1:0 prio 1 u32 "
        f"match ip protocol 17 0xff "
        f"match ip dport 6000 0xffff "
        f"flowid 1:10"
    )
    # classify dport 7000 -> Q1
    h1.cmd(
        f"tc filter add dev {iface} protocol ip parent 1:0 prio 1 u32 "
        f"match ip protocol 17 0xff "
        f"match ip dport 7000 0xffff "
        f"flowid 1:20"
    )

    info("*** tc classes on h1-eth0:\n")
    info(h1.cmd(f"tc -s class show dev {iface}"))

    # start logger
    start_queue_state_logger(h1, iface, interval=0.2)
    info("*** queue_states.csv logger started\n")

    # Start servers
    info("*** Starting iperf3 servers on h0 (6000, 7000)\n")
    h0.cmd("iperf3 -s -p 6000 > h0_6000.log 2>&1 &")
    h0.cmd("iperf3 -s -p 7000 > h0_7000.log 2>&1 &")
    time.sleep(1)

    # Start clients (20M each, oversubscribing 10M total)
    info("*** Starting iperf3 clients from h1\n")
    h1.cmd("iperf3 -c 10.0.0.1 -u -b 20M -p 6000 -t 30 > h1_6000.log 2>&1 &")
    h1.cmd("iperf3 -c 10.0.0.1 -u -b 20M -p 7000 -t 30 > h1_7000.log 2>&1 &")

    info("*** Traffic running. Inspect queue_states.csv while it runs.\n")
    info("*** Example:  tail -f queue_states.csv\n")

    CLI(net)
    net.stop()


if __name__ == "__main__":
    main()
