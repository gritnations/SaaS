"""Adding up busy times. These run without a database."""

from datetime import time

from booking.owner import busy_times


def test_counts_are_added_up_and_open_means_a_whole_hour_inside_a_block() -> None:
    """Half hours at the edges of a block are not open, and a booked hour outside the blocks is still listed."""
    days, hours = busy_times(
        [(1, 9, 2), (1, 17, 1), (6, 9, 3)],
        [(1, time(9, 30), time(12, 30)), (3, time(14, 0), time(15, 0))],
    )
    assert [day.bookings for day in days] == [0, 3, 0, 0, 0, 0, 3]
    assert [day.weekday for day in days if day.open] == [1, 3]
    assert [(hour.hour, hour.open, hour.bookings) for hour in hours] == [
        (9, False, 5),
        (10, True, 0),
        (11, True, 0),
        (14, True, 0),
        (17, False, 1),
    ]


def test_no_bookings_and_no_working_hours_give_seven_empty_days() -> None:
    """The weekdays are always all there; there are no hours to list."""
    days, hours = busy_times([], [])
    assert [(day.open, day.bookings) for day in days] == [(False, 0)] * 7
    assert hours == ()
