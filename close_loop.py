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
    rate_int = max(1, int(rate_mbit))  # tc prefers integer rates in mbit
    bridge.cmd(
        f"tc qdisc change dev {iface} root handle 1: "
        f"netem rate {rate_int}mbit limit 50"
    )


def parse_backlog_pkts(backlog_line: str) -> int:
    """
    Given a backlog line like:
       'backlog 74500b 50p requeues 0'
    or  'backlog  50p 74500b requeues 0'
    return the integer number of packets (e.g., 50).
    """
    parts = backlog_line.split()
    pkts = 0
    for tok in parts:
        if tok.endswith("p"):
            try:
                pkts = int(tok[:-1])
                break
            except ValueError:
                continue
    return pkts


def queue_state_from_pkts(pkts: int) -> int:
    """
    Map number of packets to queue state:
        0: pkts <= 10
        1: 10 < pkts <= 15
        2: 15 < pkts <= 25
        3: pkts > 25
    """
    if pkts > 25:
        return 3
    elif pkts > 15:
        return 2
    elif pkts > 10:
        return 1
    else:
        return 0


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

    # Initial queue rate
    initial_rate = 10.0  # Mbit
    min_rate = 1.0       # Mbit
    max_rate = 50.0      # Mbit
    current_rate = initial_rate

    # Clean and install netem qdisc on s1-eth2
    s1.cmd(f"tc qdisc del dev {bottleneck_if} root 2>/dev/null")
    info(f'*** Installing netem rate={initial_rate}mbit, limit=50p on {bottleneck_if}\n')
    s1.cmd(
        f"tc qdisc add dev {bottleneck_if} root handle 1: "
        f"netem rate {int(initial_rate)}mbit limit 50"
    )

    info('*** Current qdisc on s1-eth2:\n')
    info(s1.cmd(f"tc -s qdisc show dev {bottleneck_if}"))

    # Quick ping test h1 -> h2
    info('*** Testing ping h1 -> h2\n')
    info(h1.cmd('ping -c 2 10.0.0.2'))

    # iperf traffic (fixed sending rate)
    iperf_bw = 15  # Mbit/s offered load
    info(f'*** Starting iperf3 server on h2 (port 5001)\n')
    h2.cmd('iperf3 -s -p 5001 > h2_iperf_server.log 2>&1 &')
    time.sleep(1)

    info(f'*** Starting iperf3 client h1 -> h2 at {iperf_bw}M for 30s\n')
    h1.cmd(
        f'iperf3 -c 10.0.0.2 -u -b {iperf_bw}M -p 5001 -t 30 > h1_iperf_client.log 2>&1 &'
    )

    info('*** Closed-loop control: adjust queue rate based on queue state\n')
    info('*** States: pkts<=10 -> 0, >10->1, >15->2, >25->3\n')
    info('*** If state>0: increase rate by +10/20/30%; if state=0: decrease by 10%\n\n')

    # Control loop duration
    total_duration = 30.0
    interval = 0.5
    end_time = time.time() + total_duration
    sample_id = 0

    while time.time() < end_time:
        # Read backlog line
        out = s1.cmd(f"tc -s qdisc show dev {bottleneck_if} | grep backlog")
        line = out.strip()
        pkts = parse_backlog_pkts(line)
        state = queue_state_from_pkts(pkts)

        # Decide new rate according to your algorithm
        old_rate = current_rate

        if state == 1:
            new_rate = current_rate + current_rate * 0.1  # +10%
            info(f'*** Boom: Queue state 1 detected! Jump rate from {current_rate:.2f} -> {new_rate:.2f} Mbit\n')
        elif state == 2:
            new_rate = current_rate + current_rate * 0.2  # +20%
            info(f'*** Boom: Queue state 2 detected! Jump rate from {current_rate:.2f} -> {new_rate:.2f} Mbit\n')
        elif state == 3:
            new_rate = current_rate + current_rate * 0.3  # +30%
            info(f'*** Boom: Queue state 3 detected! Jump rate from {current_rate:.2f} -> {new_rate:.2f} Mbit\n')
        else:
            # state == 0: lightly loaded or empty queue
            # Your line was trying to change iperf rate; here we instead gently reduce link rate
            new_rate = current_rate * 0.9  # -10%
            info(f'*** Few! state 0 detected. Reduce rate from {current_rate:.2f} -> {new_rate:.2f} Mbit\n')

        # Clamp to [min_rate, max_rate]
        new_rate = max(min_rate, min(max_rate, new_rate))

        if abs(new_rate - old_rate) > 0.01:
            set_queue_rate_on_bridge(s1, bottleneck_if, new_rate)
            current_rate = new_rate

        # Print debug line
        print(
            f"sample {sample_id:02d}: backlog_line='{line}'  pkts={pkts}  "
            f"state={state}  rate={current_rate:.2f}M"
        )
        sample_id += 1
        time.sleep(interval)

    info('\n*** Finished closed-loop control period.\n')
    info('*** iperf logs: h1_iperf_client.log, h2_iperf_server.log\n')
    info('*** Example in CLI: s1 tc -s qdisc show dev s1-eth2\n')

    CLI(net)
    net.stop()


if __name__ == '__main__':
    main()
