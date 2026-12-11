"""Fixtures for tests against the fake ZNL20 (design.md D11).

Device tests share one device server per session. Each test gets a fresh
device through the Init command with a new fake, as in pytango-LightField.
"""

import os

import pytest
from tango.test_context import DeviceTestContext

from fakes import FakeZnl, connect
from helpers import FastWorker
from tango_rohdeschwarz_vna.device import RohdeSchwarzVNA
from tango_rohdeschwarz_vna.scpi import CommunicationError

FAKE_RESOURCE = "TCPIP::fake-znl::hislip0"
# Short enough that tests see stale values quickly.
TEST_CACHE_VALIDITY_S = 0.2
ZNL_RESOURCE = os.environ.get("ZNL_RESOURCE", "")


def pytest_collection_modifyitems(config, items):
    """Skip the hardware tests unless ZNL_RESOURCE names an instrument."""
    if ZNL_RESOURCE:
        return
    skip = pytest.mark.skip(reason="set ZNL_RESOURCE to the VISA resource of a ZNL20")
    for item in items:
        if "znl" in item.keywords:
            item.add_marker(skip)


@pytest.fixture
def fake():
    return FakeZnl()


@pytest.fixture
def instrument(fake):
    return connect(fake)


class DeviceSetup:
    """What the next Init of the fake-backed device uses."""

    def __init__(self):
        self.fake: FakeZnl | None = FakeZnl()
        self.properties = {}

    def open(self, resource_name: str):
        if self.fake is None:
            raise CommunicationError(f"cannot reach {resource_name}: no route")
        return connect(self.fake)


@pytest.fixture(scope="session")
def device_server():
    setup = DeviceSetup()

    class FakeRohdeSchwarzVNA(RohdeSchwarzVNA):
        instrument_factory = staticmethod(setup.open)
        worker_class = FastWorker
        cache_validity_s = TEST_CACHE_VALIDITY_S

        def get_device_properties(self, *args, **kwargs):
            # nodb devices have no put_property, so tests override here.
            super().get_device_properties(*args, **kwargs)
            for name, value in setup.properties.items():
                setattr(self, name, value)

    properties = {"visa_resource": FAKE_RESOURCE}
    with DeviceTestContext(
        FakeRohdeSchwarzVNA, properties=properties, process=False
    ) as proxy:
        yield setup, proxy


@pytest.fixture
def start_device(device_server):
    """Return a function that re-initializes the device with a given fake."""
    setup, proxy = device_server

    def start(fake: FakeZnl | None, **properties):
        setup.fake = fake
        setup.properties = properties
        proxy.init()
        return proxy

    return start


@pytest.fixture
def device(fake, start_device):
    return start_device(fake)
