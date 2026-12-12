from datetime import timedelta

from django.test import SimpleTestCase
from django.utils import timezone

from inventory.booking_utils import (
    expand_booking_slots,
    get_booking_schedule_end,
    validate_alternative_slots,
)


class AlternativeSlotRangeTests(SimpleTestCase):
    def test_empty_to_date_expands_to_single_day(self):
        date = timezone.localdate().isoformat()
        slots = [{
            "isPrimary": True,
            "fromDate": date,
            "toDate": "",
            "start": f"{date}T09:00",
            "end": f"{date}T10:00",
        }]

        intervals = expand_booking_slots(
            f"{date}T09:00",
            f"{date}T10:00",
            slots,
        )

        self.assertEqual(len(intervals), 1)
        self.assertEqual(timezone.localtime(intervals[0][0]).date().isoformat(), date)

    def test_date_range_expands_inclusively(self):
        first_date = timezone.localdate()
        last_date = first_date + timedelta(days=2)
        first_value = first_date.isoformat()
        last_value = last_date.isoformat()
        slots = [{
            "isPrimary": True,
            "fromDate": first_value,
            "toDate": last_value,
            "start": f"{first_value}T09:00",
            "end": f"{first_value}T10:00",
        }]

        intervals = expand_booking_slots(
            f"{first_value}T09:00",
            f"{first_value}T10:00",
            slots,
        )

        self.assertEqual(len(intervals), 3)
        self.assertEqual(
            [timezone.localtime(start).date() for start, _ in intervals],
            [first_date + timedelta(days=offset) for offset in range(3)],
        )

    def test_primary_and_additional_slot_ranges_expand(self):
        first_date = timezone.localdate()
        second_date = first_date + timedelta(days=1)
        third_date = first_date + timedelta(days=2)
        first_value = first_date.isoformat()
        second_value = second_date.isoformat()
        third_value = third_date.isoformat()
        slots = [
            {
                "isPrimary": True,
                "fromDate": first_value,
                "toDate": second_value,
                "start": f"{first_value}T09:00",
                "end": f"{first_value}T10:00",
            },
            {
                "fromDate": third_value,
                "toDate": third_value,
                "start": f"{third_value}T11:00",
                "end": f"{third_value}T12:00",
            },
        ]

        intervals = expand_booking_slots(
            f"{first_value}T09:00",
            f"{first_value}T10:00",
            slots,
        )

        self.assertEqual(len(intervals), 3)
        self.assertEqual(
            [timezone.localtime(start).date() for start, _ in intervals],
            [first_date, second_date, third_date],
        )

    def test_existing_datetime_schedule_remains_continuous(self):
        first_date = timezone.localdate()
        last_date = first_date + timedelta(days=2)
        first_value = first_date.isoformat()
        last_value = last_date.isoformat()

        intervals = expand_booking_slots(
            f"{first_value}T09:00",
            f"{last_value}T10:00",
            [],
        )

        self.assertEqual(len(intervals), 1)
        self.assertEqual(timezone.localtime(intervals[0][0]).date(), first_date)
        self.assertEqual(timezone.localtime(intervals[0][1]).date(), last_date)

    def test_schedule_end_uses_range_to_date(self):
        first_date = timezone.localdate()
        last_date = first_date + timedelta(days=2)
        first_value = first_date.isoformat()
        last_value = last_date.isoformat()
        booking = type("BookingStub", (), {
            "start_datetime": f"{first_value}T09:00",
            "end_datetime": f"{first_value}T10:00",
            "alternative_slots": [{
                "isPrimary": True,
                "fromDate": first_value,
                "toDate": last_value,
                "start": f"{first_value}T09:00",
                "end": f"{first_value}T10:00",
            }],
        })()

        schedule_end = get_booking_schedule_end(booking)

        self.assertEqual(timezone.localtime(schedule_end).date(), last_date)
        self.assertEqual(timezone.localtime(schedule_end).time().hour, 10)

    def test_to_date_before_from_date_is_rejected(self):
        first_date = timezone.localdate()
        previous_date = first_date - timedelta(days=1)
        first_value = first_date.isoformat()
        slot = {
            "isPrimary": True,
            "fromDate": first_value,
            "toDate": previous_date.isoformat(),
            "start": f"{first_value}T09:00",
            "end": f"{first_value}T10:00",
        }

        with self.assertRaisesMessage(ValueError, "To Date must be on or after From Date."):
            validate_alternative_slots(
                f"{first_value}T09:00",
                f"{first_value}T10:00",
                [slot],
            )

    def test_past_from_date_is_rejected_but_today_is_allowed(self):
        today = timezone.localdate()
        past_date = (today - timedelta(days=1)).isoformat()
        today_value = today.isoformat()
        with self.assertRaisesMessage(ValueError, "From Date and To Date cannot be in the past."):
            validate_alternative_slots(
                f"{past_date}T09:00",
                f"{past_date}T10:00",
                [{
                    "isPrimary": True,
                    "fromDate": past_date,
                    "toDate": past_date,
                    "start": f"{past_date}T09:00",
                    "end": f"{past_date}T10:00",
                }],
            )

        validate_alternative_slots(
            f"{today_value}T09:00",
            f"{today_value}T10:00",
            [{
                "isPrimary": True,
                "fromDate": today_value,
                "toDate": today_value,
                "start": f"{today_value}T09:00",
                "end": f"{today_value}T10:00",
            }],
        )
