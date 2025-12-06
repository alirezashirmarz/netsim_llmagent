#!/usr/bin/env python3

from mininet.clean import cleanup
from mininet.net import Mininet
from mininet.node import Switch
from mininet.link import TCLink
from mininet.log import setLogLevel, info
from mininet.cli import CLI
import time


class LinuxBridgeSwitch(Switch):
    """
    Very simple Linux bridge switch for Mininet.

    Creates a Linux bridge named like the switch (s1),
    attaches all its interfaces to that bridge, and brings it up.
    """

    def start(self, controllers):
        # Create bridge
        self.cmd("brctl addbr", self.name)
        self.cmd("ip link set", self.name, "up")

        # Attach all non-loopback interfaces to the bridge
        for intf in self.intfs.values():
            if intf.name != "lo":
                self.cmd("brctl addif", self.name, intf)

    def stop(self):
        # Bring bridge down and delete it
        self.cmd("ip link set", self.name, "down")
        self.cmd("brctl delbr", self.name)
        Switch.stop(self)


def main():
    cleanup()
    setLogLevel("info")

    info("*** Creating topology: h1 -- s1(LinuxBridge) -- h2\n")
    net = Mininet(controller=None, switch=LinuxBridgeSwitch, link=TCLink)

    # Hosts
    h1 = net.addHost("h1", ip="10.0.0.1/24")
    h2 = net.addHost("h2", ip="10.0.0.2/24")

    # Switch (Linux bridge)
    s1 = net.addSwitch("s1")

    # Links (no bw here; we shape with tc on s1-eth2)
    net.addLink(h1, s1)
    net.addLink(s1, h2)

    net.start()
    time.sleep(1)

    # Interface naming (Mininet order):
    #   link 1: h1-eth0 <-> s1-eth1
    #   link 2: s1-eth2 <-> h2-eth0
    bottleneck_if = "s1-eth2"
    info(f"*** Using {bottleneck_if} as dual-queue WRR bottleneck\n")

    # Clean any existing qdisc
    s1.cmd(f"tc qdisc del dev {bottleneck_if} root 2>/dev/null")

    # Total capacity: 10 Mbit
    total_rate = "10mbit"

    # WRR-like shares (change these to change weights!)
    q0_rate = "6mbit"   # Q0 weight (e.g. 60%)
    q1_rate = "4mbit"   # Q1 weight (e.g. 40%)

    info("*** Installing HTB + 2 pfifo queues (Q0, Q1)\n")

    # Root HTB
    s1.cmd(f"tc qdisc add dev {bottleneck_if} root handle 1: htb default 10")
    s1.cmd(
        f"tc class add dev {bottleneck_if} parent 1: classid 1:1 "
        f"htb rate {total_rate} ceil {total_rate}"
    )

    # Q0 class 1:10
    s1.cmd(
        f"tc class add dev {bottleneck_if} parent 1:1 classid 1:10 "
        f"htb rate {q0_rate} ceil {total_rate}"
    )
    # Q1 class 1:20
    s1.cmd(
        f"tc class add dev {bottleneck_if} parent 1:1 classid 1:20 "
        f"htb rate {q1_rate} ceil {total_rate}"
    )

    # Attach pfifo queues (limit 50 pkts) to each class
    s1.cmd(
        f"tc qdisc add dev {bottleneck_if} parent 1:10 handle 10: pfifo limit 50"
    )
    s1.cmd(
        f"tc qdisc add dev {bottleneck_if} parent 1:20 handle 20: pfifo limit 50"
    )

    # Classify UDP dst port 6000 -> Q0 (1:10)
    s1.cmd(
        f"tc filter add dev {bottleneck_if} protocol ip parent 1:0 prio 1 u32 "
        f"match ip protocol 17 0xff "
        f"match ip dport 6000 0xffff "
        f"flowid 1:10"
    )

    # Classify UDP dst port 7000 -> Q1 (1:20)
    s1.cmd(
        f"tc filter add dev {bottleneck_if} protocol ip parent 1:0 prio 1 u32 "
        f"match ip protocol 17 0xff "
        f"match ip dport 7000 0xffff "
        f"flowid 1:20"
    )

    info("*** tc qdisc/class config on bottleneck:\n")
    info(s1.cmd(f"tc -s class show dev {bottleneck_if}"))
    info(s1.cmd(f"tc -s qdisc show dev {bottleneck_if}"))

    # Test basic connectivity
    info("*** Testing ping h1 -> h2\n")
    info(h1.cmd("ping -c 2 10.0.0.2"))

    # Start iperf3 servers on h2 (ports 6000/Q0 and 7000/Q1)
    info("*** Starting iperf3 servers on h2 (6000 for Q0, 7000 for Q1)\n")
    h2.cmd("iperf3 -s -p 6000 > h2_iperf_6000.log 2>&1 &")
    h2.cmd("iperf3 -s -p 7000 > h2_iperf_7000.log 2>&1 &")
    time.sleep(1)

    # Start iperf3 clients from h1:
    #  - 30M each, to oversubscribe 10M, so queues will build/drops will occur
    info("*** Starting iperf3 clients from h1 into both queues\n")
    h1.cmd("iperf3 -c 10.0.0.2 -u -b 30M -p 6000 -t 20 > h1_iperf_6000.log 2>&1 &")
    h1.cmd("iperf3 -c 10.0.0.2 -u -b 30M -p 7000 -t 20 > h1_iperf_7000.log 2>&1 &")

    info("*** Watching per-queue backlog on", bottleneck_if, "\n")
    info("*** Q0 = pfifo 10: (port 6000), Q1 = pfifo 20: (port 7000)\n")
    info("*** This loop runs ~20 seconds\n\n")

    for i in range(40):
        # Show only the pfifo queues and their backlog lines
        out = s1.cmd(f"tc -s qdisc show dev {bottleneck_if}")
        lines = [l.strip() for l in out.splitlines()]

        print(f"--- sample {i} ---")
        current = None
        for l in lines:
            if l.startswith("qdisc pfifo 10:"):
                current = "Q0"
                print("Q0:", l)
            elif l.startswith("qdisc pfifo 20:"):
                current = "Q1"
                print("Q1:", l)
            elif "backlog" in l and current:
                # e.g., "backlog  30p  20400b requeues 0"
                print("   ", l)
                current = None
        time.sleep(0.5)

    info("\n*** Done. You can inspect logs and use the Mininet CLI now.\n")
    info("*** iperf logs: h1_iperf_6000.log, h1_iperf_7000.log, "
         "h2_iperf_6000.log, h2_iperf_7000.log\n")
    info("*** You can also run inside CLI: "
         "s1 tc -s qdisc show dev s1-eth2  or  s1 tc -s class show dev s1-eth2\n")

    CLI(net)
    net.stop()


if __name__ == "__main__":
    main()
