"""Map a USB serial number to the callout device macOS created for it.

macOS names the node after the interface (``cu.usbmodem2101``), never after the
serial number, and the two facts live on different registry objects: the serial
sits on the ``IOUSBHostDevice`` node, ``IOCalloutDevice`` on the
``IOSerialBSDClient`` service below its interface. ``ioreg`` prints a matched
object together with its ancestors, so the serial is always somewhere *above*
the callout property, never beside it in the same printed block.

The mapping is therefore a walk up the printed tree: a node is accepted only
when the serial property belongs to it or to one of its printed ancestors. Two
devices with unrelated serial numbers can never be confused, and there is no
fallback to "the only usbmodem node" - a renamed node would hand this tool
another device's bytes under this device's name.

``ioreg -p IOUSB`` cannot answer this question at all: that plane is the USB
device tree and carries no ``IOSerialBSDClient`` properties, which is why this
module reads the ``IOService`` plane and filters it by class.
"""

import os
import re
import subprocess

SERIAL = 'ShengXnuUsbDebug'

_TIMEOUT = 30
_NODE = re.compile(r'^((?:[ |]{2})*)\+-o ')
_CALLOUT = re.compile(r'"IOCalloutDevice" = "([^"]+)"')


def _tree(report):
    """Split ioreg output into (depth, lines) nodes, parents before children.

    A property line belongs to the node opened most recently above it, which is
    how ioreg prints them, so a single forward pass is enough.
    """
    nodes = []
    for line in report.splitlines():
        match = _NODE.match(line)
        if match:
            nodes.append([len(match.group(1)) // 2, []])
        elif nodes:
            nodes[-1][1].append(line)
    return nodes


def _parents(nodes):
    """For each node, the index of its nearest enclosing node or None."""
    parents = []
    stack = []
    for index, (depth, _) in enumerate(nodes):
        while stack and stack[-1][0] >= depth:
            stack.pop()
        parents.append(stack[-1][1] if stack else None)
        stack.append((depth, index))
    return parents


def serial_nodes(serial=SERIAL, report=None, exists=os.path.exists):
    """Callout paths whose device, or one of its ancestors, carries `serial`."""
    if report is None:
        try:
            report = subprocess.run(
                ['ioreg', '-p', 'IOService', '-w', '0', '-l',
                 '-c', 'IOSerialBSDClient'],
                capture_output=True, text=True, timeout=_TIMEOUT).stdout
        except (OSError, subprocess.SubprocessError):
            return []
    wanted = '"USB Serial Number" = "%s"' % serial
    nodes = _tree(report)
    parents = _parents(nodes)
    found = []
    for index, (_, lines) in enumerate(nodes):
        path = None
        for line in lines:
            match = _CALLOUT.search(line)
            if match:
                path = match.group(1)
        if path is None:
            continue
        walk, carried = index, False
        while walk is not None and not carried:
            carried = wanted in '\n'.join(nodes[walk][1])
            walk = parents[walk]
        if carried and path not in found:
            found.append(path)
    return [path for path in found if exists(path)]

