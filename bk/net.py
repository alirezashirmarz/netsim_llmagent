from mininet.net import Mininet
#from mininet.node import Controller, OVSSwitch
from mininet.link import TCLink
from mininet.log import setLogLevel, info
from mininet.cli import CLI
from mininet.node import OVSController, OVSSwitch # Option1 (OVSController)

# from mininet.node import OVSSwitch # option2: No controller
# from mininet.node import RemoteController, OVSSwitch # option3: Remote controller

def run():
    #net = Mininet(controller=Controller, switch=OVSSwitch, link=TCLink)
    net = Mininet(controller=OVSController, switch=OVSSwitch, link=TCLink) # Option1 (OVSController)
    #net = Mininet(controller=None, switch=OVSSwitch, link=TCLink)
    #net = Mininet(controller=RemoteController, switch=OVSSwitch, link=TCLink) # option3: Remote controller

    info('*** Adding controller\n')
    #c0 = net.addController('c0')
    c0 = net.addController('c0')   # # Option1 (OVSController): now uses ovs-controller, which you have with Open vSwitch
    # c0 = net.addController('c0', controller=RemoteController, ip='127.0.0.1', port=6653) option3: Remote controller


    # option2: No controller
    '''
    s1 = net.addSwitch('s1', failMode='standalone')
    # ❌ Remove this line:
    # c0 = net.addController('c0')
    '''

    info('*** Adding hosts\n')
    h1 = net.addHost('h1', ip='10.0.0.1/24')
    h2 = net.addHost('h2', ip='10.0.0.2/24')

    info('*** Adding switch\n')
    s1 = net.addSwitch('s1')

    info('*** Creating links\n')
    # Access links (non-bottleneck)
    net.addLink(h1, s1, bw=100, delay='1ms')
    net.addLink(h2, s1, bw=100, delay='1ms')

    # If you want a specific bottleneck, you can later limit s1->h2 with tc.

    info('*** Starting network\n')
    net.build()
    c0.start()
    s1.start([c0])

    info('*** Network is up. You can run CLI now.\n')
    CLI(net)

    info('*** Stopping network\n')
    net.stop()

if __name__ == '__main__':
    setLogLevel('info')
    run()