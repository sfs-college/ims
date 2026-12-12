import io
import json
import os
import re
from datetime import datetime, timedelta
from django.utils.dateparse import parse_date, parse_datetime

import pdfplumber
from django.utils import timezone


def room_label_sort_key(label):
    raw = (label or "").strip().lower()
    parts = re.findall(r"\d+|[a-z]+", raw)
    if not parts:
        return ((2, raw),)
    key = []
    for part in parts:
        if part.isdigit():
            key.append((0, int(part)))
        else:
            key.append((1, part))
    return tuple(key)


def sort_rooms_iterable(rooms):
    return sorted(
        rooms,
        key=lambda room: (
            room_label_sort_key(getattr(room, "label", "")),
            (getattr(room, "room_name", "") or "").lower(),
            getattr(room, "pk", 0) or 0,
        ),
    )


def get_booking_rooms(instance):
    rooms = []

    if hasattr(instance, "rooms"):
        try:
            rooms = list(instance.rooms.all())
        except Exception:
            rooms = []

    primary_room = getattr(instance, "room", None)
    if primary_room and all(getattr(room, "pk", None) != primary_room.pk for room in rooms):
        rooms.append(primary_room)

    deduped = []
    seen = set()
    for room in rooms:
        room_id = getattr(room, "pk", None)
        if room_id in seen:
            continue
        seen.add(room_id)
        deduped.append(room)

    return sort_rooms_iterable(deduped)


def get_primary_room(instance):
    rooms = get_booking_rooms(instance)
    return rooms[0] if rooms else getattr(instance, "room", None)


def format_room_display(room):
    if not room:
        return "—"
    label = (getattr(room, "label", "") or "").strip()
    room_name = (getattr(room, "room_name", "") or "").strip()
    if label and room_name:
        return f"{label} - {room_name}"
    return label or room_name or "—"


def format_room_list(rooms_or_instance):
    if isinstance(rooms_or_instance, (list, tuple)):
        rooms = sort_rooms_iterable(list(rooms_or_instance))
    else:
        rooms = get_booking_rooms(rooms_or_instance)
    if not rooms:
        return "—"
    return ", ".join(format_room_display(room) for room in rooms)


def format_booking_details(rooms_or_instance, faculty_name, start_dt, end_dt, purpose, department=None):
    rooms_list = format_room_list(rooms_or_instance)
    
    # Check if instance is a model with parsed_alternative_slots
    alt_slots = []
    if hasattr(rooms_or_instance, 'parsed_alternative_slots'):
        alt_slots = rooms_or_instance.parsed_alternative_slots
    
    sl = timezone.localtime(start_dt)
    el = timezone.localtime(end_dt)
    
    primary_range = get_primary_slot_range(rooms_or_instance)
    if alt_slots or primary_range:
        primary_date_text = format_slot_date_range(*primary_range) if primary_range else sl.strftime('%d %b %Y')
        slots_str_list = [f"\n               Slot 1: {primary_date_text}, {sl.strftime('%I:%M %p')} – {el.strftime('%I:%M %p')}"]
        for i, slot in enumerate(alt_slots, 2):
            ssl = timezone.localtime(slot['start'])
            sel = timezone.localtime(slot['end'])
            slot_date_text = format_slot_date_range(slot.get('fromDate'), slot.get('toDate')) if slot.get('fromDate') else ssl.strftime('%d %b %Y')
            slots_str_list.append(f"\n               Slot {i}: {slot_date_text}, {ssl.strftime('%I:%M %p')} – {sel.strftime('%I:%M %p')}")
        date_time_str = "".join(slots_str_list)
    else:
        date_time_str = f"{sl.strftime('%A, %d %B %Y')}, {sl.strftime('%I:%M %p')} – {el.strftime('%I:%M %p')}"
        
    details = (
        f"\n  Room(s)    : {rooms_list}"
        f"\n  Faculty    : {faculty_name}"
        f"\n  Schedule   : {date_time_str}"
        f"\n  Purpose    : {purpose or '—'}"
    )
    if department is not None:
        details += f"\n  Department : {department or '—'}"
    return details


def _slot_date(value, fallback):
    if not value:
        return fallback
    parsed = parse_date(str(value))
    if parsed is None:
        raise ValueError(f"Invalid slot date: {value}")
    return parsed


def _slot_datetime(value):
    if isinstance(value, datetime):
        if timezone.is_naive(value):
            return timezone.make_aware(value)
        return value
    parsed = parse_datetime(value) if value else None
    if parsed is None:
        raise ValueError("Alternative slots must include valid start and end times.")
    if timezone.is_naive(parsed):
        parsed = timezone.make_aware(parsed)
    return parsed


def expand_slot_range(start, end, from_date=None, to_date=None):
    """Return one datetime interval per inclusive calendar date in a slot."""
    start_dt = _slot_datetime(start)
    end_dt = _slot_datetime(end)
    if not from_date and not to_date:
        if end_dt <= start_dt:
            raise ValueError("End Time must be after Start Time.")
        return [(start_dt, end_dt)]

    first_date = _slot_date(from_date, timezone.localtime(start_dt).date())
    last_date = _slot_date(to_date, first_date)
    if last_date < first_date:
        raise ValueError("To Date must be on or after From Date.")

    start_time = timezone.localtime(start_dt).time()
    end_time = timezone.localtime(end_dt).time()
    intervals = []
    current_date = first_date
    while current_date <= last_date:
        interval_start = timezone.make_aware(datetime.combine(current_date, start_time))
        interval_end = timezone.make_aware(datetime.combine(current_date, end_time))
        if interval_end <= interval_start:
            raise ValueError("End Time must be after Start Time.")
        intervals.append((interval_start, interval_end))
        current_date += timedelta(days=1)
    return intervals


def parse_alternative_slots(value):
    if not value:
        return []
    try:
        slots = json.loads(value) if isinstance(value, str) else value
    except (TypeError, json.JSONDecodeError) as exc:
        raise ValueError("Alternative slots are not valid JSON.") from exc
    if not isinstance(slots, list):
        raise ValueError("Alternative slots must be a list.")
    if any(not isinstance(slot, dict) for slot in slots):
        raise ValueError("Each alternative slot must be an object.")
    return slots


def expand_booking_slots(start, end, alternative_slots):
    """Expand the primary booking and all alternative slots into daily intervals."""
    alt_slots = parse_alternative_slots(alternative_slots)
    primary_metadata = next((slot for slot in alt_slots if slot.get("isPrimary")), {})
    intervals = expand_slot_range(
        start,
        end,
        primary_metadata.get("fromDate"),
        primary_metadata.get("toDate"),
    )
    for slot in alt_slots:
        if slot.get("isPrimary"):
            continue
        intervals.extend(expand_slot_range(
            slot.get("start"),
            slot.get("end"),
            slot.get("fromDate"),
            slot.get("toDate"),
        ))
    return intervals


def get_booking_schedule_end(instance):
    intervals = expand_booking_slots(
        instance.start_datetime,
        instance.end_datetime,
        instance.alternative_slots,
    )
    return max(interval_end for _, interval_end in intervals)


def validate_alternative_slots(start, end, value):
    """Validate range dates and times, returning the parsed slots."""
    slots = parse_alternative_slots(value)
    if not slots:
        raise ValueError("Please add at least one alternative date and time slot.")
    primary_slots = [slot for slot in slots if slot.get("isPrimary")]
    if len(primary_slots) > 1 or (primary_slots and slots[0] is not primary_slots[0]):
        raise ValueError("The first alternative slot must be the only primary slot.")
    if primary_slots and start and end:
        primary = primary_slots[0]
        primary_start = _slot_datetime(primary.get("start"))
        primary_end = _slot_datetime(primary.get("end"))
        submitted_start = _slot_datetime(start)
        submitted_end = _slot_datetime(end)
        if primary_start != submitted_start or primary_end != submitted_end:
            raise ValueError("The primary alternative slot does not match the submitted booking time.")
    today = timezone.localdate()
    for slot in slots:
        slot_start = _slot_datetime(slot.get("start"))
        slot_end = _slot_datetime(slot.get("end"))
        first_date = _slot_date(slot.get("fromDate"), timezone.localtime(slot_start).date())
        last_date = _slot_date(slot.get("toDate"), first_date)
        if last_date < first_date:
            raise ValueError("To Date must be on or after From Date.")
        if first_date < today or last_date < today:
            raise ValueError("From Date and To Date cannot be in the past.")
        if timezone.localtime(slot_start).time() >= timezone.localtime(slot_end).time():
            raise ValueError("End Time must be after Start Time.")
    return slots


def get_primary_slot_range(instance):
    """Return the primary slot's date range metadata, if it was submitted."""
    try:
        slots = parse_alternative_slots(getattr(instance, "alternative_slots", "[]"))
    except ValueError:
        return None
    primary = next((slot for slot in slots if slot.get("isPrimary")), None)
    if not primary:
        return None
    return (
        parse_date(primary["fromDate"]) if primary.get("fromDate") else None,
        parse_date(primary["toDate"]) if primary.get("toDate") else None,
    )


def format_slot_date_range(from_date, to_date):
    first = parse_date(str(from_date)) if from_date else None
    last = parse_date(str(to_date)) if to_date else first
    if first is None or last is None:
        return str(from_date or to_date or "")
    first_text = first.strftime("%d %b %Y")
    return first_text if first == last else f"{first_text} – {last.strftime('%d %b %Y')}"


def _extract_docx_blocks(raw_bytes):
    import docx
    from docx.oxml.ns import qn
    import docx.table

    doc = docx.Document(io.BytesIO(raw_bytes))
    blocks = []
    for block in doc.element.body:
        tag = block.tag.split("}")[-1] if "}" in block.tag else block.tag
        if tag == "p":
            text = "".join(node.text or "" for node in block.iter() if node.tag == qn("w:t")).strip()
            if text:
                blocks.append({"type": "paragraph", "text": text})
        elif tag == "tbl":
            table = docx.table.Table(block, doc)
            rows = [[cell.text.strip() for cell in row.cells] for row in table.rows]
            if any(any(cell for cell in row) for row in rows):
                blocks.append({"type": "table", "rows": rows})
    return blocks


def _extract_pdf_blocks(raw_bytes):
    blocks = []
    with pdfplumber.open(io.BytesIO(raw_bytes)) as pdf:
        for page in pdf.pages:
            # Detect tables on this page to exclude their bounding boxes from text extraction
            tables = page.find_tables()
            bboxes = [table.bbox for table in tables]

            def not_within_bboxes(obj):
                """Check if the object is NOT in any of the table's bbox."""
                if "top" not in obj or "bottom" not in obj or "x0" not in obj or "x1" not in obj:
                    return True
                v_mid = (obj["top"] + obj["bottom"]) / 2
                h_mid = (obj["x0"] + obj["x1"]) / 2
                for bbox in bboxes:
                    x0, top, x1, bottom = bbox
                    if (h_mid >= x0) and (h_mid < x1) and (v_mid >= top) and (v_mid < bottom):
                        return False
                return True

            if bboxes:
                # Filter out elements inside the table boundary
                filtered_page = page.filter(not_within_bboxes)
                page_text = (filtered_page.extract_text() or "").strip()
            else:
                page_text = (page.extract_text() or "").strip()

            if page_text:
                for paragraph in [part.strip() for part in re.split(r"\n\s*\n", page_text) if part.strip()]:
                    blocks.append({"type": "paragraph", "text": paragraph})

            raw_tables = page.extract_tables() or []
            for table in raw_tables:
                rows = []
                for row in table or []:
                    cleaned = [("" if cell is None else str(cell).strip()) for cell in row]
                    if any(cleaned):
                        rows.append(cleaned)
                if rows:
                    blocks.append({"type": "table", "rows": rows})
    return blocks


def extract_requirement_blocks_from_field(file_field):
    if not file_field or not getattr(file_field, "name", ""):
        return []

    name = file_field.name
    extension = os.path.splitext(name)[1].lower()
    file_field.seek(0)
    raw = file_field.read()

    if extension == ".pdf":
        return _extract_pdf_blocks(raw)
    return _extract_docx_blocks(raw)


def requirement_blocks_to_plain_text(blocks):
    lines = []
    for block in blocks or []:
        if block.get("type") == "paragraph":
            text = (block.get("text") or "").strip()
            if text:
                lines.append(text)
        elif block.get("type") == "table":
            for row in block.get("rows") or []:
                row_text = " | ".join((cell or "").strip() for cell in row if (cell or "").strip())
                if row_text:
                    lines.append(row_text)
    return "\n".join(lines).strip()


def get_requirements_payload(obj):
    inline_text = (getattr(obj, "requirements_text", "") or "").strip()
    if inline_text:
        return {
            "kind": "text",
            "title": "Requirements",
            "plain_text": inline_text,
            "blocks": [{"type": "paragraph", "text": inline_text}],
            "filename": None,
        }

    file_field = getattr(obj, "requirements_doc", None)
    if not file_field or not getattr(file_field, "name", ""):
        return {
            "kind": "none",
            "title": "Requirements",
            "plain_text": "",
            "blocks": [],
            "filename": None,
        }

    try:
        blocks = extract_requirement_blocks_from_field(file_field)
        plain_text = requirement_blocks_to_plain_text(blocks)
        return {
            "kind": "document",
            "title": "Requirements Document",
            "plain_text": plain_text,
            "blocks": blocks,
            "filename": file_field.name.split("/")[-1],
        }
    except Exception:
        return {
            "kind": "document",
            "title": "Requirements Document",
            "plain_text": "",
            "blocks": [],
            "filename": file_field.name.split("/")[-1],
        }


def check_slots_conflict(selected_rooms, slots, exclude_booking_pk=None, exclude_request_pk=None):
    from django.db.models import Q
    from inventory.models import RoomBooking, RoomBookingRequest

    def overlaps(s1_start, s1_end, s2_start, s2_end):
        return s1_start < s2_end and s2_start < s1_end

    # Check self-overlap in slots
    for i in range(len(slots)):
        for j in range(i + 1, len(slots)):
            if overlaps(slots[i][0], slots[i][1], slots[j][0], slots[j][1]):
                return f"Duplicate or overlapping slots detected in your request: {slots[i][0].strftime('%d %b %Y, %I:%M %p')} overlaps with {slots[j][0].strftime('%d %b %Y, %I:%M %p')}."

    # Fetch active bookings for these rooms
    bookings = RoomBooking.objects.filter(
        Q(room__in=selected_rooms) | Q(rooms__in=selected_rooms)
    ).exclude(status='cancelled')
    if exclude_booking_pk:
        bookings = bookings.exclude(pk=exclude_booking_pk)

    # Fetch pending requests for these rooms
    requests = RoomBookingRequest.objects.filter(
        Q(room__in=selected_rooms) | Q(rooms__in=selected_rooms),
        status='pending'
    )
    if exclude_request_pk:
        requests = requests.exclude(pk=exclude_request_pk)

    for b in bookings:
        b_slots = expand_booking_slots(
            b.start_datetime,
            b.end_datetime,
            b.alternative_slots,
        )
        
        for s_start, s_end in slots:
            for b_start, b_end in b_slots:
                if overlaps(s_start, s_end, b_start, b_end):
                    return f"Room is already booked for slot {s_start.strftime('%d %b %Y, %I:%M %p')} to {s_end.strftime('%I:%M %p')}."

    for r in requests:
        r_slots = expand_booking_slots(
            r.start_datetime,
            r.end_datetime,
            r.alternative_slots,
        )
        
        for s_start, s_end in slots:
            for r_start, r_end in r_slots:
                if overlaps(s_start, s_end, r_start, r_end):
                    return f"Room has a pending request for slot {s_start.strftime('%d %b %Y, %I:%M %p')} to {s_end.strftime('%I:%M %p')}."

    return None
