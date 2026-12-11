"""The README example client runs against the device with a fake instrument."""

import re
import threading
from pathlib import Path

from tango import DevState

from helpers import wait_until

README = Path(__file__).parents[1] / "README.md"
PROXY_LINE = 'vna = tango.DeviceProxy("lab/vna/1")'


def readme_example() -> str:
    """The first Python block of the README's Measurements section."""
    section = README.read_text().split("## Measurements", 1)[1]
    return re.search(r"```python\n(.*?)```", section, re.DOTALL).group(1)


def sweep_while_measuring(fake, stop: threading.Event):
    while not stop.wait(0.005):
        if fake.is_sweeping:
            fake.advance_sweeps(1)


def test_example_client(fake, device, capsys):
    code = readme_example()
    assert PROXY_LINE in code
    stop = threading.Event()
    sweeper = threading.Thread(target=sweep_while_measuring, args=(fake, stop))
    sweeper.start()
    try:
        exec(code.replace(PROXY_LINE, "vna = device"), {"device": device})
    finally:
        stop.set()
        sweeper.join()
    assert "pass 10 of 10" in capsys.readouterr().out
    wait_until(lambda: device.state() == DevState.ON)
    assert device.passes_done == 10
