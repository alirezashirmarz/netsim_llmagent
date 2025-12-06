#!/usr/bin/env python3

from mininet.net import Mininet
from mininet.node import Switch
from mininet.link import TCLink
from mininet.log import setLogLevel, info
from mininet.cli import CLI
from mininet.clean import cleanup
import time


class LinuxBridgeSwitch(Switch):
    """
    Simple Linux bridge switch for Mininet.
    Creates a Linux bridge named s1 and attaches its interfaces.
    """

    def start(self, controllers):
        # Create Linux bridge named like the switch
        self.cmd("brctl addbr", self.name)
        self.cmd("ip link set", self.name, "up")

        # Attach all non-loopback interfaces to the bridge
        for intf in self.intfs.values():
            if intf.name != "lo":
                self.cmd("brctl addif", self.name, intf)

    def stop(self):
        # Tear down the Linux bridge
        self.cmd("ip link set", self.name, "down")
        self.cmd("brctl delbr", self.name)
        Switch.stop(self)


def set_queue_rate_on_bridge(bridge, iface, rate_mbit):
    """
    Change the rate of the existing netem qdisc on the bridge's iface.
    This simulates changing the 'weight' of the (virtual) queue.
    """
    bridge.cmd(
        f"tc qdisc change dev {iface} root handle 1: "
        f"netem rate {rate_mbit}mbit limit 50"
    )


def main():
    cleanup()
    setLogLevel('info')

    info('*** Creating topology: h1 -- s1(LinuxBridge) -- h2\n')
    net = Mininet(controller=None, switch=LinuxBridgeSwitch, link=TCLink)

    # h1: client (sender)
    # h2: server (receiver)
    h1 = net.addHost('h1', ip='10.0.0.1/24')
    h2 = net.addHost('h2', ip='10.0.0.2/24')

    # Linux bridge switch
    s1 = net.addSwitch('s1')

    # Links:
    #   h1-eth0 <-> s1-eth1
    #   s1-eth2 <-> h2-eth0
    net.addLink(h1, s1)
    net.addLink(s1, h2)

    net.start()
    time.sleep(1)

    # Bottleneck on the DESTINATION side of the bridge towards h2
    bottleneck_if = 's1-eth2'
    info(f'*** Using {bottleneck_if} (on bridge) as single bottleneck queue\n')

    # Clean and install netem qdisc on s1-eth2
    s1.cmd(f"tc qdisc del dev {bottleneck_if} root 2>/dev/null")
    info('*** Installing netem rate=10mbit, limit=50p on s1-eth2\n')
    s1.cmd(
        f"tc qdisc add dev {bottleneck_if} root handle 1: "
        f"netem rate 10mbit limit 50"
    )

    info('*** Current qdisc on s1-eth2:\n')
    info(s1.cmd(f"tc -s qdisc show dev {bottleneck_if}"))

    # Quick ping test h1 -> h2
    info('*** Testing ping h1 -> h2\n')
    info(h1.cmd('ping -c 2 10.0.0.2'))

    # Start iperf3 server on h2
    info('*** Starting iperf3 server on h2 (port 5001)\n')
    h2.cmd('iperf3 -s -p 5001 > h2_iperf_server.log 2>&1 &')
    time.sleep(1)

    # Start iperf3 client on h1 at 15 Mbit for 30 seconds
    # Traffic path: h1 -> s1-eth1 -> s1 bridge -> s1-eth2 (queued) -> h2
    info('*** Starting iperf3 client h1 -> h2 at 15M for 30s\n')
    h1.cmd('iperf3 -c 10.0.0.2 -u -b 100M -p 5001 -t 30 > h1_iperf_client.log 2>&1 &')

    info('*** Simulating virtual queue weights by changing rate over time (on s1-eth2)\n')
    info('*** Phase 1: rate = 25 Mbit (queue should drain -> backlog ~ 0)\n')
    info('*** Phase 2: rate = 15 Mbit (queue near equilibrium -> small backlog)\n')
    info('*** Phase 3: rate = 8 Mbit  (queue builds up -> backlog near limit)\n\n')

    # Phases: (duration_sec, rate_mbit)
    phases = [
        (5, 200),  # service > load: queue empties
        (5, 180),  # service ≈ load: small backlog
        (5, 160),   # service < load: backlog grows to limit
        (5, 140),   # service < load: backlog grows to limit
        (5, 130),   # service < load: backlog grows to limit
        (5, 120),   # service < load: backlog grows to limit
        (5, 110),   # service < load: backlog grows to limit
    ]

    sample_id = 0
    for duration, rate in phases:
        info(f'*** Setting queue rate on {bottleneck_if} to {rate} Mbit\n')
        set_queue_rate_on_bridge(s1, bottleneck_if, rate)

        phase_end = time.time() + duration
        while time.time() < phase_end:
            out = s1.cmd(f"tc -s qdisc show dev {bottleneck_if} | grep backlog")
            print(f'sample {sample_id:02d} (rate={rate}M): {out.strip()}')
            sample_id += 1
            time.sleep(0.5)

    info('\n*** Finished rate adaptation phases.\n')
    info('*** iperf logs: h1_iperf_client.log, h2_iperf_server.log\n')
    info('*** Example in CLI: s1 tc -s qdisc show dev s1-eth2\n')

    CLI(net)
    net.stop()


if __name__ == '__main__':
    main()
