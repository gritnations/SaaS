"""The online switch on a service, against a real database."""

import os

import pytest
from test_manage_postgres import URL_ENV, World, world  # noqa: F401

from booking.owner import OwnerServiceRecord, ServiceChanges

pytestmark = pytest.mark.skipif(not os.environ.get(URL_ENV), reason=f"{URL_ENV} is not set")


def test_a_service_is_not_online_until_the_owner_says_so(world: World) -> None:  # noqa: F811
    """The switch starts off, can be turned on, and survives a change that does not mention it."""
    assert [s.online for s in world.owners.services(world.owner, world.slug)] == [False]
    assert world.owners.update_service(world.owner, world.slug, "hour", ServiceChanges(online=True)).online
    assert world.owners.update_service(world.owner, world.slug, "hour", ServiceChanges(name="Hour")).online
    assert not world.owners.update_service(world.owner, world.slug, "hour", ServiceChanges(online=False)).online


def test_a_new_service_can_start_online(world: World) -> None:  # noqa: F811
    """The switch is stored when the service is created."""
    record = OwnerServiceRecord(
        slug="call", name="Call", duration_minutes=30, price_minor=0, active=True, sort_order=1, online=True
    )
    assert world.owners.create_service(world.owner, world.slug, record).online
