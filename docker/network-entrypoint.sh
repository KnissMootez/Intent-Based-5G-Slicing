#!/bin/sh
# Open vSwitch has to run before Mininet can build anything.
set -e
/usr/share/openvswitch/scripts/ovs-ctl start --system-id=random >/dev/null
exec "$@"
