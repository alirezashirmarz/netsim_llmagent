#!/usr/bin/env python3

import time
import sys
from mininet.net import Mininet
from mininet.node import Switch
from mininet.link import TCLink
from mininet.log import setLogLevel, info
from mininet.cli import CLI
from mininet.clean import cleanup

# ========================
#  Linux Bridge Switch
# ========================

class LinuxBridgeSwitch(Switch):
    """
    Simple Linux bridge switch for Mininet.
    Creates a Linux bridge named s1 and attaches its interfaces.
    """

    def start(self, controllers):
        self.cmd("brctl addbr", self.name)
        self.cmd("ip link set", self.name, "up")
        for intf in self.intfs.values():
            if intf.name != "lo":
                self.cmd("brctl addif", self.name, intf)

    def stop(self):
        self.cmd("ip link set", self.name, "down")
        self.cmd("brctl delbr", self.name)
        Switch.stop(self)


# ========================
#  Queue helper functions
# ========================

def set_queue_rate_on_bridge(bridge, iface, rate_mbit):
    """
    Change the rate of the existing netem qdisc on the bridge's iface.
    """
    rate_int = max(1, int(rate_mbit))
    bridge.cmd(
        f"tc qdisc change dev {iface} root handle 1: "
        f"netem rate {rate_int}mbit limit 50"
    )


def parse_backlog_pkts(backlog_line: str) -> int:
    """
    Extract number of packets from a backlog line, e.g.:
      'backlog 74500b 50p requeues 0'
      'backlog  50p 74500b requeues 0'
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


# ========================
#  Traffic: iperf mode
# ========================

def run_iperf_closed_loop(net, h1, h2, s1, bottleneck_if):
    """
    Closed-loop mode with iperf:
      - iperf3 UDP h1 -> h2
      - queue rate on s1-eth2 adapted based on queue state
    """
    iperf_bw = 15  # Mbit/s offered load
    initial_rate = 10.0
    min_rate = 1.0
    max_rate = 50.0
    current_rate = initial_rate

    # Install initial qdisc
    s1.cmd(f"tc qdisc del dev {bottleneck_if} root 2>/dev/null")
    info(f'*** Installing netem rate={initial_rate}mbit, limit=50p on {bottleneck_if}\n')
    s1.cmd(
        f"tc qdisc add dev {bottleneck_if} root handle 1: "
        f"netem rate {int(initial_rate)}mbit limit 50"
    )

    info('*** Queue config on bottleneck:\n')
    info(s1.cmd(f"tc -s qdisc show dev {bottleneck_if}"))

    # iperf server and client
    info(f'*** Starting iperf3 server on h2 (port 5001)\n')
    h2.cmd('iperf3 -s -p 5001 > h2_iperf_server.log 2>&1 &')
    time.sleep(1)

    info(f'*** Starting iperf3 client h1 -> h2 at {iperf_bw}M for 30s\n')
    h1.cmd(
        f'iperf3 -c 10.0.0.2 -u -b {iperf_bw}M -p 5001 -t 30 '
        f'> h1_iperf_client.log 2>&1 &'
    )

    info('*** Closed-loop control: adjust queue rate based on queue state\n')
    info('*** States: pkts<=10 -> 0, >10->1, >15->2, >25->3\n')

    total_duration = 30.0
    interval = 0.5
    end_time = time.time() + total_duration
    sample_id = 0

    while time.time() < end_time:
        out = s1.cmd(f"tc -s qdisc show dev {bottleneck_if} | grep backlog")
        line = out.strip()
        pkts = parse_backlog_pkts(line)
        state = queue_state_from_pkts(pkts)

        old_rate = current_rate

        if state == 1:
            new_rate = current_rate + current_rate * 0.1
            info(f'*** state 1: rate {current_rate:.2f} -> {new_rate:.2f} Mbit\n')
        elif state == 2:
            new_rate = current_rate + current_rate * 0.2
            info(f'*** state 2: rate {current_rate:.2f} -> {new_rate:.2f} Mbit\n')
        elif state == 3:
            new_rate = current_rate + current_rate * 0.3
            info(f'*** state 3: rate {current_rate:.2f} -> {new_rate:.2f} Mbit\n')
        else:
            new_rate = current_rate * 0.9
            info(f'*** state 0: rate {current_rate:.2f} -> {new_rate:.2f} Mbit\n')

        new_rate = max(min_rate, min(max_rate, new_rate))
        if abs(new_rate - old_rate) > 0.01:
            set_queue_rate_on_bridge(s1, bottleneck_if, new_rate)
            current_rate = new_rate

        print(
            f"sample {sample_id:02d}: backlog_line='{line}'  "
            f"pkts={pkts}  state={state}  rate={current_rate:.2f}M"
        )
        sample_id += 1
        time.sleep(interval)

    info('*** Finished iperf closed-loop period.\n')


# ========================
#  Traffic: video mode
# ========================

# Profiles: state -> encoding quality
VIDEO_PROFILES = {
    0: {"name": "P0_high",
        "width": 1920, "height": 1080, "fps": 60,
        "bitrate_k": 8000, "keyint": 60},
    1: {"name": "P1_mid",
        "width": 1280, "height": 720, "fps": 60,
        "bitrate_k": 6000, "keyint": 60},
    2: {"name": "P2_low",
        "width": 1280, "height": 720, "fps": 30,
        "bitrate_k": 3500, "keyint": 30},
    3: {"name": "P3_verylow",
        "width": 854, "height": 480, "fps": 30,
        "bitrate_k": 2000, "keyint": 30},
}


def stop_video_sender(h1):
    # Kill any gst-launch on h1 (sender side only)
    h1.cmd('pkill -f "gst-launch-1.0" 2>/dev/null')


def start_video_sender(h1, profile,
                       src_path="/home/alireza/mycg/CGReplay/server/Forza/%04d.png"):
    """
    Start GStreamer sender on h1 using PNG frames + RTP/H264 over UDP/IPv4.
    """
    w = profile["width"]
    h = profile["height"]
    fps = profile["fps"]
    br = profile["bitrate_k"]
    keyint = profile["keyint"]
    name = profile["name"]

    info(f'*** Starting video sender on h1 with profile {name} '
         f'({w}x{h}@{fps}fps, {br}k, GOP={keyint})\n')

    cmd = (
        'gst-launch-1.0 -v '
        f'multifilesrc location="{src_path}" start-index=1 loop=true '
        f'caps="image/png,framerate={fps}/1" ! '
        'pngdec ! videoconvert ! videoscale ! videorate ! '
        f'video/x-raw,width={w},height={h},framerate={fps}/1 ! '
        f'x264enc tune=zerolatency bitrate={br} speed-preset=veryfast key-int-max={keyint} ! '
        'rtph264pay config-interval=1 pt=96 ! '
        'udpsink host=10.0.0.2 port=5000 '
        '> h1_gst_sender.log 2>&1 &'
    )
    h1.cmd(cmd)

'''
def start_video_receiver(h2):
    """
    Save incoming H.264 into a TS container (easier for live).
    File: VC_Storage/output.ts
    """
    info('*** Starting video receiver on h2 (VC_Storage/output.ts)\n')
    h2.cmd('mkdir -p VC_Storage')

    cmd = (
        'gst-launch-1.0 -v '
        'udpsrc port=5000 '
        'caps="application/x-rtp,media=video,encoding-name=H264,clock-rate=90000,payload=96" ! '
        'rtph264depay ! h264parse ! '
        'mpegtsmux ! '
        'filesink location=VC_Storage/output.ts '
        '> h2_gst_receiver.log 2>&1 &'
    )
    h2.cmd(cmd)
'''


def start_video_receiver(h2):
    """
    Live view + recording:
      - Shows video on screen (autovideosink)
      - Saves H.264 to VC_Storage/output.ts
    """
    info('*** Starting video receiver on h2 (live view + VC_Storage/output.ts)\n')
    h2.cmd('mkdir -p VC_Storage')

    cmd = (
        'gst-launch-1.0 -v '
        'udpsrc port=5000 '
        'caps="application/x-rtp,media=video,encoding-name=H264,clock-rate=90000,payload=96" ! '
        'rtph264depay ! h264parse ! tee name=t '
        't. ! queue ! avdec_h264 ! videoconvert ! autovideosink sync=false '
        't. ! queue ! mpegtsmux ! filesink location=VC_Storage/output.ts '
        '> h2_gst_receiver.log 2>&1 &'
    )
    h2.cmd(cmd)
'''
def start_video_receiver(h2):
    """
    Live view + recording:
      - Shows video on screen (autovideosink)
      - Saves H.264 to VC_Storage/output.ts
    """
    info('*** Starting video receiver on h2 (live view + VC_Storage/output.ts)\n')
    h2.cmd('mkdir -p VC_Storage')

    cmd = (
        'gst-launch-1.0 -v '
        'udpsrc port=5000 '
        'caps="application/x-rtp,media=video,encoding-name=H264,clock-rate=90000,payload=96" ! '
        'rtph264depay ! h264parse ! tee name=t '
        't. ! queue ! avdec_h264 ! videoconvert ! autovideosink sync=false '
        't. ! queue ! mpegtsmux ! filesink location=VC_Storage/output.ts '
        '> h2_gst_receiver.log 2>&1 &'
    )
    h2.cmd(cmd)


def start_video_receiver(h2):
    """
    Live view + recording:
      - Shows video on screen (autovideosink)
      - Saves H.264 to VC_Storage/output.ts
    """
    info('*** Starting video receiver on h2 (live view + VC_Storage/output.ts)\n')
    h2.cmd('mkdir -p VC_Storage')

    cmd = (
        'gst-launch-1.0 -v '
        'udpsrc port=5000 '
        'caps="application/x-rtp,media=video,encoding-name=H264,clock-rate=90000,payload=96" ! '
        'rtph264depay ! h264parse ! tee name=t '
        't. ! queue ! avdec_h264 ! videoconvert ! autovideosink sync=false '
        't. ! queue ! mpegtsmux ! filesink location=VC_Storage/output.ts '
        '> h2_gst_receiver.log 2>&1 &'
    )
    h2.cmd(cmd)

'''

def run_video_closed_loop(net, h1, h2, s1, bottleneck_if):
    """
    Video mode:
      - PNG -> H264 -> RTP/UDP from h1 to h2
      - Queue rate ADAPTIVE (starts small) + queue-state-based profile switching
    """
    # --- Rate control parameters ---
    base_rate = 2.0   # initial Mbit bottleneck
    min_rate = 0.5
    max_rate = 50.0
    current_rate = base_rate

    # Install initial qdisc
    s1.cmd(f"tc qdisc del dev {bottleneck_if} root 2>/dev/null")
    info(f'*** Installing netem rate={base_rate}mbit, limit=50p on {bottleneck_if}\n')
    s1.cmd(
        f"tc qdisc add dev {bottleneck_if} root handle 1: "
        f"netem rate {int(base_rate)}mbit limit 50"
    )

    info('*** Queue config on bottleneck (video mode):\n')
    info(s1.cmd(f"tc -s qdisc show dev {bottleneck_if}"))

    # Start receiver first, then sender
    start_video_receiver(h2)

    current_state = 0
    current_profile = VIDEO_PROFILES[current_state]
    stop_video_sender(h1)
    start_video_sender(h1, current_profile)

    info('*** Video closed-loop: adapting encoder profile AND queue rate to queue state\n')
    total_duration = 60.0
    interval = 1.0
    end_time = time.time() + total_duration
    sample_id = 0

    while time.time() < end_time:
        out = s1.cmd(f"tc -s qdisc show dev {bottleneck_if} | grep backlog")
        line = out.strip()
        pkts = parse_backlog_pkts(line)
        state = queue_state_from_pkts(pkts)

        # 1) Profile adaptation (same as before)
        if state != current_state:
            info(f'*** Queue state changed {current_state} -> {state}, switching profile\n')
            current_state = state
            profile = VIDEO_PROFILES.get(state, VIDEO_PROFILES[3])
            stop_video_sender(h1)
            start_video_sender(h1, profile)

        # 2) Rate control adaptation (your rule)
        old_rate = current_rate
        if state == 1:
            new_rate = current_rate + current_rate * 0.1
            info(f'*** [video] state 1: rate {current_rate:.2f} -> {new_rate:.2f} Mbit\n')
        elif state == 2:
            new_rate = current_rate + current_rate * 0.2
            info(f'*** [video] state 2: rate {current_rate:.2f} -> {new_rate:.2f} Mbit\n')
        elif state == 3:
            new_rate = current_rate + current_rate * 0.3
            info(f'*** [video] state 3: rate {current_rate:.2f} -> {new_rate:.2f} Mbit\n')
        else:
            new_rate = current_rate * 0.9
            info(f'*** [video] state 0: rate {current_rate:.2f} -> {new_rate:.2f} Mbit\n')

        new_rate = max(min_rate, min(max_rate, new_rate))
        if abs(new_rate - old_rate) > 0.01:
            set_queue_rate_on_bridge(s1, bottleneck_if, new_rate)
            current_rate = new_rate

        print(
            f"sample {sample_id:02d}: backlog_line='{line}'  "
            f"pkts={pkts}  state={state}  "
            f"profile={VIDEO_PROFILES[current_state]['name']}  "
            f"rate={current_rate:.2f}M"
        )
        sample_id += 1
        time.sleep(interval)

    info('*** Finished video closed-loop period.\n')


# ========================
#  Main
# ========================

def main():
    cleanup()
    setLogLevel('info')

    # Choose traffic type: iperf or video
    traffic_mode = 'video'
    if len(sys.argv) > 1 and sys.argv[1] in ('iperf', 'video'):
        traffic_mode = sys.argv[1]

    info(f'*** Traffic mode selected: {traffic_mode}\n')

    info('*** Creating topology: h1 -- s1(LinuxBridge) -- h2\n')
    net = Mininet(controller=None, switch=LinuxBridgeSwitch, link=TCLink)

    h1 = net.addHost('h1', ip='10.0.0.1/24')  # sender
    h2 = net.addHost('h2', ip='10.0.0.2/24')  # receiver
    s1 = net.addSwitch('s1')

    net.addLink(h1, s1)
    net.addLink(s1, h2)

    net.start()
    time.sleep(1)

    bottleneck_if = 's1-eth2'  # towards h2
    info(f'*** Bottleneck interface: {bottleneck_if}\n')

    info('*** Testing ping h1 -> h2\n')
    info(h1.cmd('ping -c 2 10.0.0.2'))

    if traffic_mode == 'iperf':
        run_iperf_closed_loop(net, h1, h2, s1, bottleneck_if)
    else:
        run_video_closed_loop(net, h1, h2, s1, bottleneck_if)

    info('*** Entering Mininet CLI (you can inspect tc, logs, etc.)\n')
    info('*** Example: s1 tc -s qdisc show dev s1-eth2\n')
    CLI(net)
    net.stop()


if __name__ == '__main__':
    main()
