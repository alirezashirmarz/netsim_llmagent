#!/usr/bin/env python3

from mininet.net import Mininet
from mininet.node import OVSSwitch
from mininet.link import TCLink
from mininet.log import setLogLevel, info
from mininet.cli import CLI
import time
import os

# Setup dual queue with fq_codel on the specified interface of the switch
def setup_dual_queue_fqcodel(switch, iface):
    info('*** Configuring dual queue + fq_codel on %s\n' % iface)

    switch.cmd('tc qdisc del dev {} root 2>/dev/null'.format(iface))

    switch.cmd('tc qdisc add dev {} root handle 1: htb default 20'.format(iface))

    switch.cmd('tc class add dev {} parent 1: classid 1:1 '
               'htb rate 10mbit ceil 10mbit'.format(iface))

    switch.cmd('tc class add dev {} parent 1:1 classid 1:10 '
               'htb rate 7mbit ceil 10mbit quantum 1500'.format(iface))

    switch.cmd('tc class add dev {} parent 1:1 classid 1:20 '
               'htb rate 3mbit ceil 10mbit quantum 1500'.format(iface))

    switch.cmd('tc qdisc add dev {} parent 1:10 handle 10: fq_codel'.format(iface))
    switch.cmd('tc qdisc add dev {} parent 1:20 handle 20: fq_codel'.format(iface))

    switch.cmd(
        'tc filter add dev {} protocol ip parent 1:0 prio 1 u32 '
        'match ip protocol 17 0xff '
        'match ip dport 5000 0xffff '
        'flowid 1:10'.format(iface)
    )

    info('*** Queue configuration on {}:\n'.format(iface))
    info(switch.cmd('tc -s class show dev {}'.format(iface)))
    info(switch.cmd('tc -s qdisc show dev {}'.format(iface)))

# Start GStreamer video client on h2
def start_video_client(h2):
    info('*** Starting GStreamer video client on h2 (fakesink)\n')

    gst_client_cmd = (
        'gst-launch-1.0 -v '
        'udpsrc port=5000 '
        'caps="application/x-rtp,media=video,encoding-name=H264,clock-rate=90000,payload=96" ! '
        'rtph264depay ! h264parse ! avdec_h264 ! '
        'fakesink sync=false '
        '> h2_gst_client.log 2>&1 &'
    )

    h2.cmd(gst_client_cmd)

# Start GStreamer video server on h1
def start_video_server(h1):
    info('*** Starting GStreamer video server on h1\n')

    gst_server_cmd = (
        'gst-launch-1.0 -v '
        'videotestsrc is-live=true ! '
        'video/x-raw,width=1280,height=720,framerate=30/1 ! '
        'x264enc tune=zerolatency bitrate=3000 speed-preset=veryfast key-int-max=30 ! '
        'rtph264pay config-interval=1 pt=96 ! '
        'udpsink host=10.0.0.2 port=5000 '
        '> h1_gst_server.log 2>&1 &'
    )

    h1.cmd(gst_server_cmd)

# Start background UDP traffic using iperf3 from h1 and h3 -> h2
def start_background_traffic(h1, h2, h3):
    info('*** Starting iperf3 UDP servers on h2 (ports 6000 and 6001)\n')
    # Two servers so each client has its own port
    h2.cmd('iperf3 -s -p 6000 > h2_iperf_server_6000.log 2>&1 &')
    h2.cmd('iperf3 -s -p 6001 > h2_iperf_server_6001.log 2>&1 &')

    info('*** Starting iperf3 UDP client on h1 -> h2:6000\n')
    h1.cmd('iperf3 -c 10.0.0.2 -u -b 100M -p 6000 -t 200 -i 1 '
           '> h1_iperf_client_6000.log 2>&1 &')

    info('*** Starting iperf3 UDP client on h3 -> h2:6001\n')
    h3.cmd('iperf3 -c 10.0.0.2 -u -b 100M -p 6001 -t 200 -i 1 '
           '> h3_iperf_client_6001.log 2>&1 &')


def main():
    setLogLevel('info')

    info('*** Creating network\n')
    net = Mininet(controller=None, switch=OVSSwitch, link=TCLink, build=False)

    info('*** Adding hosts\n')
    h1 = net.addHost('h1', ip='10.0.0.1/24')  # video server + bg client
    h2 = net.addHost('h2', ip='10.0.0.2/24')  # video client + bg server
    h3 = net.addHost('h3', ip='10.0.0.3/24')  # extra bg traffic source

    info('*** Adding switch\n')
    s1 = net.addSwitch('s1', failMode='standalone')

    info('*** Creating links\n')
    net.addLink(h1, s1, bw=10, delay='1ms')
    net.addLink(h2, s1, bw=10, delay='1ms')
    net.addLink(h3, s1, bw=10, delay='1ms')

    info('*** Building and starting network\n')
    net.build()
    net.start()

    time.sleep(1)

    # setup dual queue with fq_codel on the bottleneck interface (s1-eth2, towards h2)
    bottleneck_iface = 's1-eth2'
    setup_dual_queue_fqcodel(s1, bottleneck_iface)

    # Start feature extractor on the switch (captures on the switch interface)
    script_path = os.path.join(os.path.dirname(__file__), 'extract_features.py')
    features_out = os.path.join(os.path.dirname(__file__), 'features.csv')
    extractor_log = os.path.join(os.path.dirname(__file__), 's1_features.log')
    info('*** Starting feature extractor on switch (captures on %s)\n' % bottleneck_iface)
    s1.cmd(
        'python3 %s --iface %s --tcdev %s --out %s > %s 2>&1 &' %
        (script_path, bottleneck_iface, bottleneck_iface, features_out, extractor_log)
    )

    info('*** Testing connectivity: h1 -> h2\n')
    ping_out = h1.cmd('ping -c 3 10.0.0.2')
    info(ping_out)

    if "3 packets transmitted, 3 received" not in ping_out:
        info('*** WARNING: Ping failed, not starting streams.\n')
    else:
        start_video_client(h2)
        # background from both h1 and h3 → h2 (compete with video in Q1)
        start_background_traffic(h1, h2, h3)
        time.sleep(2)
        start_video_server(h1)

    info('*** All processes started. Use CLI to inspect.\n')
    info('*** Logs: h1_gst_server.log, h2_gst_client.log, '
         'h1_iperf_client_6000.log, h3_iperf_client_6001.log, '
         'h2_iperf_server_6000.log, h2_iperf_server_6001.log\n')

    CLI(net)

    info('*** Stopping network\n')
    net.stop()


if __name__ == '__main__':
    main()
