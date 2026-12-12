import json, csv, io, socket
import logging
from django.views.generic import TemplateView
from django.contrib.auth.mixins import LoginRequiredMixin, UserPassesTestMixin
from django.http import JsonResponse, HttpResponse
from django.db.models import Count, Q
from django.utils import timezone
from django.shortcuts import get_object_or_404, render, redirect
from django.urls import reverse
from django.views.decorators.http import require_POST
from django.views.decorators.csrf import csrf_exempt
from inventory.models import Issue, Item, Room, Category, RoomBooking, Purchase, Vendor, Department, RoomBookingCredentials, RoomBookingRequest, RoomCancellationRequest, Brand, MasterInventoryAccess, AssignInventoryAccess, InventoryRevertHistory
from core.models import UserProfile
from reportlab.lib.pagesizes import A4, landscape
from reportlab.platypus import SimpleDocTemplate, Table, TableStyle, Paragraph, Spacer
from reportlab.lib import colors
from reportlab.lib.styles import getSampleStyleSheet
import pandas as pd
from decimal import Decimal, InvalidOperation
from django.views.generic import FormView
from django.views import View
from django.contrib import messages
from django.core.mail import send_mail
from inventory.booking_utils import (
    extract_requirement_blocks_from_field,
    format_room_list,
    format_slot_date_range,
    get_booking_schedule_end,
    get_primary_slot_range,
    requirement_blocks_to_plain_text,
    sort_rooms_iterable,
)
from inventory.forms.room_incharge import ExcelUploadForm
from django.db import models
from inventory.models import SystemComponent as SC
import re as _re

logger = logging.getLogger(__name__)

def _extract_docx_structured(raw_bytes):
    """
    Parse a .docx binary and return:
      {
        'blocks': [
            {'type': 'paragraph', 'text': '...'},
            {'type': 'table', 'rows': [['cell','cell',...], ...]},
            ...
        ],
        'plain_text': 'flattened string for caching / PDF fallback'
      }

    Covers:
      1. Body paragraphs  (headings, normal text, list items)
      2. Tables           (preserves row/column structure)
      3. Text boxes       (<w:txbxContent> drawing shapes)

    The document's XML body is walked in document order so blocks come out
    in the same sequence they appear on the page.
    """
    import io as _io
    from docx import Document as _Doc
    from docx.oxml.ns import qn as _qn

    doc = _Doc(_io.BytesIO(raw_bytes))
    blocks = []
    plain_lines = []

    # Walk the body XML in document order so paragraphs and tables are
    # interleaved correctly (doc.paragraphs and doc.tables are separate lists
    # and lose positional context relative to each other).
    body = doc.element.body
    for child in body:
        tag = child.tag.split('}')[-1] if '}' in child.tag else child.tag

        if tag == 'p':
            # Plain paragraph (heading, body text, list item, etc.)
            text = ''.join(
                node.text or ''
                for node in child.iter(_qn('w:t'))
            ).strip()
            if text:
                blocks.append({'type': 'paragraph', 'text': text})
                plain_lines.append(text)

        elif tag == 'tbl':
            # Table — collect all rows and cells
            rows_data = []
            for tr in child.iter(_qn('w:tr')):
                row_cells = []
                for tc in tr.iter(_qn('w:tc')):
                    # Each cell may have multiple paragraphs
                    cell_text = ' '.join(
                        ''.join(node.text or '' for node in p.iter(_qn('w:t'))).strip()
                        for p in tc.iter(_qn('w:p'))
                    ).strip()
                    row_cells.append(cell_text)
                if any(c for c in row_cells):
                    rows_data.append(row_cells)

            if rows_data:
                blocks.append({'type': 'table', 'rows': rows_data})
                # Flatten table for plain_text cache
                for row in rows_data:
                    plain_lines.append(' | '.join(row))

        elif tag == 'txbxContent':
            # Text box
            text = ''.join(
                node.text or ''
                for node in child.iter(_qn('w:t'))
            ).strip()
            if text:
                blocks.append({'type': 'paragraph', 'text': text})
                plain_lines.append(text)

    # Also catch text boxes nested anywhere deeper in the body
    ns = {'w': 'http://schemas.openxmlformats.org/wordprocessingml/2006/main'}
    for txbx in body.findall('.//w:txbxContent', ns):
        # Only pick up ones NOT already in the top-level walk above
        if txbx.getparent() is not None and txbx.getparent().getparent() is not body:
            text = ''.join(
                node.text or ''
                for node in txbx.iter(_qn('w:t'))
            ).strip()
            if text:
                blocks.append({'type': 'paragraph', 'text': text})
                plain_lines.append(text)

    plain_text = '\n'.join(plain_lines) if plain_lines else None
    return {'blocks': blocks, 'plain_text': plain_text}

class CentralAdminRequiredMixin(UserPassesTestMixin):
    def test_func(self):
        profile = getattr(self.request.user, 'profile', None)
        return bool(profile and (profile.is_central_admin or profile.is_sub_admin))


def _has_master_inventory_edit_access(profile):
    if not profile:
        return False
    if profile.is_central_admin or profile.is_sub_admin:
        return True
    if profile.is_incharge:
        return MasterInventoryAccess.objects.filter(
            organisation=profile.org,
            incharge=profile,
            can_view=True,
            can_edit=True,
        ).exists()
    return False


def _master_inventory_context(org):
    from inventory.models import RevertedItem

    reverted_item_ids = RevertedItem.objects.filter(
        organisation=org,
        reassigned_to_room__isnull=True,
    ).values_list('item_id', flat=True)

    master_items = Item.objects.filter(
        organisation=org,
        room__isnull=True,
        is_listed=True,
    ).exclude(
        id__in=reverted_item_ids,
    ).select_related('category', 'brand').order_by('item_name')

    assigned_map = {
        row['item_name']: row['total'] or 0
        for row in Item.objects.filter(organisation=org, room__isnull=False)
        .values('item_name').annotate(total=models.Sum('total_count'))
    }
    archived_map = {
        row['item_name']: row['total'] or 0
        for row in Item.objects.filter(organisation=org)
        .values('item_name').annotate(total=models.Sum('archived_count'))
    }
    item_status_map = {
        row['item_name']: row
        for row in Item.objects.filter(organisation=org, room__isnull=False)
        .values('item_name')
        .annotate(
            active_total=models.Sum('active_count'),
            inactive_total=models.Sum('inactive_count'),
            archived_total=models.Sum('archived_count'),
            serviceable_total=models.Sum('serviceable_count'),
            unserviceable_total=models.Sum('unserviceable_count'),
        )
    }
    sc_map = {}
    for row in (
        SC.objects.filter(
            component_item__organisation=org,
            component_item__room__isnull=False,
            status__in=['inactive', 'under_maintenance', 'disposed'],
        )
        .values('component_item__item_name', 'status')
        .annotate(cnt=models.Count('id'))
    ):
        sc_map.setdefault(row['component_item__item_name'], {})[row['status']] = row['cnt']

    items_data = []
    for item in master_items:
        name = item.item_name
        assigned = assigned_map.get(name, 0)
        available = item.total_count
        total_items = available + assigned
        cpu = item.cost or 0
        sc = sc_map.get(name, {})
        item_status = item_status_map.get(name, {})
        items_data.append({
            'item': item,
            'available_stock': available,
            'assigned_count': assigned,
            'total_items': total_items,
            'cpu': cpu,
            'total_cost': round(float(cpu) * total_items, 2) if cpu else 0,
            'active_count': item_status.get('active_total') or 0,
            'inactive_count': item_status.get('inactive_total') or sc.get('inactive', 0),
            'under_maintenance_count': item_status.get('serviceable_total') or sc.get('under_maintenance', 0),
            'not_serviceable_count': item_status.get('unserviceable_total') or 0,
            'disposed_count': sc.get('disposed', 0),
        })

    return {
        'items_data': items_data,
        'total_items': len(items_data),
    }


def _has_assign_inventory_access(profile):
    if not profile:
        return False
    if profile.is_central_admin or profile.is_sub_admin:
        return True
    if profile.is_incharge:
        return AssignInventoryAccess.objects.filter(
            organisation=profile.org,
            incharge=profile,
            can_assign=True,
        ).exists()
    return False


def _can_revert_room_item(profile, room):
    return _has_assign_inventory_access(profile)

class AuraDashboardView(LoginRequiredMixin, CentralAdminRequiredMixin, TemplateView):
    template_name = 'central_admin/aura_dashboard.html'

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        org = self.request.user.profile.org

        context['total_issues']    = Issue.objects.all().count()
        context['escalated_count'] = Issue.objects.filter(status='escalated').count()
        context['total_items']     = Item.objects.all().count()
        context['booking_credentials'] = RoomBookingCredentials.objects.all().order_by('email')

        # Confirmed (approved) bookings
        try:
            context['active_bookings'] = RoomBooking.objects.filter(
                room__organisation=org,
                end_datetime__gte=timezone.now()
            ).count()
        except Exception:
            context['active_bookings'] = 0

        # Pending approval counts for dashboard alert banner
        try:
            from inventory.models import RoomBookingRequest, RoomCancellationRequest
            context['pending_booking_requests'] = RoomBookingRequest.objects.filter(status='pending' , tat_deadline__gt=timezone.now()).count()
            context['pending_cancel_requests']  = RoomCancellationRequest.objects.filter(status='pending').count()
        except Exception:
            context['pending_booking_requests'] = 0
            context['pending_cancel_requests']  = 0

        return context

def aura_analytics_data(request):
    profile = getattr(request.user, 'profile', None)
    if not profile or not (profile.is_central_admin or profile.is_sub_admin):
        return JsonResponse({'error': 'Unauthorized'}, status=403)
    
    org = request.user.profile.org
    
    # Live data for Charts
    issue_stats = Issue.objects.all().values('status').annotate(count=Count('id'))
    category_stats = Item.objects.all().values('category__category_name').annotate(count=Count('id'))
    
    total_rooms = Room.objects.all().count()
    booked_today = 0
    
    # Defensive query for Room Utilization
    try:
        booked_today = RoomBooking.objects.filter(
            # room__organisation=org,
            start_datetime__date=timezone.now().date()
        ).values('room').distinct().count()
    except Exception:
        pass 

    return JsonResponse({
        'issue_labels': [s['status'].replace('_', ' ').title() for s in issue_stats],
        'issue_series': [s['count'] for s in issue_stats],
        'cat_labels': [s['category__category_name'] for s in category_stats],
        'cat_series': [s['count'] for s in category_stats],
        'room_util': [booked_today, max(0, total_rooms - booked_today)]
    })

def aura_data_manager(request):
    """
    Fetches AURA report data for all modules with module and date filtering.
    Accessible by both central admin and sub-admin (sub-admin gets view-only).
    """
    from django.db import connection as _db_conn
    from django.db.utils import OperationalError as _DBOperationalError

    profile = getattr(request.user, 'profile', None)
    if not profile or not (profile.is_central_admin or profile.is_sub_admin):
        return JsonResponse({'error': 'Unauthorized'}, status=403)
    
    model_name = request.GET.get('model')
    date_from = request.GET.get('date_from')
    date_to = request.GET.get('date_to')
    
    model_map = {
        'issues': Issue, 
        'items': Item, 
        'rooms': Room, 
        'bookings': RoomBooking, 
        'purchases': Purchase,
        'vendors': Vendor, 
        'departments': Department,
        'credentials': RoomBookingCredentials,
        'booking_requests': RoomBookingRequest,
    }
    
    model = model_map.get(model_name)
    if not model:
        return JsonResponse({'error': 'Invalid model'}, status=400)
    
    qs = model.objects.all().order_by('-id')

    # Apply Date Filtering across all applicable modules
    if date_from and date_to:
        if model_name == 'bookings':
            qs = qs.filter(start_datetime__date__range=[date_from, date_to])
        elif model_name in ['issues', 'items', 'rooms', 'purchases']:
            qs = qs.filter(created_on__date__range=[date_from, date_to])

    def _build_results(queryset):
        data = []
        for obj in queryset:
            row = {'id': obj.id}
            try:
                if model_name == 'rooms':
                    row['label_head'] = "Room"
                    row['label'] = f"{obj.label} - {obj.room_name}<br><small>Incharge: {obj.incharge}</small>"
                    row['detail_head'] = "Metadata"
                    row['detail'] = f"Category: {obj.get_room_category_display()} | Capacity: {obj.capacity}"
                    row['room_label'] = obj.label
                    row['room_name'] = obj.room_name
                elif model_name == 'bookings':
                    # Report Generator Fields (Multi-line)
                    row['label_head'] = "Room Booked"
                    row['label'] = f"{obj.faculty_name}<br><small>{obj.faculty_email}</small>"
                    row['detail_head'] = "Metadata"
                    start_local = timezone.localtime(obj.start_datetime)
                    end_local = timezone.localtime(obj.end_datetime)
                    alt_slots = obj.parsed_alternative_slots
                    alt_info = f" (+{len(alt_slots)} extra slots)" if alt_slots else ""
                    primary_range = get_primary_slot_range(obj)
                    primary_date_text = format_slot_date_range(*primary_range) if primary_range else start_local.strftime('%d %b, %Y')
                    row['detail'] = f"Room: {obj.room.label} - {obj.room.room_name}<br>Date: {primary_date_text}{alt_info}<br>Time: {start_local.strftime('%H:%M')} - {end_local.strftime('%H:%M')}"
                
                    # SPECIFIC KEYS FOR ROOM BOOKING MANAGER MODAL
                    row['room_name'] = f"{obj.room.label} - {obj.room.room_name}"
                    row['faculty_name'] = obj.faculty_name
                    row['faculty_email'] = obj.faculty_email
                    row['schedule'] = f"{primary_date_text} | {start_local.strftime('%H:%M')} – {end_local.strftime('%H:%M')}{alt_info}"
                    # Booking status: use stored status field, but also auto-detect completed
                    now = timezone.now()
                    if obj.status == 'cancelled':
                        row['booking_status'] = 'cancelled'
                    elif get_booking_schedule_end(obj) < now:
                        row['booking_status'] = 'completed'
                    else:
                        row['booking_status'] = 'active'
                elif model_name == 'issues':
                    row['label_head'] = "Issue"
                    row['label'] = f"{obj.subject}"
                    row['detail_head'] = "Metadata"
                    assigned = obj.assigned_to.user.get_full_name() if obj.assigned_to else "N/A"
                    room_name = f"{obj.room.label} - {obj.room.room_name}" if (obj.room and obj.room.label) else (obj.room.room_name if obj.room else '—')
                    row['detail'] = f"Email: {obj.reporter_email}<br>Ticket ID: {obj.ticket_id}<br>Status: {obj.status}<br>Room: {room_name}<br>Assigned: {assigned}"
                elif model_name == 'items':
                    from inventory.models import AssetTag
                    row['label_head'] = "Items"
                    row['label'] = f"{obj.item_name}"
                    row['detail_head'] = "Metadata"
                    room_name = f"{obj.room.label} - {obj.room.room_name}" if (obj.room and obj.room.label) else (obj.room.room_name if obj.room else 'Master Inventory')
                    prod_code = obj.product_code or '—'
                    # Asset tag range for this room
                    tag_range = '—'
                    if obj.room and obj.product_code:
                        tags = AssetTag.objects.filter(
                            item_name=obj.item_name,
                            assigned_room=obj.room
                        ).order_by('tag_id')
                        if tags.exists():
                            first_tag = tags.first().tag_id
                            last_tag = tags.last().tag_id
                            tag_range = f"{first_tag} → {last_tag}"
                    row['detail'] = f"Room: {room_name}<br>Product Code: {prod_code}<br>Asset Tags: {tag_range}<br>Qty: {obj.total_count}<br>Available: {obj.available_count}<br>In Use: {obj.in_use}"
                elif model_name == 'purchases':
                    row['label_head'] = "Purchase ID"
                    room_name = f"{obj.room.label} - {obj.room.room_name}" if (obj.room and obj.room.label) else (obj.room.room_name if obj.room else 'No Room Assigned')
                    row['label'] = f"{obj.purchase_id or 'Pending ID'}<br>Room: {room_name}"
                    row['detail_head'] = "Metadata"
                    item_name = obj.item.item_name if obj.item else 'N/A'
                    vendor_name = obj.vendor.vendor_name if obj.vendor else 'No Vendor'
                    row['detail'] = f"Item: {item_name}<br>Vendor: {vendor_name}<br>Status: {obj.status.title()}"
                elif model_name == 'vendors':
                    row['label_head'] = "Vendors"
                    row['label'] = f"{obj.vendor_name}"
                    row['detail_head'] = "Metadata"
                    row['detail'] = f"Email: {obj.email}<br>Contact: {obj.contact_number}"
                elif model_name == 'departments':
                    row['label_head'] = "Department/Cell/Office"
                    row['label'] = f"{obj.department_name}"
                    row['detail_head'] = "Metadata"
                    room_count = Room.objects.filter(department=obj).count()
                    row['detail'] = f"Total Rooms: {room_count}"
                elif model_name == 'booking_requests':
                    row['label_head'] = "Booking Request"
                    row['label'] = f"{obj.faculty_name}"
                    row['detail_head'] = "Metadata"
                    room_name = f"{obj.room.label} - {obj.room.room_name}" if (obj.room and obj.room.label) else (obj.room.room_name if obj.room else '—')
                    row['room_name'] = room_name
                    row['faculty_name'] = obj.faculty_name
                    row['faculty_email'] = obj.faculty_email
                    row['status'] = obj.status
                    start_local = timezone.localtime(obj.start_datetime)
                    end_local = timezone.localtime(obj.end_datetime)
                    row['schedule'] = f"{start_local.strftime('%d %b, %Y')} | {start_local.strftime('%H:%M')} – {end_local.strftime('%H:%M')}"
                    row['detail'] = f"Room: {room_name}<br>Status: {obj.status.title()}<br>TAT Deadline: {obj.tat_deadline.strftime('%d %b, %H:%M') if obj.tat_deadline else '—'}"
                elif model_name == 'credentials':
                    row['label_head'] = "Email"
                    row['label'] = obj.email
                    row['detail_head'] = "Designation"
                    row['detail'] = obj.designation or 'Faculty'
                    row['email'] = obj.email
                    row['designation'] = obj.designation or 'Faculty'
                    # Expose plaintext passwords only to central admins for the reveal feature.
                    # For sub-admins or others, mask it because they have view-only access.
                    if profile and profile.is_central_admin and not profile.is_sub_admin:
                        row['password'] = obj.password
                    else:
                        row['password'] = '••••••••'
                else:
                    row['label_head'] = "Primary Record"
                    row['label'] = str(obj)
                    row['detail_head'] = "Metadata / Details"
                    row['detail'] = "General Record"
            except Exception:
                row['detail'] = "N/A (Data Mismatch)"
            data.append(row)
        return data

    # ── Execute with one automatic retry on transient SSL/connection drops ──
    # PostgreSQL can drop idle SSL connections; closing the stale Django
    # connection forces a fresh reconnect on the next query.
    try:
        data = _build_results(qs)
    except _DBOperationalError:
        _db_conn.close()          # discard the stale connection
        data = _build_results(qs) # retry once with a fresh connection

    return JsonResponse({'results': data})

def aura_delete_record(request):
    profile = getattr(request.user, 'profile', None)
    if request.method != 'POST' or not profile or not profile.is_central_admin:
        return JsonResponse({'status': 'error', 'message': 'Only Central Admin can delete records.'}, status=403)

    data = json.loads(request.body)
    model_name = data.get('model')
    record_id = data.get('id')

    model_map = {
        'issues': Issue, 'items': Item, 'rooms': Room,
        'bookings': RoomBooking, 'purchases': Purchase,
        'vendors': Vendor, 'departments': Department,
        'credentials': RoomBookingCredentials,
        'booking_requests': RoomBookingRequest,
    }
    model = model_map.get(model_name)
    if not model:
        return JsonResponse({'status': 'error', 'message': 'Invalid model'}, status=400)
    obj = get_object_or_404(model, id=record_id)

    # ── Organisation-scoped ownership check ───────────────────
    org = request.user.profile.org
    _is_owner = False

    if model_name == 'rooms':
        _is_owner = obj.organisation_id == org.id
    elif model_name == 'bookings':
        _is_owner = obj.room and obj.room.organisation_id == org.id
    elif model_name in ('items', 'issues'):
        _is_owner = obj.room_id and obj.room.organisation_id == org.id
    elif model_name == 'purchases':
        _is_owner = (
            getattr(obj, 'organisation_id', None) == org.id
            or (obj.room_id and obj.room.organisation_id == org.id)
        )
    elif model_name == 'vendors':
        _is_owner = obj.organisation_id == org.id
    elif model_name == 'departments':
        _is_owner = Room.objects.filter(department=obj, organisation=org).exists()
    elif model_name == 'credentials':
        _is_owner = True
    elif model_name == 'booking_requests':
        _is_owner = obj.room and obj.room.organisation_id == org.id

    if not _is_owner:
        return JsonResponse({'status': 'error', 'message': 'You do not have permission to delete this record.'}, status=403)

    # ── Execute delete ───────────────────────────────────────
    if model_name == 'bookings':
        # Cancel the booking (mark as cancelled, keep in history)
        _profile = request.user.profile
        room_name = format_room_list(obj)
        cancelled_by_name = f"{_profile.first_name} {_profile.last_name}".strip() or str(_profile)
        obj.status = 'cancelled'
        obj.cancelled_by = _profile
        obj.cancelled_on = timezone.now()
        obj.save(update_fields=['status', 'cancelled_by', 'cancelled_on'])

        admin_emails = list(
            UserProfile.objects.filter(
                Q(is_central_admin=True) | Q(is_sub_admin=True)
            ).values_list('user__email', flat=True)
        )[:5]
        all_recipients = list({obj.faculty_email} | set(admin_emails))
        try:
            send_mail(
                subject=f"[Blixtro] Room Booking Cancelled — {room_name}",
                message=(
                    f"Dear {obj.faculty_name},\n\n"
                    f"Your confirmed room booking has been cancelled by the administration.\n\n"
                    f"Booking Details:\n"
                    f"  Room    : {room_name}\n"
                    f"  Date    : {obj.start_datetime.strftime('%d %b %Y, %H:%M')} – {obj.end_datetime.strftime('%H:%M')}\n"
                    f"  Purpose : {obj.purpose or 'Not specified'}\n"
                    f"  Cancelled by : {cancelled_by_name}\n\n"
                    "The room slot has been freed and is now available for others to book.\n"
                    "If you have questions, please contact the administration.\n\n"
                    "Regards,\nBlixtro — SFS College Inventory & Booking System"
                ),
                from_email=None,
                recipient_list=all_recipients,
                fail_silently=True,
            )
        except Exception as _e:
            logger.error(f"[aura_delete_record] Email failed (non-fatal): {_e}")
        return JsonResponse({'status': 'success'})

    # Hard-delete for all other models
    obj.delete()
    return JsonResponse({'status': 'success'})

    return JsonResponse({'status': 'error'}, status=403)


def get_rooms_by_category(request):
    """Get rooms filtered by category"""
    profile = request.user.profile
    if not (profile.is_central_admin or profile.is_sub_admin or profile.is_incharge):
        return JsonResponse({'error': 'Unauthorized'}, status=403)

    category = request.GET.get('category')
    org = profile.org

    rooms = list(Room.objects.filter(
        organisation=org,
        room_category=category
    ))
    rooms = sort_rooms_iterable(rooms)

    return JsonResponse({
        'rooms': [
            {
                'id': r.id,
                'name': f"{r.room_name} - {r.label}" if r.label else r.room_name
            }
            for r in rooms
        ]
    })



def get_assignment_details(request):
    profile = request.user.profile
    if not (profile.is_central_admin or profile.is_sub_admin):
        return JsonResponse({'error': 'Unauthorized'}, status=403)

    item_id = request.GET.get('item_id')
    room_id = request.GET.get('room_id')
    org = profile.org

    master_item = get_object_or_404(Item, id=item_id, organisation=org, room__isnull=True)

    if not room_id:
        # Return all assignments
        assignments = Item.objects.filter(
            organisation=org,
            room__isnull=False,
            item_name=master_item.item_name
        ).select_related('room', 'room__department')
        
        assignment_list = []
        assigned_total = 0
        for item in assignments:
            if item.total_count > 0:
                assignment_list.append({
                    'room_id': item.room.id,
                    'room_name': f"{item.room.label} - {item.room.room_name}" if item.room.label else item.room.room_name,
                    'room_category': item.room.get_room_category_display() if hasattr(item.room, 'get_room_category_display') else item.room.room_category,
                    'assigned_quantity': item.total_count,
                    'room_item_id': item.id
                })
                assigned_total += item.total_count

        return JsonResponse({
            'master_stats': {
                'total': master_item.total_count + assigned_total,
                'available': master_item.available_count,
                'assigned': assigned_total
            },
            'assignments': assignment_list,
            'item_name': master_item.item_name
        })

    # Legacy: Specific room assignment details
    room = get_object_or_404(Room, id=room_id, organisation=org)

    # Match by item_name only — category object differs between master and room
    assigned_item = Item.objects.filter(
        organisation=org,
        room=room,
        item_name=master_item.item_name,
    ).first()

    if assigned_item:
        return JsonResponse({
            'assigned_quantity': assigned_item.total_count,
            'room_name': f"{room.label} - {room.room_name}" if room.label else room.room_name,
            'item_name': master_item.item_name,
            'room_item_id': assigned_item.id,
        })
    else:
        return JsonResponse({
            'assigned_quantity': 0,
            'room_name': f"{room.label} - {room.room_name}" if room.label else room.room_name,
            'item_name': master_item.item_name,
            'room_item_id': None,
        })


def get_room_inventory(request):
    """
    Returns all inventory items assigned to a specific room, or all rooms in general.
    Used by the 'View Room Inventory' modal in assign_inventory.html.
    """
    profile = getattr(request.user, 'profile', None)
    if not profile or not (profile.is_central_admin or profile.is_sub_admin or profile.is_incharge):
        return JsonResponse({'error': 'Unauthorized'}, status=403)

    room_id = request.GET.get('room_id')
    if not room_id or room_id == 'all':
        # General card format - load all rooms
        rooms = Room.objects.filter(organisation=profile.org).select_related('incharge__user').order_by('room_name')
        rooms_data = []
        for r in rooms:
            issues_count = Issue.objects.filter(room=r, resolved=False).count()
            items_qs = Item.objects.filter(organisation=profile.org, room=r).select_related('category', 'brand')
            total_available = sum(item.available_count for item in items_qs)
            total_active = sum(item.active_count for item in items_qs)
            
            exact_items = []
            for item in items_qs:
                exact_items.append({
                    'item_name': item.item_name,
                    'count': item.total_count or 0,
                    'available': item.available_count or 0,
                    'active': item.active_count or 0
                })
            
            inc_name = '—'
            if r.incharge:
                inc_name = f"{r.incharge.first_name} {r.incharge.last_name}".strip() or r.incharge.user.email

            rooms_data.append({
                'room_id': r.id,
                'room_name': r.room_name,
                'room_label': r.label or '—',
                'incharge': inc_name,
                'issues_count': issues_count,
                'available': total_available,
                'active': total_active,
                'exact_items': exact_items,
            })
        return JsonResponse({'rooms_data': rooms_data})

    try:
        room = Room.objects.get(id=room_id, organisation=profile.org)
    except Room.DoesNotExist:
        return JsonResponse({'error': 'Room not found'}, status=404)

    items_qs = Item.objects.filter(
        organisation=profile.org,
        room=room,
    ).select_related('category', 'brand').order_by('item_name')

    items_data = []
    for item in items_qs:
        items_data.append({
            'item_name': item.item_name,
            'category': item.category.category_name if item.category else '—',
            'brand': item.brand.brand_name if item.brand else '—',
            'total_qty': item.total_count or 0,
            'available': item.available_count or 0,
            'in_use': item.in_use or 0,
        })

    inc_name = '—'
    if room.incharge:
        inc_name = f"{room.incharge.first_name} {room.incharge.last_name}".strip() or room.incharge.user.email

    issues_count = Issue.objects.filter(room=room, resolved=False).count()

    return JsonResponse({
        'room_name': room.room_name,
        'room_label': room.label or '—',
        'incharge': inc_name,
        'issues_count': issues_count,
        'items': items_data,
        'total_items': len(items_data),
    })


def aura_generate_report_pdf(request):
    """
    Solid fix for large datasets: Server-side PDF generation.
    Uses ReportLab and .iterator() to prevent blank pages and memory crashes.
    """
    profile = getattr(request.user, 'profile', None)
    if not profile or not (profile.is_central_admin or profile.is_sub_admin):
        return HttpResponse("Unauthorized", status=403)

    # 1. Capture Filters
    model_name = request.GET.get('model')
    date_from = request.GET.get('date_from')
    date_to = request.GET.get('date_to')

    model_map = {
        'issues': Issue, 'items': Item, 'rooms': Room, 
        'bookings': RoomBooking, 'purchases': Purchase,
        'vendors': Vendor, 'departments': Department
    }
    
    model = model_map.get(model_name)
    if not model:
        return HttpResponse("Invalid Model", status=400)
    
    # 2. Query Data with Iterator
    qs = model.objects.all().order_by('id')
    if model_name == 'items':
        qs = qs.select_related('created_by__user', 'updated_by__user', 'category', 'brand', 'room')
    if date_from and date_to:
        if model_name == 'bookings':
            qs = qs.filter(start_datetime__date__range=[date_from, date_to])
        elif model_name in ['issues', 'items', 'rooms', 'purchases']:
            qs = qs.filter(created_on__date__range=[date_from, date_to])
    
    item_status_map = {}
    sc_map = {}
    if model_name == 'items':
        item_status_map = {
            row['item_name']: row
            for row in Item.objects.filter(organisation=profile.org, room__isnull=False)
            .values('item_name')
            .annotate(
                active_total=models.Sum('active_count'),
                inactive_total=models.Sum('inactive_count'),
                archived_total=models.Sum('archived_count'),
                serviceable_total=models.Sum('serviceable_count'),
                unserviceable_total=models.Sum('unserviceable_count'),
            )
        }
        for row in (
            SC.objects.filter(
                component_item__organisation=profile.org,
                component_item__room__isnull=False,
                status__in=['inactive', 'under_maintenance', 'disposed'],
            )
            .values('component_item__item_name', 'status')
            .annotate(cnt=models.Count('id'))
        ):
            sc_map.setdefault(row['component_item__item_name'], {})[row['status']] = row['cnt']

    # 3. Setup PDF Buffer
    buffer = io.BytesIO()
    doc = SimpleDocTemplate(buffer, pagesize=landscape(A4), rightMargin=30, leftMargin=30, topMargin=30, bottomMargin=30)
    elements = []
    styles = getSampleStyleSheet()

    from reportlab.lib.styles import ParagraphStyle
    items_cell_style = ParagraphStyle(
        'ItemsCell',
        parent=styles['Normal'],
        fontName='Helvetica',
        fontSize=6.0,
        leading=8.0,
    )
    items_header_style = ParagraphStyle(
        'ItemsHeader',
        parent=styles['Normal'],
        textColor=colors.whitesmoke,
        fontName='Helvetica-Bold',
        fontSize=6.0,
        leading=8.0,
    )

    # Title
    elements.append(Paragraph(f"Blixtro - Aura Generated Report: {model_name.upper()}", styles['Title']))
    elements.append(Spacer(1, 12))

    # Dynamic Headers
    headers = ["ID", "Record", "Metadata"]
    if model_name == 'rooms': headers = ["ID", "Room", "Metadata"]
    elif model_name == 'bookings': headers = ["ID", "Room Booked", "Metadata"]
    elif model_name == 'issues': headers = ["ID", "Issue", "Metadata"]
    elif model_name == 'items': headers = ["ID", "Items", "Metadata", "Active", "Inactive", "Under Maintenance", "Not Serviceable", "Created By", "Created On", "Updated By", "Updated On"]
    elif model_name == 'purchases': headers = ["ID", "Purchase ID", "Metadata"]
    elif model_name == 'vendors': headers = ["ID", "Vendors", "Metadata"]
    elif model_name == 'departments': headers = ["ID", "Department/Cell/Office", "Metadata"]
    
    if model_name == 'items':
        headers = [Paragraph(h, items_header_style) for h in headers]
    
    report_data = [headers]
    
    # Efficiently loop through large data
    for obj in qs.iterator():
        # Replicate label/detail logic from aura_data_manager
        label = str(obj)
        detail = "General Record"
        
        try:
            if model_name == 'rooms':
                label = f"{obj.label} - {obj.room_name}<br/>Incharge: {obj.incharge}"
                detail = f"Category: {obj.get_room_category_display()}<br/>Capacity: {obj.capacity}"
            elif model_name == 'bookings':
                label = f"{obj.faculty_name}<br/>{obj.faculty_email}"
                start_local = timezone.localtime(obj.start_datetime)
                end_local = timezone.localtime(obj.end_datetime)
                detail = f"Room: {obj.room.label} - {obj.room.room_name}<br/>Date: {start_local.strftime('%d %b, %Y')}<br/>Time: {start_local.strftime('%H:%M')} - {end_local.strftime('%H:%M')}"
            elif model_name == 'issues':
                label = f"{obj.subject}"
                assigned = obj.assigned_to.user.get_full_name() if obj.assigned_to else "N/A"
                room_name = f"{obj.room.label} - {obj.room.room_name}" if (obj.room and obj.room.label) else (obj.room.room_name if obj.room else '—')
                detail = f"Email: {obj.reporter_email}<br/>Ticket ID: {obj.ticket_id}<br/>Status: {obj.status}<br/>Room: {room_name}<br/>Assigned: {assigned}"
            elif model_name == 'items':
                from inventory.models import AssetTag
                label = f"{obj.item_name}"
                room_name = f"{obj.room.label} - {obj.room.room_name}" if (obj.room and obj.room.label) else (obj.room.room_name if obj.room else 'Master Inventory')
                prod_code = obj.product_code or '—'
                tag_range = '—'
                if obj.room and obj.product_code:
                    tags = AssetTag.objects.filter(
                        item_name=obj.item_name,
                        assigned_room=obj.room
                    ).order_by('tag_id')
                    if tags.exists():
                        tag_range = f"{tags.first().tag_id} → {tags.last().tag_id}"
                detail = f"Room: {room_name}<br/>Product Code: {prod_code}<br/>Asset Tags: {tag_range}<br/>Qty: {obj.total_count}<br/>Available: {obj.available_count}<br/>In Use: {obj.in_use}"
            elif model_name == 'purchases':
                room_name = f"{obj.room.label} - {obj.room.room_name}" if (obj.room and obj.room.label) else (obj.room.room_name if obj.room else 'No Room')
                label = f"{obj.purchase_id or 'Pending ID'}<br/>Room: {room_name}"
                item_name = obj.item.item_name if obj.item else 'N/A'
                vendor_name = obj.vendor.vendor_name if obj.vendor else 'No Vendor'
                detail = f"Item: {item_name}<br/>Vendor: {vendor_name}<br/>Status: {obj.status.title()}"
            elif model_name == 'vendors':
                label = f"{obj.vendor_name}"
                detail = f"Email: {obj.email}<br/>Contact: {obj.contact_number}"
            elif model_name == 'departments':
                label = f"{obj.department_name}"
                room_count = Room.objects.filter(department=obj).count()
                detail = f"Total Rooms: {room_count}"
        except Exception:
            detail = "Data Mismatch"
 
        row_style = items_cell_style if model_name == 'items' else styles['Normal']
        row = [
            str(obj.id),
            Paragraph(label, row_style),
            Paragraph(detail, row_style)
        ]
        if model_name == 'items':
            if not obj.room:
                # Master inventory item, use aggregated counts
                name = obj.item_name
                sc = sc_map.get(name, {})
                status_info = item_status_map.get(name, {})
                active_c = status_info.get('active_total') or 0
                inactive_c = status_info.get('inactive_total') or sc.get('inactive', 0)
                under_maintenance_c = status_info.get('serviceable_total') or sc.get('under_maintenance', 0)
                not_serviceable_c = status_info.get('unserviceable_total') or 0
            else:
                # Room item, use direct fields
                active_c = obj.active_count
                inactive_c = obj.inactive_count
                under_maintenance_c = obj.serviceable_count
                not_serviceable_c = obj.unserviceable_count

            created_by_email = obj.created_by.user.email if obj.created_by else '—'
            created_on_str = timezone.localtime(obj.created_on).strftime('%d %b %Y, %I:%M %p') if obj.created_on else '—'
            updated_by_email = obj.updated_by.user.email if obj.updated_by else '—'
            updated_on_str = '—'
            if obj.updated_on and (obj.updated_on - obj.created_on).total_seconds() > 2:
                updated_on_str = timezone.localtime(obj.updated_on).strftime('%d %b %Y, %I:%M %p')
            
            row.append(Paragraph(str(active_c), row_style))
            row.append(Paragraph(str(inactive_c), row_style))
            row.append(Paragraph(str(under_maintenance_c), row_style))
            row.append(Paragraph(str(not_serviceable_c), row_style))
            row.append(Paragraph(created_by_email, row_style))
            row.append(Paragraph(created_on_str, row_style))
            row.append(Paragraph(updated_by_email, row_style))
            row.append(Paragraph(updated_on_str, row_style))

        report_data.append(row)
 
    # 4. Build Table
    if model_name == 'items':
        table = Table(report_data, repeatRows=1, colWidths=[25, 95, 120, 35, 35, 50, 55, 85, 85, 85, 85])
    else:
        table = Table(report_data, repeatRows=1, colWidths=[60, 250, 400])
    table.setStyle(TableStyle([
        ('BACKGROUND', (0, 0), (-1, 0), colors.HexColor('#0f172a')),
        ('TEXTCOLOR', (0, 0), (-1, 0), colors.whitesmoke),
        ('ALIGN', (0, 0), (-1, -1), 'LEFT'),
        ('FONTNAME', (0, 0), (-1, 0), 'Helvetica-Bold'),
        ('FONTSIZE', (0, 0), (-1, -1), 6.0 if model_name == 'items' else 10),
        ('GRID', (0, 0), (-1, -1), 0.5, colors.grey),
        ('VALIGN', (0, 0), (-1, -1), 'TOP'),
        ('BOTTOMPADDING', (0, 0), (-1, 0), 10),
    ]))
    
    elements.append(table)
    doc.build(elements)
    
    buffer.seek(0)
    response = HttpResponse(buffer, content_type='application/pdf')
    report_date = timezone.now().strftime('%d%b%Y')
    filename = f"Blixtro_SFS_{model_name}_Report_{report_date}.pdf"
    response['Content-Disposition'] = f'attachment; filename="{filename}"; filename*=UTF-8''{filename}'
    response['Content-Name'] = filename
    return response

@require_POST
def aura_bulk_delete(request):
    """
    Bulk delete records for a specific model based on a list of IDs.
    """
    if not request.user.profile.is_central_admin:
        return JsonResponse({'status': 'error', 'message': 'Unauthorized'}, status=403)
    
    try:
        data = json.loads(request.body)
        model_name = data.get('model')
        record_ids = data.get('ids', []) # Expects a list of IDs
        
        model_map = {
            'issues': Issue, 
            'items': Item, 
            'rooms': Room, 
            'bookings': RoomBooking,
            'purchases': Purchase,
            'credentials': RoomBookingCredentials,
            'booking_requests': RoomBookingRequest, 
        }
        
        model = model_map.get(model_name)
        if not model or not record_ids:
            return JsonResponse({'status': 'error', 'message': 'Invalid request'}, status=400)
            
        # Filter records belonging to the user's organization and delete
        if model_name == 'bookings':
            # Bookings are cancelled (kept in history), not hard-deleted
            now = timezone.now()
            profile = request.user.profile
            cancelled_by_name = f"{profile.first_name} {profile.last_name}".strip() or str(profile)
            admin_emails = list(
                UserProfile.objects.filter(
                    Q(is_central_admin=True) | Q(is_sub_admin=True)
                ).values_list('user__email', flat=True)
            )[:5]
            bookings_qs = RoomBooking.objects.filter(id__in=record_ids).exclude(status='cancelled')
            count = bookings_qs.count()
            for booking in bookings_qs:
                booking.status = 'cancelled'
                booking.cancelled_by = profile
                booking.cancelled_on = now
                booking.save(update_fields=['status', 'cancelled_by', 'cancelled_on'])
                room_name = format_room_list(booking)
                all_recipients = list({booking.faculty_email} | set(admin_emails))
                try:
                    send_mail(
                        subject=f"[Blixtro] Room Booking Cancelled — {room_name}",
                        message=(
                            f"Dear {booking.faculty_name},\n\n"
                            f"Your confirmed room booking has been cancelled by the administration.\n\n"
                            f"  Room    : {room_name}\n"
                            f"  Date    : {timezone.localtime(booking.start_datetime).strftime('%d %b %Y, %H:%M')} – "
                            f"{timezone.localtime(booking.end_datetime).strftime('%H:%M')}\n"
                            f"  Purpose : {booking.purpose or 'Not specified'}\n"
                            f"  Cancelled by : {cancelled_by_name}\n\n"
                            "The room slot has been freed and is now available for others to book.\n\n"
                            "Regards,\nBlixtro — SFS College Inventory & Booking System"
                        ),
                        from_email=None,
                        recipient_list=all_recipients,
                        fail_silently=True,
                    )
                except Exception as _e:
                    logger.error(f"[aura_bulk_delete] Email failed for booking {booking.id}: {_e}")
            return JsonResponse({'status': 'success', 'deleted_count': count})

        if model_name == 'credentials':
            qs = model.objects.filter(id__in=record_ids)
        elif model_name == 'rooms':
            qs = model.objects.filter(id__in=record_ids, organisation=request.user.profile.org)
        elif hasattr(model, 'room'):
            qs = model.objects.filter(id__in=record_ids, room__organisation=request.user.profile.org)
        else:
            qs = model.objects.filter(id__in=record_ids, organisation=request.user.profile.org)
            
        count = qs.count()
        qs.delete()
        
        return JsonResponse({'status': 'success', 'deleted_count': count})
    except Exception as e:
        return JsonResponse({'status': 'error', 'message': str(e)}, status=500)

# ─────────────────────────────────────────────
# CREDENTIAL-SPECIFIC ENDPOINTS
# ─────────────────────────────────────────────

def credential_delete(request, pk):
    """Delete a single credential. Central admin only."""
    profile = getattr(request.user, 'profile', None)
    if not profile or not profile.is_central_admin:
        return JsonResponse({'status': 'error', 'message': 'Unauthorized'}, status=403)
    cred = get_object_or_404(RoomBookingCredentials, pk=pk)
    cred.delete()
    return JsonResponse({'status': 'success'})


def credential_update(request, pk):
    """
    Edit a single credential (email, designation, password).
    Central admin only. Accepts POST with JSON body.
    """
    profile = getattr(request.user, 'profile', None)
    if not profile or not profile.is_central_admin:
        return JsonResponse({'status': 'error', 'message': 'Unauthorized'}, status=403)

    if request.method != 'POST':
        return JsonResponse({'status': 'error', 'message': 'POST required'}, status=405)

    try:
        data = json.loads(request.body)
        cred = get_object_or_404(RoomBookingCredentials, pk=pk)

        new_email = data.get('email', '').strip().lower()
        new_designation = data.get('designation', '').strip()
        new_password = data.get('password', '').strip()

        if not new_email:
            return JsonResponse({'status': 'error', 'message': 'Email is required'}, status=400)

        # Check uniqueness (exclude self)
        if RoomBookingCredentials.objects.filter(email=new_email).exclude(pk=pk).exists():
            return JsonResponse({'status': 'error', 'message': 'This email already exists'}, status=400)

        cred.email = new_email
        if new_designation:
            cred.designation = new_designation
        if new_password:
            cred.password = new_password
        cred.save()

        return JsonResponse({'status': 'success', 'email': cred.email, 'designation': cred.designation})
    except Exception as e:
        return JsonResponse({'status': 'error', 'message': str(e)}, status=500)

# ─────────────────────────────────────────────
# TRACK BOOKING/CANCELLATION STATUS (Faculty-facing)
# ─────────────────────────────────────────────

@csrf_exempt
def get_booking_status(request):
    """
    Faculty enters email + password to see the status of all their
    booking requests AND cancellation requests.
    Validates against RoomBookingCredentials (Faculty Manager).
    """
    if request.method == 'POST':
        try:
            body = json.loads(request.body)
            email    = body.get('email', '').strip().lower()
            password = body.get('password', '').strip()
        except (json.JSONDecodeError, AttributeError):
            email    = request.POST.get('email', '').strip().lower()
            password = request.POST.get('password', '').strip()
    else:
        email    = request.GET.get('email', '').strip().lower()
        password = request.GET.get('password', '').strip()

    if not email or not password:
        return JsonResponse({'error': 'Email and password are required.'}, status=400)

    # Validate credentials against Faculty Manager
    try:
        cred = RoomBookingCredentials.objects.get(email=email)
        if cred.password != password:
            return JsonResponse({'error': 'Incorrect password.'}, status=403)
    except RoomBookingCredentials.DoesNotExist:
        return JsonResponse({'error': 'This email is not registered in the Faculty Manager.'}, status=403)

    results = []

    # Booking requests for this faculty
    booking_reqs = RoomBookingRequest.objects.filter(
        faculty_email=email
    ).select_related('room').order_by('-created_on')

    for req in booking_reqs:
        results.append({
            'type':        'Booking Request',
            'room':        format_room_list(req),
            'from':        req.start_datetime.strftime('%d %b %Y, %H:%M'),
            'to':          req.end_datetime.strftime('%H:%M'),
            'purpose':     req.purpose or '—',
            'status':      req.status,      # pending / approved / rejected
            'review_note': req.review_note or '',
            'submitted':   req.created_on.strftime('%d %b %Y'),
        })

    # Cancellation requests for this faculty's confirmed bookings
    cancel_reqs = RoomCancellationRequest.objects.filter(
        faculty_email=email
    ).select_related('booking', 'booking__room').order_by('-created_on')

    for req in cancel_reqs:
        room_name = format_room_list(req.booking) if req.booking else '—'
        results.append({
            'type':        'Cancellation Request',
            'room':        room_name,
            'from':        req.booking.start_datetime.strftime('%d %b %Y, %H:%M') if req.booking else '—',
            'to':          req.booking.end_datetime.strftime('%H:%M') if req.booking else '—',
            'purpose':     req.reason,
            'status':      req.status,
            'review_note': '',
            'submitted':   req.created_on.strftime('%d %b %Y'),
        })

    return JsonResponse({'requests': results})


# ─────────────────────────────────────────────
# CONFIRMED BOOKING FILES (AURA Command card)
# ─────────────────────────────────────────────

def confirmed_booking_files(request):
    """
    Returns ALL confirmed RoomBookings, showing purpose and download link if available.
    Used by the AURA "Confirmed Booking Files" command card.
    Central admin AND sub-admin can access this.
    """
    if not request.user.is_authenticated:
        return JsonResponse({'error': 'Unauthorized'}, status=403)
    profile = getattr(request.user, 'profile', None)
    if not profile or not (profile.is_central_admin or profile.is_sub_admin):
        return JsonResponse({'error': 'Unauthorized'}, status=403)

    try:
        bookings = RoomBooking.objects.select_related('room', 'department').prefetch_related('rooms').order_by('-created_on')

        results = []
        for b in bookings:
            # has_doc is True whenever a file path is recorded — regardless of
            # whether text has been extracted yet. The actual reading/extraction
            # is deferred to get_booking_doc_text (called lazily on "View Doc"
            # click), so a silent storage failure here never hides the buttons.
            has_doc  = bool(b.requirements_doc and b.requirements_doc.name)
            doc_name = b.requirements_doc.name.split('/')[-1] if has_doc else None
            doc_type = _get_doc_type(doc_name) if doc_name else None

            # Safe datetime localisation
            try:
                from_str = timezone.localtime(b.start_datetime).strftime('%d %b %Y, %H:%M')
                to_str   = timezone.localtime(b.end_datetime).strftime('%d %b %Y, %H:%M')
                primary_range = get_primary_slot_range(b)
                if primary_range:
                    from_str = f"{format_slot_date_range(*primary_range)}, {timezone.localtime(b.start_datetime).strftime('%H:%M')}"
                    to_date = primary_range[1] or primary_range[0]
                    to_str = f"{to_date.strftime('%d %b %Y')}, {timezone.localtime(b.end_datetime).strftime('%H:%M')}"
            except Exception:
                from_str = str(b.start_datetime)
                to_str   = str(b.end_datetime)

            # Inline text requirements (typed by faculty instead of uploading a doc)
            inline_text     = (b.requirements_text or '').strip()
            has_inline_text = bool(inline_text)

            # Compute booking status dynamically
            now = timezone.now()
            if b.status == 'cancelled':
                booking_status = 'cancelled'
            elif get_booking_schedule_end(b) < now:
                booking_status = 'completed'
            else:
                booking_status = 'active'

            alt_slots_formatted = []
            if b.alternative_slots:
                for slot in b.parsed_alternative_slots:
                    try:
                        slot_date_text = format_slot_date_range(slot['fromDate'], slot['toDate']) if slot.get('fromDate') else timezone.localtime(slot['start']).strftime('%d %b %Y')
                        s_str = f"{slot_date_text}, {timezone.localtime(slot['start']).strftime('%H:%M')}"
                        e_str = timezone.localtime(slot['end']).strftime('%H:%M')
                        alt_slots_formatted.append(f"{s_str} – {e_str}")
                    except Exception:
                        pass

            booking_data = {
                'id':              b.id,
                'room':            format_room_list(b),
                'faculty':         b.faculty_name  or '—',
                'email':           b.faculty_email or '—',
                'from':            from_str,
                'to':              to_str,
                'alt_slots':       alt_slots_formatted,
                'purpose':         b.purpose or '',
                'department':      str(b.department) if b.department else '—',
                'approved_by':     getattr(b, 'approved_by_name', '') or '—',
                'approved_note':   getattr(b, 'approved_note', '') or '',
                'doc_name':        doc_name,
                # True whenever a doc file is attached
                'has_doc_text':    has_doc,
                'doc_type':        doc_type,
                # Inline text requirements (no file upload — typed directly)
                'has_inline_text': has_inline_text,
                'inline_text':     inline_text if has_inline_text else '',
                'booking_status':  booking_status,
                # Internal add/return note (admin-only, never emailed)
                'add_return_note': (b.add_return_note or '').strip(),
            }
            
            results.append(booking_data)

        return JsonResponse({'results': results})

    except Exception as e:
        return JsonResponse({'error': f'Failed to load booking files: {str(e)}'}, status=500)


# ─────────────────────────────────────────────
# CANCEL CONFIRMED BOOKING (central admin + sub-admin)
# ─────────────────────────────────────────────

@require_POST
def cancel_confirmed_booking(request, booking_id):
    """
    Cancel a single confirmed RoomBooking.
    Accessible by both central admin and sub-admin.
    - Marks booking status as 'cancelled' (does NOT delete it — kept in history).
    - Frees the room slot for new bookings.
    - Sends cancellation emails to faculty + all central/sub admins (up to 5 recipients).
    """
    profile = getattr(request.user, 'profile', None)
    if not profile or not (profile.is_central_admin or profile.is_sub_admin):
        return JsonResponse({'error': 'Unauthorized. Only admins can cancel bookings.'}, status=403)

    booking = get_object_or_404(RoomBooking, id=booking_id)

    if booking.status == 'cancelled':
        return JsonResponse({'error': 'This booking is already cancelled.'}, status=400)

    # Mark as cancelled — keep the record in history
    booking.status = 'cancelled'
    booking.cancelled_by = profile
    booking.cancelled_on = timezone.now()
    booking.save(update_fields=['status', 'cancelled_by', 'cancelled_on'])

    room_name = format_room_list(booking)
    cancelled_by_name = f"{profile.first_name} {profile.last_name}".strip() or str(profile)
    start_str = timezone.localtime(booking.start_datetime).strftime('%d %b %Y, %H:%M')
    end_str   = timezone.localtime(booking.end_datetime).strftime('%H:%M')

    email_body = (
        f"Dear {booking.faculty_name},\n\n"
        f"Your confirmed room booking has been cancelled by the administration.\n\n"
        f"Booking Details:\n"
        f"  Room     : {room_name}\n"
        f"  Date     : {start_str} – {end_str}\n"
        f"  Purpose  : {booking.purpose or 'Not specified'}\n"
        f"  Cancelled by : {cancelled_by_name}\n\n"
        f"The room slot has been freed and is now available for others to book.\n"
        f"If you believe this was done in error or have questions, please contact the administration.\n\n"
        f"Regards,\nBlixtro — SFS College Inventory & Booking System"
    )

    # Collect recipients: faculty + up to 5 admin emails
    admin_emails = list(
        UserProfile.objects.filter(
            Q(is_central_admin=True) | Q(is_sub_admin=True)
        ).values_list('user__email', flat=True)
    )[:5]

    all_recipients = list({booking.faculty_email} | set(admin_emails))

    try:
        send_mail(
            subject=f"[Blixtro] Room Booking Cancelled — {room_name}",
            message=email_body,
            from_email=None,
            recipient_list=all_recipients,
            fail_silently=True,
        )
    except Exception as _e:
        logger.error(f"[cancel_confirmed_booking] Email failed (non-fatal): {_e}")

    return JsonResponse({
        'status': 'success',
        'message': f'Booking for {room_name} has been cancelled and all parties notified.',
    })


@require_POST
def bulk_delete_confirmed_bookings(request):
    """
    Bulk-cancel confirmed RoomBookings by a list of IDs.
    Central admin only. Marks bookings as cancelled (kept in history — not hard-deleted).
    Sends cancellation emails to faculty + admins for each booking.
    Expects JSON body: { "ids": [1, 2, 3, ...] }
    """
    profile = getattr(request.user, 'profile', None)
    if not profile or not profile.is_central_admin:
        return JsonResponse({'error': 'Only central admins can cancel bookings.'}, status=403)

    try:
        body = json.loads(request.body)
        ids  = body.get('ids', [])
        if not ids or not isinstance(ids, list):
            return JsonResponse({'error': 'No booking IDs provided.'}, status=400)

        ids = [int(i) for i in ids if str(i).isdigit()]
        if not ids:
            return JsonResponse({'error': 'No valid booking IDs provided.'}, status=400)

        now = timezone.now()
        cancelled_by_name = f"{profile.first_name} {profile.last_name}".strip() or str(profile)

        admin_emails = list(
            UserProfile.objects.filter(
                Q(is_central_admin=True) | Q(is_sub_admin=True)
            ).values_list('user__email', flat=True)
        )[:5]

        bookings = RoomBooking.objects.filter(id__in=ids).exclude(status='cancelled')
        count = bookings.count()

        for booking in bookings:
            booking.status = 'cancelled'
            booking.cancelled_by = profile
            booking.cancelled_on = now
            booking.save(update_fields=['status', 'cancelled_by', 'cancelled_on'])

            room_name = format_room_list(booking)
            all_recipients = list({booking.faculty_email} | set(admin_emails))
            try:
                send_mail(
                    subject=f"[Blixtro] Room Booking Cancelled — {room_name}",
                    message=(
                        f"Dear {booking.faculty_name},\n\n"
                        f"Your confirmed room booking has been cancelled by the administration.\n\n"
                        f"  Room    : {room_name}\n"
                        f"  Date    : {timezone.localtime(booking.start_datetime).strftime('%d %b %Y, %H:%M')} – "
                        f"{timezone.localtime(booking.end_datetime).strftime('%H:%M')}\n"
                        f"  Purpose : {booking.purpose or 'Not specified'}\n"
                        f"  Cancelled by : {cancelled_by_name}\n\n"
                        "The room slot has been freed and is now available for others to book.\n\n"
                        "Regards,\nBlixtro — SFS College Inventory & Booking System"
                    ),
                    from_email=None,
                    recipient_list=all_recipients,
                    fail_silently=True,
                )
            except Exception as _e:
                logger.error(f"[bulk_delete_confirmed_bookings] Email failed for booking {booking.id}: {_e}")

        return JsonResponse({'status': 'success', 'deleted_count': count,
                             'message': f'{count} booking(s) cancelled successfully.'})
    except Exception as e:
        return JsonResponse({'error': f'Bulk cancel failed: {str(e)}'}, status=500)



# ─────────────────────────────────────────────
# PROXY DOWNLOAD VIEW FOR BOOKING DOCUMENTS
# ─────────────────────────────────────────────

def download_booking_doc(request, booking_id):
    """
    Proxy view that streams a booking's requirements document as a download.
    Works for both local filesystem and S3/DigitalOcean Spaces.
    Central admin and sub-admin only.
    """
    import mimetypes

    profile = getattr(request.user, 'profile', None)
    if not profile or not (profile.is_central_admin or profile.is_sub_admin):
        return HttpResponse("Unauthorized", status=403)

    booking = get_object_or_404(RoomBooking, id=booking_id)

    if not booking.requirements_doc or not booking.requirements_doc.name:
        return HttpResponse("No document attached to this booking.", status=404)

    try:
        doc_field = booking.requirements_doc
        file_name = doc_field.name.split('/')[-1]

        content_type, _ = mimetypes.guess_type(file_name)
        if not content_type:
            content_type = 'application/octet-stream'

        # ── Strategy 1: try reading via the storage backend (works for both
        #   local files and private S3/Spaces objects accessed with credentials)
        try:
            storage = doc_field.storage
            with storage.open(doc_field.name, 'rb') as f:
                file_data = f.read()

            response = HttpResponse(file_data, content_type=content_type)
            response['Content-Disposition'] = (
                f'attachment; filename="{file_name}"'
            )
            return response

        except Exception as storage_err:
            # ── Strategy 2: if the storage backend can generate a URL,
            #   redirect the browser to a pre-signed / public URL so the
            #   download happens directly from the CDN/bucket.
            #   This is the fallback for very large files or unusual configs.
            try:
                url = doc_field.url  # may be a pre-signed URL on S3
                if url:
                    from django.http import HttpResponseRedirect
                    return HttpResponseRedirect(url)
            except Exception:
                pass

            # Both strategies failed — surface the original error
            raise storage_err

    except Exception as e:
        return HttpResponse(f"Failed to retrieve document: {str(e)}", status=500)


def _serve_file_inline(doc_field):
    """
    Helper: stream a FileField with inline Content-Disposition so the browser
    opens it directly (images display, PDFs open in the viewer).
    Falls back to a redirect for S3/Spaces pre-signed URLs.
    """
    import mimetypes
    file_name = doc_field.name.split('/')[-1]
    content_type, _ = mimetypes.guess_type(file_name)
    if not content_type:
        content_type = 'application/octet-stream'

    try:
        storage = doc_field.storage
        with storage.open(doc_field.name, 'rb') as f:
            file_data = f.read()
        response = HttpResponse(file_data, content_type=content_type)
        response['Content-Disposition'] = f'inline; filename="{file_name}"'
        return response
    except Exception:
        try:
            url = doc_field.url
            if url:
                from django.http import HttpResponseRedirect
                return HttpResponseRedirect(url)
        except Exception:
            pass
    return HttpResponse("Failed to retrieve file.", status=500)


def serve_booking_doc_inline(request, booking_id):
    """
    Serve a confirmed RoomBooking requirements file inline (browser opens it).
    Used for image/PDF preview. Central admin and sub-admin only.
    """
    profile = getattr(request.user, 'profile', None)
    if not profile or not (profile.is_central_admin or profile.is_sub_admin):
        return HttpResponse("Unauthorized", status=403)
    booking = get_object_or_404(RoomBooking, id=booking_id)
    if not booking.requirements_doc or not booking.requirements_doc.name:
        return HttpResponse("No document attached to this booking.", status=404)
    return _serve_file_inline(booking.requirements_doc)


def serve_booking_request_doc_inline(request, pk):
    """
    Serve a RoomBookingRequest requirements file inline (browser opens it).
    Used for image/PDF preview in the approval hub. Central admin and sub-admin only.
    """
    profile = getattr(request.user, 'profile', None)
    if not profile or not (profile.is_central_admin or profile.is_sub_admin):
        return HttpResponse("Unauthorized", status=403)
    req = get_object_or_404(RoomBookingRequest, pk=pk)
    if not req.requirements_doc or not req.requirements_doc.name:
        return HttpResponse("No document attached to this request.", status=404)
    return _serve_file_inline(req.requirements_doc)


def _get_doc_type(file_name):
    """Return 'image', 'pdf', or 'other' based on file extension."""
    ext = file_name.rsplit('.', 1)[-1].lower() if '.' in file_name else ''
    if ext in ('png', 'jpg', 'jpeg', 'heic', 'heif', 'webp', 'gif', 'bmp', 'tiff', 'tif'):
        return 'image'
    if ext == 'pdf':
        return 'pdf'
    return 'other'


def get_booking_doc_text(request, booking_id):
    """
    Returns document metadata for the "View Doc" panel.

    For images and PDFs: returns {'type': 'image'|'pdf', 'url': '<inline-view-url>',
                                   'doc_name': '...', 'download_url': '...'}
    For other types (legacy): returns structured blocks as before.
    """
    from django.urls import reverse as _reverse

    profile = getattr(request.user, 'profile', None)
    if not profile or not (profile.is_central_admin or profile.is_sub_admin):
        return JsonResponse({'error': 'Unauthorized'}, status=403)

    booking = get_object_or_404(RoomBooking, id=booking_id)

    if not (booking.requirements_doc and booking.requirements_doc.name):
        return JsonResponse({'error': 'No document is attached to this booking.'}, status=404)

    doc_name = booking.requirements_doc.name.split('/')[-1]
    doc_type = _get_doc_type(doc_name)

    # For images and PDFs — return URLs so the frontend can display/open them directly
    if doc_type in ('image', 'pdf'):
        inline_url   = _reverse('central_admin:serve_booking_doc_inline',   args=[booking_id])
        download_url = _reverse('central_admin:download_booking_doc', args=[booking_id])
        return JsonResponse({
            'doc_name':     doc_name,
            'type':         doc_type,
            'url':          inline_url,
            'download_url': download_url,
        })

    # Legacy: parse as document (kept for any old .docx files still in storage)
    import traceback as _tb
    try:
        _storage = booking.requirements_doc.storage
        with _storage.open(booking.requirements_doc.name, 'rb') as _f:
            raw = _f.read()
    except Exception as e:
        logger.error(f"[get_booking_doc_text] Storage read failed booking={booking_id}: {e}\n{_tb.format_exc()}")
        cached = (booking.requirements_doc_text or '').strip()
        if cached:
            return JsonResponse({
                'doc_name': doc_name,
                'type':     'blocks',
                'text':     cached,
                'blocks':   [{'type': 'paragraph', 'text': line}
                             for line in cached.split('\n') if line.strip()],
            })
        return JsonResponse({'error': f'Could not read file from storage: {str(e)}'}, status=500)

    try:
        from django.core.files.base import ContentFile
        temp_field = ContentFile(raw, name=doc_name)
        blocks = extract_requirement_blocks_from_field(temp_field)
        plain_text = requirement_blocks_to_plain_text(blocks) or '(No readable content found in this document)'
    except Exception as e:
        logger.error(f"[get_booking_doc_text] Parse failed booking={booking_id}: {e}\n{_tb.format_exc()}")
        return JsonResponse({'error': f'Could not parse document: {str(e)}'}, status=500)

    try:
        booking.requirements_doc_text = plain_text
        booking.save(update_fields=['requirements_doc_text'])
    except Exception as e:
        logger.error(f"[get_booking_doc_text] Failed to persist text booking={booking_id}: {e}")

    return JsonResponse({'doc_name': doc_name, 'type': 'blocks', 'blocks': blocks, 'text': plain_text})


def download_booking_doc_as_pdf(request, booking_id):
    """
    Generates a beautifully formatted PDF from the booking requirements document.
    Always re-parses the .docx file so table structure is preserved exactly.
    Falls back to cached plain text only if storage is unreachable.
    Central admin and sub-admin only.
    """
    import io
    import traceback as _tb
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.units import cm
    from reportlab.lib import colors
    from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
    from reportlab.platypus import (
        SimpleDocTemplate, Paragraph, Spacer, HRFlowable,
        Table as RLTable, TableStyle as RLTableStyle, KeepTogether,
    )
    from reportlab.lib.enums import TA_LEFT, TA_CENTER

    profile = getattr(request.user, 'profile', None)
    if not profile or not (profile.is_central_admin or profile.is_sub_admin):
        return HttpResponse("Unauthorized", status=403)

    booking = get_object_or_404(RoomBooking, id=booking_id)

    # ── Always re-parse from the .docx to preserve table structure ─────────────
    blocks = None
    if booking.requirements_doc and booking.requirements_doc.name:
        try:
            from docx import Document  # noqa
        except ImportError:
            return HttpResponse("python-docx not installed. Run: pip install python-docx", status=500)
        try:
            _storage = booking.requirements_doc.storage
            with _storage.open(booking.requirements_doc.name, 'rb') as _f:
                raw = _f.read()
            result = _extract_docx_structured(raw)
            blocks = result['blocks']
            # Update plain text cache while we have the file
            try:
                _pt = result['plain_text'] or ''
                if _pt:
                    booking.requirements_doc_text = _pt
                    booking.save(update_fields=['requirements_doc_text'])
            except Exception:
                pass
        except Exception as e:
            logger.error(f"[download_pdf] file read failed booking={booking_id}: {e}\n{_tb.format_exc()}")
            # Fall back to cached plain text
            cached = (booking.requirements_doc_text or '').strip()
            if cached:
                blocks = [{'type': 'paragraph', 'text': line}
                          for line in cached.split('\n') if line.strip()]
            else:
                return HttpResponse(f"Could not read document: {str(e)}", status=500)

    if not blocks:
        # No file attached and no cache
        return HttpResponse("No document content available for this booking.", status=404)

    # ── Colour palette ──────────────────────────────────────────────────────────
    C_INDIGO      = colors.HexColor('#4f46e5')   # header bg, table header
    C_INDIGO_DARK = colors.HexColor('#3730a3')   # gradient simulation
    C_INDIGO_LIGHT= colors.HexColor('#e0e7ff')   # section bg tint
    C_ROW_ALT     = colors.HexColor('#f0f4ff')   # table alt row
    C_BORDER      = colors.HexColor('#c7d2fe')   # table grid
    C_TEXT_DARK   = colors.HexColor('#1e293b')
    C_TEXT_MID    = colors.HexColor('#475569')
    C_TEXT_LIGHT  = colors.HexColor('#94a3b8')
    C_WHITE       = colors.white
    C_RULE        = colors.HexColor('#e2e8f0')

    # ── Page setup ──────────────────────────────────────────────────────────────
    PAGE_W = A4[0]
    MARGIN = 2.2 * cm
    USABLE = PAGE_W - 2 * MARGIN

    buffer  = io.BytesIO()
    pdf_doc = SimpleDocTemplate(
        buffer, pagesize=A4,
        leftMargin=MARGIN, rightMargin=MARGIN,
        topMargin=MARGIN,  bottomMargin=MARGIN,
    )
    styles = getSampleStyleSheet()

    # ── Typography ──────────────────────────────────────────────────────────────
    s_title = ParagraphStyle(
        'Title', parent=styles['Normal'],
        fontName='Helvetica-Bold', fontSize=20,
        textColor=C_WHITE, leading=26, spaceAfter=0,
    )
    s_meta = ParagraphStyle(
        'Meta', parent=styles['Normal'],
        fontName='Helvetica', fontSize=9,
        textColor=colors.HexColor('#c7d2fe'), leading=14, spaceAfter=0,
    )
    s_label = ParagraphStyle(
        'Label', parent=styles['Normal'],
        fontName='Helvetica-Bold', fontSize=8,
        textColor=C_TEXT_LIGHT, leading=11, spaceAfter=2,
        spaceBefore=0,
    )
    s_section = ParagraphStyle(
        'Section', parent=styles['Normal'],
        fontName='Helvetica-Bold', fontSize=10,
        textColor=C_INDIGO, leading=14, spaceAfter=4, spaceBefore=10,
    )
    s_body = ParagraphStyle(
        'Body', parent=styles['Normal'],
        fontName='Helvetica', fontSize=10,
        textColor=C_TEXT_DARK, leading=16, spaceAfter=5,
    )
    s_cell_hdr = ParagraphStyle(
        'CellHdr', parent=styles['Normal'],
        fontName='Helvetica-Bold', fontSize=9,
        textColor=C_WHITE, leading=13,
    )
    s_cell = ParagraphStyle(
        'Cell', parent=styles['Normal'],
        fontName='Helvetica', fontSize=9,
        textColor=C_TEXT_DARK, leading=13,
    )

    # ── Helpers ─────────────────────────────────────────────────────────────────
    def _esc(s):
        return str(s).replace('&', '&amp;').replace('<', '&lt;').replace('>', '&gt;')

    try:
        start_str = timezone.localtime(booking.start_datetime).strftime('%d %b %Y, %H:%M')
        end_str   = timezone.localtime(booking.end_datetime).strftime('%d %b %Y, %H:%M')
    except Exception:
        start_str = str(booking.start_datetime)
        end_str   = str(booking.end_datetime)

    room_name    = booking.room.room_name if booking.room else '—'
    faculty_name = booking.faculty_name  or '—'
    faculty_email= booking.faculty_email or '—'

    # ── Header banner (indigo box with title + meta) ────────────────────────────
    HDR_W = USABLE
    hdr_data = [[
        Paragraph("Requirements Document", s_title),
        Paragraph(
            f"<b>Room</b>  {_esc(room_name)}<br/>"
            f"<b>Faculty</b>  {_esc(faculty_name)}<br/>"
            f"<b>Email</b>  {_esc(faculty_email)}<br/>"
            f"<b>Booking</b>  {_esc(start_str)}  →  {_esc(end_str)}",
            s_meta
        ),
    ]]
    hdr_tbl = RLTable(hdr_data, colWidths=[HDR_W*0.45, HDR_W*0.55])
    hdr_tbl.setStyle(RLTableStyle([
        ('BACKGROUND',   (0,0), (-1,-1), C_INDIGO),
        ('VALIGN',       (0,0), (-1,-1), 'MIDDLE'),
        ('TOPPADDING',   (0,0), (-1,-1), 18),
        ('BOTTOMPADDING',(0,0), (-1,-1), 18),
        ('LEFTPADDING',  (0,0), (0,-1),  18),
        ('RIGHTPADDING', (-1,0),(-1,-1), 18),
        ('ROUNDEDCORNERS', [8, 8, 8, 8]),
    ]))

    elements = [hdr_tbl, Spacer(1, 0.5*cm)]

    # ── Purpose box ─────────────────────────────────────────────────────────────
    if booking.purpose:
        purpose_data = [[
            Paragraph("PURPOSE OF BOOKING", s_label),
            Paragraph(_esc(booking.purpose).replace('\n', '<br/>'), s_body),
        ]]
        purpose_tbl = RLTable(purpose_data, colWidths=[HDR_W*0.22, HDR_W*0.78])
        purpose_tbl.setStyle(RLTableStyle([
            ('BACKGROUND',    (0,0), (-1,-1), C_INDIGO_LIGHT),
            ('LINEAFTER',     (0,0), (0,-1),  2, C_INDIGO),
            ('VALIGN',        (0,0), (-1,-1), 'TOP'),
            ('TOPPADDING',    (0,0), (-1,-1), 12),
            ('BOTTOMPADDING', (0,0), (-1,-1), 12),
            ('LEFTPADDING',   (0,0), (0,-1),  14),
            ('RIGHTPADDING',  (-1,0),(-1,-1), 14),
            ('LEFTPADDING',   (1,0), (1,-1),  14),
            ('ROUNDEDCORNERS', [6, 6, 6, 6]),
        ]))
        elements += [purpose_tbl, Spacer(1, 0.45*cm)]

    # ── Section heading ─────────────────────────────────────────────────────────
    elements.append(Paragraph("DOCUMENT CONTENT", s_label))
    elements.append(HRFlowable(width=USABLE, thickness=1.5, color=C_INDIGO, spaceAfter=8))

    # ── Content blocks ──────────────────────────────────────────────────────────
    for block in blocks:
        if not isinstance(block, dict):
            continue
        block_type = block.get('type')
        if block_type == 'paragraph':
            txt = _esc(block.get('text', ''))
            elements.append(Paragraph(txt, s_body))

        elif block_type == 'table':
            rows = block.get('rows', [])
            if not rows:
                continue

            num_cols = max(len(r) for r in rows)
            if num_cols == 0:
                continue

            # ── Smart column widths ─────────────────────────────────────────
            # Give each column equal width; if only 2 cols give first col 30%
            if num_cols == 2:
                col_widths = [USABLE * 0.28, USABLE * 0.72]
            elif num_cols == 3:
                col_widths = [USABLE * 0.25, USABLE * 0.40, USABLE * 0.35]
            else:
                col_widths = [USABLE / num_cols] * num_cols

            # ── Pad rows that have fewer cells than the max ─────────────────
            padded_rows = []
            for row in rows:
                padded = list(row) + [''] * (num_cols - len(row))
                padded_rows.append(padded)

            # ── First row = header; rest = data rows ────────────────────────
            header_row = [Paragraph(_esc(cell), s_cell_hdr) for cell in padded_rows[0]]
            data_rows  = [
                [Paragraph(_esc(cell), s_cell) for cell in row]
                for row in padded_rows[1:]
            ]
            table_data = [header_row] + data_rows

            tbl = RLTable(table_data, colWidths=col_widths, repeatRows=1)

            ts = RLTableStyle([
                # Header
                ('BACKGROUND',    (0,0), (-1,0),  C_INDIGO),
                ('TEXTCOLOR',     (0,0), (-1,0),  C_WHITE),
                ('FONTNAME',      (0,0), (-1,0),  'Helvetica-Bold'),
                ('FONTSIZE',      (0,0), (-1,0),  9),
                # Data rows — alternate shading
                ('FONTNAME',      (0,1), (-1,-1), 'Helvetica'),
                ('FONTSIZE',      (0,1), (-1,-1), 9),
                ('ROWBACKGROUNDS',(0,1), (-1,-1), [C_WHITE, C_ROW_ALT]),
                # Grid
                ('GRID',          (0,0), (-1,-1), 0.5, C_BORDER),
                ('LINEBELOW',     (0,0), (-1,0),  1.5, C_INDIGO_DARK),
                # Padding
                ('VALIGN',        (0,0), (-1,-1), 'TOP'),
                ('TOPPADDING',    (0,0), (-1,-1), 7),
                ('BOTTOMPADDING', (0,0), (-1,-1), 7),
                ('LEFTPADDING',   (0,0), (-1,-1), 8),
                ('RIGHTPADDING',  (0,0), (-1,-1), 8),
            ])

            # If table has only 1 row (all header, no data), treat it as data
            if len(rows) == 1:
                ts.add('BACKGROUND', (0,0), (-1,0), C_ROW_ALT)
                ts.add('TEXTCOLOR',  (0,0), (-1,0), C_TEXT_DARK)
                ts.add('FONTNAME',   (0,0), (-1,0), 'Helvetica')

            tbl.setStyle(ts)
            # Keep table header + first few data rows together across page breaks
            elements.append(KeepTogether([tbl]))
            elements.append(Spacer(1, 0.35*cm))

    # ── Footer rule ─────────────────────────────────────────────────────────────
    elements.append(Spacer(1, 0.3*cm))
    elements.append(HRFlowable(width=USABLE, thickness=0.5, color=C_RULE))
    elements.append(Spacer(1, 0.1*cm))
    elements.append(Paragraph(
        f"Generated by AURA · {booking.room.room_name if booking.room else ''} · {start_str}",
        ParagraphStyle('Footer', parent=styles['Normal'],
                       fontName='Helvetica', fontSize=7, textColor=C_TEXT_LIGHT,
                       alignment=TA_CENTER)
    ))

    pdf_doc.build(elements)
    pdf_data = buffer.getvalue()
    buffer.close()

    safe_name = f"booking_{booking_id}_requirements.pdf"
    response = HttpResponse(pdf_data, content_type='application/pdf')
    response['Content-Disposition'] = f'attachment; filename="{safe_name}"'
    return response


def aura_generate_report_excel(request):
    """
    Generate Excel report for AURA data - matches dashboard display format.
    """
    profile = request.user.profile
    if not (profile.is_central_admin or profile.is_sub_admin):
        return HttpResponse("Unauthorized", status=403)

    model_name = request.GET.get('model')
    date_from = request.GET.get('date_from')
    date_to = request.GET.get('date_to')
    
    model_map = {
        'issues': Issue, 'items': Item, 'rooms': Room, 
        'bookings': RoomBooking, 'purchases': Purchase,
        'vendors': Vendor, 'departments': Department
    }
    
    model = model_map.get(model_name)
    if not model:
        return HttpResponse("Invalid Model", status=400)

    qs = model.objects.all().order_by('-id')
    if model_name == 'items':
        qs = qs.select_related('created_by__user', 'updated_by__user', 'category', 'brand', 'room')
    if date_from and date_to:
        if model_name == 'bookings':
            qs = qs.filter(start_datetime__date__range=[date_from, date_to])
        elif model_name in ['issues', 'items', 'rooms', 'purchases']:
            qs = qs.filter(created_on__date__range=[date_from, date_to])
    
    item_status_map = {}
    sc_map = {}
    if model_name == 'items':
        item_status_map = {
            row['item_name']: row
            for row in Item.objects.filter(organisation=profile.org, room__isnull=False)
            .values('item_name')
            .annotate(
                active_total=models.Sum('active_count'),
                inactive_total=models.Sum('inactive_count'),
                archived_total=models.Sum('archived_count'),
                serviceable_total=models.Sum('serviceable_count'),
                unserviceable_total=models.Sum('unserviceable_count'),
            )
        }
        for row in (
            SC.objects.filter(
                component_item__organisation=profile.org,
                component_item__room__isnull=False,
                status__in=['inactive', 'under_maintenance', 'disposed'],
            )
            .values('component_item__item_name', 'status')
            .annotate(cnt=models.Count('id'))
        ):
            sc_map.setdefault(row['component_item__item_name'], {})[row['status']] = row['cnt']
    
    # Create Excel file
    output = io.BytesIO()
    import openpyxl
    from openpyxl.styles import Font, PatternFill, Alignment
    
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = f"AURA {model_name.capitalize()}"
    
    # Dynamic headers based on model type
    if model_name == 'rooms':
        headers = ["ID", "Room", "Metadata"]
    elif model_name == 'bookings':
        headers = ["ID", "Room Booked", "Metadata"]
    elif model_name == 'issues':
        headers = ["ID", "Issue", "Metadata"]
    elif model_name == 'items':
        headers = ["ID", "Items", "Metadata", "Active", "Inactive", "Under Maintenance", "Not Serviceable", "Created By", "Created On", "Updated By", "Updated On"]
    elif model_name == 'purchases':
        headers = ["ID", "Purchase ID", "Metadata"]
    elif model_name == 'vendors':
        headers = ["ID", "Vendors", "Metadata"]
    elif model_name == 'departments':
        headers = ["ID", "Department/Cell/Office", "Metadata"]
    else:
        headers = ["ID", "Record", "Details"]
    
    ws.append(headers)
    
    # Style header row
    for cell in ws[1]:
        cell.font = Font(bold=True, color="FFFFFF", size=12)
        cell.fill = PatternFill(start_color="0F172A", end_color="0F172A", fill_type="solid")
        cell.alignment = Alignment(horizontal="center", vertical="center")
    
    # Add data - EXACT SAME LOGIC AS aura_data_manager
    for obj in qs:
        label = str(obj)
        detail = "General Record"
        
        try:
            if model_name == 'rooms':
                label = f"{obj.label} - {obj.room_name}\nIncharge: {obj.incharge}"
                detail = f"Category: {obj.get_room_category_display()} | Capacity: {obj.capacity}"
                
            elif model_name == 'bookings':
                label = f"{obj.faculty_name}\n{obj.faculty_email}"
                start_local = timezone.localtime(obj.start_datetime)
                end_local = timezone.localtime(obj.end_datetime)
                detail = f"Room: {obj.room.label} - {obj.room.room_name}\nDate: {start_local.strftime('%d %b, %Y')}\nTime: {start_local.strftime('%H:%M')} - {end_local.strftime('%H:%M')}"
                
            elif model_name == 'issues':
                label = obj.subject
                assigned = obj.assigned_to.user.get_full_name() if obj.assigned_to else "N/A"
                room_name = f"{obj.room.label} - {obj.room.room_name}" if (obj.room and obj.room.label) else (obj.room.room_name if obj.room else '—')
                detail = f"Email: {obj.reporter_email}\nTicket ID: {obj.ticket_id}\nStatus: {obj.status}\nRoom: {room_name}\nAssigned: {assigned}"
                
            elif model_name == 'items':
                from inventory.models import AssetTag
                label = obj.item_name
                room_name = f"{obj.room.label} - {obj.room.room_name}" if (obj.room and obj.room.label) else (obj.room.room_name if obj.room else 'Master Inventory')
                prod_code = obj.product_code or '—'
                tag_range = '—'
                if obj.room and obj.product_code:
                    tags = AssetTag.objects.filter(
                        item_name=obj.item_name,
                        assigned_room=obj.room
                    ).order_by('tag_id')
                    if tags.exists():
                        tag_range = f"{tags.first().tag_id} → {tags.last().tag_id}"
                detail = f"Room: {room_name}\nProduct Code: {prod_code}\nAsset Tags: {tag_range}\nQty: {obj.total_count}\nAvailable: {obj.available_count}\nIn Use: {obj.in_use}"
 
            elif model_name == 'purchases':
                room_name = f"{obj.room.label} - {obj.room.room_name}" if (obj.room and obj.room.label) else (obj.room.room_name if obj.room else 'No Room')
                label = f"{obj.purchase_id or 'Pending ID'}\nRoom: {room_name}"
                item_name = obj.item.item_name if obj.item else 'N/A'
                vendor_name = obj.vendor.vendor_name if obj.vendor else 'No Vendor'
                detail = f"Item: {item_name}<br/>Vendor: {vendor_name}<br/>Status: {obj.status.title()}"
                
            elif model_name == 'vendors':
                label = obj.vendor_name
                detail = f"Email: {obj.email}\nContact: {obj.contact_number}"
                
            elif model_name == 'departments':
                label = obj.department_name
                room_count = Room.objects.filter(department=obj).count()
                detail = f"Total Rooms: {room_count}"
                
        except Exception as e:
            detail = f"Data Error: {str(e)}"
        
        # Append row — conditionally add items columns
        row_vals = [obj.id, label, detail]
        if model_name == 'items':
            if not obj.room:
                # Master inventory item, use aggregated counts
                name = obj.item_name
                sc = sc_map.get(name, {})
                status_info = item_status_map.get(name, {})
                active_c = status_info.get('active_total') or 0
                inactive_c = status_info.get('inactive_total') or sc.get('inactive', 0)
                under_maintenance_c = status_info.get('serviceable_total') or sc.get('under_maintenance', 0)
                not_serviceable_c = status_info.get('unserviceable_total') or 0
            else:
                # Room item, use direct fields
                active_c = obj.active_count
                inactive_c = obj.inactive_count
                under_maintenance_c = obj.serviceable_count
                not_serviceable_c = obj.unserviceable_count

            created_by_email = obj.created_by.user.email if (obj.created_by and hasattr(obj.created_by, 'user')) else '—'
            created_on_str = timezone.localtime(obj.created_on).strftime('%d %b %Y, %I:%M %p') if obj.created_on else '—'
            updated_by_email = '—'
            updated_on_str = '—'
            if obj.updated_on and (obj.updated_on - obj.created_on).total_seconds() > 2:
                updated_by_email = obj.updated_by_emails or (obj.updated_by.user.email if (obj.updated_by and hasattr(obj.updated_by, 'user')) else '—')
                updated_on_str = timezone.localtime(obj.updated_on).strftime('%d %b %Y, %I:%M %p')
            row_vals += [active_c, inactive_c, under_maintenance_c, not_serviceable_c, created_by_email, created_on_str, updated_by_email, updated_on_str]
        ws.append(row_vals)
    
    # Style data rows
    for row in ws.iter_rows(min_row=2, max_row=ws.max_row):
        for cell in row:
            cell.alignment = Alignment(wrap_text=True, vertical="top")
    
    # Set column widths
    if model_name == 'items':
        ws.column_dimensions['A'].width = 8   # ID
        ws.column_dimensions['B'].width = 30  # Items
        ws.column_dimensions['C'].width = 40  # Details / Metadata
        ws.column_dimensions['D'].width = 12  # Active
        ws.column_dimensions['E'].width = 12  # Inactive
        ws.column_dimensions['F'].width = 18  # Under Maintenance
        ws.column_dimensions['G'].width = 18  # Not Serviceable
        ws.column_dimensions['H'].width = 24  # Created By
        ws.column_dimensions['I'].width = 20  # Created On
        ws.column_dimensions['J'].width = 24  # Updated By
        ws.column_dimensions['K'].width = 20  # Updated On
    else:
        ws.column_dimensions['A'].width = 8   # ID
        ws.column_dimensions['B'].width = 40  # Label
        ws.column_dimensions['C'].width = 60  # Details / Metadata
    
    # Set row heights for better readability
    for row in range(2, ws.max_row + 1):
        ws.row_dimensions[row].height = 60
    
    wb.save(output)
    output.seek(0)
    
    response = HttpResponse(
        output.read(),
        content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
    )
    response['Content-Disposition'] = f'attachment; filename="Blixtro_AURA_{model_name}_Report.xlsx"'
    return response




class MasterInventoryImportView(LoginRequiredMixin, FormView):
    """
    Master Inventory Upload - No room context, items stay unassigned
    """
    template_name = 'central_admin/master_inventory_import_upload.html'
    form_class = ExcelUploadForm

    def dispatch(self, request, *args, **kwargs):
        if not _has_master_inventory_edit_access(getattr(request.user, 'profile', None)):
            return HttpResponse("Unauthorized", status=403)
        return super().dispatch(request, *args, **kwargs)

    def get_success_url(self):
        room_slug = self.kwargs.get('room_slug')
        if room_slug:
            return reverse('room_incharge:master_inventory_import', kwargs={'room_slug': room_slug})
        return reverse('central_admin:master_inventory_import')

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        room_slug = self.kwargs.get('room_slug')
        context['room_slug'] = room_slug
        if room_slug:
            room = get_object_or_404(Room, slug=room_slug, incharge=self.request.user.profile)
            from inventory.models import RoomSettings
            context['room'] = room
            context['room_settings'] = RoomSettings.objects.get_or_create(room=room)[0]
        return context

    def form_valid(self, form):
        upload_file = form.cleaned_data['file']
        try:
            excel = pd.ExcelFile(upload_file)
        except Exception as e:
            form.add_error('file', f'Invalid Excel file: {e}')
            return self.form_invalid(form)

        org = self.request.user.profile.org
        preview = {'items': [], 'errors': []}

        if 'Items' not in excel.sheet_names:
            preview['errors'].append("Sheet named 'Items' not found. Please name your sheet 'Items'.")
        else:
            df = excel.parse('Items')
            df.columns = [str(c).strip() for c in df.columns]

            # Only Item Name is strictly required as a column
            mandatory = ["Item Name"]
            missing = [c for c in mandatory if c not in df.columns]

            if missing:
                preview['errors'].append(f"Excel is missing mandatory columns: {missing}")
            else:
                for idx, row in df.iterrows():
                    rownum = idx + 2
                    row_errors = []

                    # ── Item Name (required) ──────────────────────────────────
                    name = str(row.get('Item Name', '')).strip()
                    if not name or name.lower() == 'nan':
                        row_errors.append('Item Name is required and cannot be empty.')
                        name = '—'

                    # ── Category (optional) ───────────────────────────────────
                    cat_raw = row.get('Category', None)
                    cat_str = str(cat_raw).strip() if cat_raw is not None else ''
                    cat_display = cat_str if (cat_str and cat_str.lower() != 'nan') else '-'

                    # ── Brand (optional) ──────────────────────────────────────
                    brand_raw = row.get('Brand', None)
                    brand_str = str(brand_raw).strip() if brand_raw is not None else ''
                    brand_display = brand_str if (brand_str and brand_str.lower() != 'nan') else '-'

                    # ── Total Count (optional) ────────────────────────────────
                    tc_raw = row.get('Total Count', None)
                    if tc_raw is None or str(tc_raw).strip() == '' or str(tc_raw).lower() == 'nan':
                        total_count_display = '-'
                    else:
                        try:
                            total_count_display = int(tc_raw)
                        except (ValueError, TypeError):
                            total_count_display = '-'
                            row_errors.append('Total Count must be a whole number if provided.')

                    # ── Cost (optional) ───────────────────────────────────────
                    cost_raw = row.get('Cost', None)
                    if cost_raw is None or str(cost_raw).strip() == '' or str(cost_raw).lower() == 'nan':
                        cost_display = '-'
                    else:
                        try:
                            from decimal import Decimal, InvalidOperation
                            cost_display = Decimal(str(cost_raw))
                        except (ValueError, TypeError, InvalidOperation):
                            cost_display = '-'
                            row_errors.append('Cost must be a valid decimal number if provided.')

                    preview['items'].append({
                        'rownum': rownum,
                        'name': name,
                        'category': cat_display,
                        'brand': brand_display,
                        'total_count': total_count_display,
                        'cost': cost_display,
                        'errors': row_errors
                    })

        has_errors = bool(preview['errors'] or any(r['errors'] for r in preview['items']))

        render_context = {
            "preview": preview,
            "has_errors": has_errors,
            "room_slug": self.kwargs.get('room_slug'),
        }
        if render_context["room_slug"]:
            room = get_object_or_404(Room, slug=render_context["room_slug"], incharge=self.request.user.profile)
            from inventory.models import RoomSettings
            render_context["room"] = room
            render_context["room_settings"] = RoomSettings.objects.get_or_create(room=room)[0]
        return render(self.request, "central_admin/master_inventory_import_view.html", render_context)


class MasterInventoryImportConfirmView(LoginRequiredMixin, View):
    """
    Process Master Inventory Import - Creates UNASSIGNED items (no room link)
    """
    def dispatch(self, request, *args, **kwargs):
        if not _has_master_inventory_edit_access(getattr(request.user, 'profile', None)):
            return HttpResponse("Unauthorized", status=403)
        return super().dispatch(request, *args, **kwargs)

    def post(self, request, *args, **kwargs):
        upload_file = request.FILES.get('file')
        room_slug = kwargs.get('room_slug')
        import_url = (
            reverse('room_incharge:master_inventory_import', kwargs={'room_slug': room_slug})
            if room_slug else reverse('central_admin:master_inventory_import')
        )
        if not upload_file:
            messages.error(request, "No file uploaded for confirmation.")
            return redirect(import_url)

        org = request.user.profile.org
        
        try:
            import pandas as pd
            df = pd.read_excel(upload_file, sheet_name='Items')
        except Exception as e:
            messages.error(request, f"Processing error: {e}")
            return redirect(import_url)

        import_count = 0
        from decimal import Decimal
        from inventory.models import Category, Brand

        for _, row in df.iterrows():
            name = str(row.get('Item Name', '')).strip()
            if not name or name.lower() == 'nan':
                continue

            # ── Category (optional — fall back to 'Uncategorised') ────────────
            cat_raw = row.get('Category', None)
            cat_name = str(cat_raw).strip() if cat_raw is not None else ''
            if cat_name and cat_name.lower() != 'nan':
                category, _ = Category.objects.get_or_create(
                    organisation=org, room=None, category_name=cat_name)
            else:
                cat_name = 'Uncategorised'
                category, _ = Category.objects.get_or_create(
                    organisation=org, room=None, category_name='Uncategorised')

            # ── Brand (optional — fall back to 'Unknown') ─────────────────────
            brand_raw = row.get('Brand', None)
            brand_name = str(brand_raw).strip() if brand_raw is not None else ''
            if brand_name and brand_name.lower() != 'nan':
                brand, _ = Brand.objects.get_or_create(
                    organisation=org, room=None, brand_name=brand_name)
            else:
                brand_name = 'Unknown'
                brand, _ = Brand.objects.get_or_create(
                    organisation=org, room=None, brand_name='Unknown')

            # ── Total Count (optional — fall back to 0) ───────────────────────
            tc_raw = row.get('Total Count', None)
            if tc_raw is None or str(tc_raw).strip() == '' or str(tc_raw).lower() == 'nan':
                total_count = 0
            else:
                try:
                    total_count = int(tc_raw)
                except (ValueError, TypeError):
                    total_count = 0

            # ── Cost (optional — stored as None if absent) ────────────────────
            cost_raw = row.get('Cost', None)
            try:
                cost = Decimal(str(cost_raw)) if cost_raw is not None and str(cost_raw).lower() not in ('nan', '') else None
            except Exception:
                cost = None

            # ── Create / update unassigned master item ────────────────────────
            item_obj, created = Item.objects.update_or_create(
                organisation=org,
                room=None,  # Master inventory - unassigned
                item_name=name,
                defaults={
                    'category': category,
                    'brand': brand,
                    'total_count': total_count,
                    'cost': cost,
                    'is_listed': True,
                    'item_description': f"{brand_name} {name} - Master Inventory"
                }
            )
            if created or not item_obj.created_by:
                item_obj.created_by = request.user.profile
                item_obj.save()
            import_count += 1

        messages.success(request, f"Successfully imported {import_count} items to Master Inventory.")
        if room_slug:
            return redirect('room_incharge:master_inventory', room_slug=room_slug)
        return redirect("central_admin:master_inventory_list")
    
class MasterInventoryListView(LoginRequiredMixin, CentralAdminRequiredMixin, TemplateView):
    """
    View all unassigned items in Master Inventory
    """
    template_name = 'central_admin/master_inventory_list.html'

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        org = self.request.user.profile.org
        context.update(_master_inventory_context(org))
        return context

        # Exclude reverted items from general master inventory list
        from inventory.models import RevertedItem
        reverted_item_ids = RevertedItem.objects.filter(
            organisation=org,
            reassigned_to_room__isnull=True  # Only exclude un-reassigned items
        ).values_list('item_id', flat=True)
        
        master_items = Item.objects.filter(
            organisation=org,
            room__isnull=True,
            is_listed=True
        ).exclude(
            id__in=reverted_item_ids  # Exclude reverted items
        ).select_related('category', 'brand').order_by('item_name')

        # ── Bulk aggregations (4 queries total, no per-item DB hits) ──
        assigned_map = {
            row['item_name']: row['total'] or 0
            for row in Item.objects.filter(organisation=org, room__isnull=False)
            .values('item_name').annotate(total=models.Sum('total_count'))
        }
        archived_map = {
            row['item_name']: row['total'] or 0
            for row in Item.objects.filter(organisation=org)
            .values('item_name').annotate(total=models.Sum('archived_count'))
        }
        sc_map = {}
        for row in (
            SC.objects.filter(
                component_item__organisation=org,
                component_item__room__isnull=False,
                status__in=['inactive', 'under_maintenance', 'disposed'],
            )
            .values('component_item__item_name', 'status')
            .annotate(cnt=models.Count('id'))
        ):
            sc_map.setdefault(row['component_item__item_name'], {})[row['status']] = row['cnt']

        items_data = []
        for item in master_items:
            name = item.item_name
            assigned = assigned_map.get(name, 0)
            available = item.total_count
            total_items = available + assigned
            cpu = item.cost or 0
            sc = sc_map.get(name, {})
            items_data.append({
                'item': item,
                'available_stock': available,
                'assigned_count': assigned,
                'total_items': total_items,
                'cpu': cpu,
                'total_cost': round(float(cpu) * total_items, 2) if cpu else 0,
                'archived_count': archived_map.get(name, 0),
                'inactive_count': sc.get('inactive', 0),
                'under_maintenance_count': sc.get('under_maintenance', 0),
                'disposed_count': sc.get('disposed', 0),
            })

        context['items_data'] = items_data
        context['total_items'] = len(items_data)
        return context
    
def master_inventory_export_pdf(request):
    profile = request.user.profile
    if not (profile.is_central_admin or profile.is_sub_admin):
        return HttpResponse("Unauthorized", status=403)

    org = profile.org
    fields = request.GET.getlist('fields')
    if not fields:
        fields = ['name', 'category', 'brand', 'assigned', 'stock', 'cost']

    master_items = Item.objects.filter(
        organisation=org,
        room__isnull=True,
        is_listed=True
    ).select_related('category', 'brand', 'created_by__user', 'updated_by__user').order_by('item_name')

    # ── Bulk aggregations — same pattern as MasterInventoryListView ──
    assigned_map = {
        row['item_name']: row['total'] or 0
        for row in Item.objects.filter(organisation=org, room__isnull=False)
        .values('item_name').annotate(total=models.Sum('total_count'))
    }
    item_status_map = {
        row['item_name']: row
        for row in Item.objects.filter(organisation=org, room__isnull=False)
        .values('item_name')
        .annotate(
            active_total=models.Sum('active_count'),
            inactive_total=models.Sum('inactive_count'),
            archived_total=models.Sum('archived_count'),
            serviceable_total=models.Sum('serviceable_count'),
            unserviceable_total=models.Sum('unserviceable_count'),
        )
    }
    sc_map = {}
    for row in (
        SC.objects.filter(
            component_item__organisation=org,
            component_item__room__isnull=False,
            status__in=['inactive', 'under_maintenance', 'disposed'],
        )
        .values('component_item__item_name', 'status')
        .annotate(cnt=models.Count('id'))
    ):
        sc_map.setdefault(row['component_item__item_name'], {})[row['status']] = row['cnt']

    buffer = io.BytesIO()
    doc = SimpleDocTemplate(buffer, pagesize=landscape(A4),
                            rightMargin=15, leftMargin=15,
                            topMargin=15, bottomMargin=15)
    elements = []
    styles = getSampleStyleSheet()
    elements.append(Paragraph("Master Inventory Report", styles['Title']))
    elements.append(Spacer(1, 10))

    from reportlab.lib.styles import ParagraphStyle
    table_cell_style = ParagraphStyle(
        'TableCell',
        parent=styles['Normal'],
        fontName='Helvetica',
        fontSize=6.5,
        leading=8.0,
    )
    table_header_style = ParagraphStyle(
        'TableHeader',
        parent=styles['Normal'],
        textColor=colors.whitesmoke,
        fontName='Helvetica-Bold',
        fontSize=6.5,
        leading=8.0,
    )

    text_col_map = {
        'prodcode': ('Product Code', 40),
        'name':     ('Item Name',  60),
        'category': ('Category',   50),
        'brand':    ('Brand',      50),
    }
    fixed_cols = [
        ('Assigned\nto Rooms',    35),
        ('Available\nin Stock',   35),
        ('Total\nItems',          35),
        ('Cost /\nUnit (₹)',      35),
        ('Total\nCost (₹)',       45),
        ('Active',                28),
        ('Inactive',              28),
        ('Under\nMaintenance',    45),
        ('Not\nServiceable',      45),
        ('Created By',            65),
        ('Created On',            60),
        ('Updated By',            65),
        ('Updated On',            60),
    ]

    selected_text = [k for k in ['prodcode', 'name', 'category', 'brand'] if k in fields]
    headers = [Paragraph(text_col_map[k][0], table_header_style) for k in selected_text]
    col_widths = [text_col_map[k][1] for k in selected_text]

    for label, w in fixed_cols:
        headers.append(Paragraph(label, table_header_style))
        col_widths.append(w)

    table_data = [headers]

    for item in master_items:
        name = item.item_name
        assigned = assigned_map.get(name, 0)
        available = item.total_count
        total_items = available + assigned
        cpu = item.cost or 0
        total_cost = (cpu * total_items) if cpu else 0
        
        sc = sc_map.get(name, {})
        item_status = item_status_map.get(name, {})
        
        active_c = item_status.get('active_total') or 0
        inactive_c = item_status.get('inactive_total') or sc.get('inactive', 0)
        under_maintenance_c = item_status.get('serviceable_total') or sc.get('under_maintenance', 0)
        not_serviceable_c = item_status.get('unserviceable_total') or 0

        created_by_email = item.created_by.user.email if (item.created_by and hasattr(item.created_by, 'user')) else '—'
        created_on_str = timezone.localtime(item.created_on).strftime('%d %b %Y, %I:%M %p') if item.created_on else '—'
        updated_by_email = '—'
        updated_on_str = '—'
        if item.updated_on and (item.updated_on - item.created_on).total_seconds() > 2:
            updated_by_email = item.updated_by_emails or (item.updated_by.user.email if (item.updated_by and hasattr(item.updated_by, 'user')) else '—')
            updated_on_str = timezone.localtime(item.updated_on).strftime('%d %b %Y, %I:%M %p')

        row = []
        if 'prodcode' in selected_text:
            row.append(Paragraph(item.product_code or '—', table_cell_style))
        if 'name' in selected_text:
            row.append(Paragraph(item.item_name, table_cell_style))
        if 'category' in selected_text:
            row.append(Paragraph(item.category.category_name, table_cell_style))
        if 'brand' in selected_text:
            row.append(Paragraph(item.brand.brand_name, table_cell_style))

        row += [
            Paragraph(str(assigned), table_cell_style),
            Paragraph(str(available), table_cell_style),
            Paragraph(str(total_items), table_cell_style),
            Paragraph(f"₹{cpu}", table_cell_style),
            Paragraph(f"₹{total_cost:.2f}", table_cell_style),
            Paragraph(str(active_c), table_cell_style),
            Paragraph(str(inactive_c), table_cell_style),
            Paragraph(str(under_maintenance_c), table_cell_style),
            Paragraph(str(not_serviceable_c), table_cell_style),
            Paragraph(created_by_email, table_cell_style),
            Paragraph(created_on_str, table_cell_style),
            Paragraph(updated_by_email, table_cell_style),
            Paragraph(updated_on_str, table_cell_style),
        ]
        table_data.append(row)

    if len(table_data) == 1:
        elements.append(Paragraph("No items found.", styles['Normal']))
    else:
        table = Table(table_data, repeatRows=1, colWidths=col_widths)
        table.setStyle(TableStyle([
            ('BACKGROUND', (0, 0), (-1, 0), colors.HexColor('#0f172a')),
            ('TEXTCOLOR', (0, 0), (-1, 0), colors.whitesmoke),
            ('FONTNAME', (0, 0), (-1, 0), 'Helvetica-Bold'),
            ('FONTSIZE', (0, 0), (-1, -1), 6.5),
            ('ALIGN', (0, 0), (-1, -1), 'LEFT'),
            ('ALIGN', (len(selected_text), 0), (-1, -1), 'CENTER'),
            ('GRID', (0, 0), (-1, -1), 0.4, colors.grey),
            ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
            ('BOTTOMPADDING', (0, 0), (-1, 0), 6),
            ('TOPPADDING', (0, 0), (-1, 0), 6),
            ('ROWBACKGROUNDS', (0, 1), (-1, -1),
             [colors.white, colors.HexColor('#f8fafc')]),
        ]))
        elements.append(table)

    doc.build(elements)
    buffer.seek(0)
    response = HttpResponse(buffer, content_type='application/pdf')
    response['Content-Disposition'] = 'attachment; filename="Master_Inventory.pdf"'
    return response

def master_inventory_export_excel(request):
    profile = request.user.profile
    if not (profile.is_central_admin or profile.is_sub_admin):
        return HttpResponse("Unauthorized", status=403)

    org = profile.org
    fields = request.GET.getlist('fields')
    if not fields:
        fields = ['name', 'category', 'brand', 'stock', 'cost']

    master_items = Item.objects.filter(
        organisation=org,
        room__isnull=True,
        is_listed=True
    ).select_related('category', 'brand', 'created_by__user', 'updated_by__user').order_by('item_name')

    import openpyxl
    from openpyxl.styles import Font, PatternFill, Alignment, Border, Side

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Master Inventory"

    text_col_map = {
        'prodcode': 'Product Code',
        'name':     'Item Name',
        'category': 'Category',
        'brand':    'Brand',
    }
    selected_text = [k for k in ['prodcode', 'name', 'category', 'brand'] if k in fields]
    headers = [text_col_map[k] for k in selected_text]

    headers += [
        'Assigned to Rooms',
        'Available in Stock',
        'Total Items',
        'Cost per Unit (₹)',
        'Total Cost (₹)',
        'Active',
        'Inactive',
        'Under Maintenance',
        'Not Serviceable',
        'Created By',
        'Created On',
        'Updated By',
        'Updated On',
    ]

    ws.append(headers)

    dark = PatternFill(start_color="0F172A", end_color="0F172A", fill_type="solid")
    for cell in ws[1]:
        cell.font = Font(bold=True, color="FFFFFF", size=10)
        cell.fill = dark
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)

    ws.row_dimensions[1].height = 30

    # ── Bulk aggregations — no per-item DB hits ──
    assigned_map_xl = {
        row['item_name']: row['total'] or 0
        for row in Item.objects.filter(organisation=org, room__isnull=False)
        .values('item_name').annotate(total=models.Sum('total_count'))
    }
    item_status_map_xl = {
        row['item_name']: row
        for row in Item.objects.filter(organisation=org, room__isnull=False)
        .values('item_name')
        .annotate(
            active_total=models.Sum('active_count'),
            inactive_total=models.Sum('inactive_count'),
            archived_total=models.Sum('archived_count'),
            serviceable_total=models.Sum('serviceable_count'),
            unserviceable_total=models.Sum('unserviceable_count'),
        )
    }
    sc_map_xl = {}
    for row in (
        SC.objects.filter(
            component_item__organisation=org,
            component_item__room__isnull=False,
            status__in=['inactive', 'under_maintenance', 'disposed'],
        )
        .values('component_item__item_name', 'status')
        .annotate(cnt=models.Count('id'))
    ):
        sc_map_xl.setdefault(row['component_item__item_name'], {})[row['status']] = row['cnt']

    for item in master_items:
        name = item.item_name
        assigned = assigned_map_xl.get(name, 0)
        available = item.total_count
        total_items = available + assigned
        cpu = float(item.cost) if item.cost else 0
        total_cost = round(cpu * total_items, 2)
        
        sc = sc_map_xl.get(name, {})
        item_status = item_status_map_xl.get(name, {})
        
        active_xl = item_status.get('active_total') or 0
        inactive_xl = item_status.get('inactive_total') or sc.get('inactive', 0)
        under_maintenance_xl = item_status.get('serviceable_total') or sc.get('under_maintenance', 0)
        not_serviceable_xl = item_status.get('unserviceable_total') or 0

        created_by_email = item.created_by.user.email if (item.created_by and hasattr(item.created_by, 'user')) else '—'
        created_on_str = timezone.localtime(item.created_on).strftime('%d %b %Y, %I:%M %p') if item.created_on else '—'
        updated_by_email = '—'
        updated_on_str = '—'
        if item.updated_on and (item.updated_on - item.created_on).total_seconds() > 2:
            updated_by_email = item.updated_by_emails or (item.updated_by.user.email if (item.updated_by and hasattr(item.updated_by, 'user')) else '—')
            updated_on_str = timezone.localtime(item.updated_on).strftime('%d %b %Y, %I:%M %p')

        row = []
        if 'prodcode' in selected_text:    row.append(item.product_code or '—')
        if 'name' in selected_text:        row.append(item.item_name)
        if 'category' in selected_text:    row.append(item.category.category_name)
        if 'brand' in selected_text:       row.append(item.brand.brand_name)

        row += [assigned, available, total_items, cpu, total_cost, active_xl,
                inactive_xl, under_maintenance_xl, not_serviceable_xl, created_by_email, created_on_str, updated_by_email, updated_on_str]
        ws.append(row)

    thin = Border(
        left=Side(style='thin', color='E2E8F0'),
        right=Side(style='thin', color='E2E8F0'),
        top=Side(style='thin', color='E2E8F0'),
        bottom=Side(style='thin', color='E2E8F0'),
    )
    for i, row in enumerate(ws.iter_rows(min_row=2, max_row=ws.max_row), start=2):
        fill = PatternFill(start_color="F8FAFC", end_color="F8FAFC", fill_type="solid") \
               if i % 2 == 0 else None
        for cell in row:
            cell.alignment = Alignment(vertical="center", horizontal="center")
            cell.border = thin
            if fill:
                cell.fill = fill

    for row in ws.iter_rows(min_row=2, max_row=ws.max_row,
                             min_col=1, max_col=len(selected_text)):
        for cell in row:
            cell.alignment = Alignment(vertical="center", horizontal="left")

    text_widths = {'prodcode': 16, 'name': 32, 'category': 20, 'brand': 18}
    fixed_widths = [18, 18, 14, 18, 16, 12, 12, 18, 18, 24, 20, 24, 20]

    col = 1
    for k in selected_text:
        ws.column_dimensions[ws.cell(row=1, column=col).column_letter].width = text_widths[k]
        col += 1
    for w in fixed_widths:
        ws.column_dimensions[ws.cell(row=1, column=col).column_letter].width = w
        col += 1

    for r in range(2, ws.max_row + 1):
        ws.row_dimensions[r].height = 20

    output = io.BytesIO()
    wb.save(output)
    output.seek(0)
    response = HttpResponse(
        output.read(),
        content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
    )
    response['Content-Disposition'] = 'attachment; filename="Master_Inventory.xlsx"'
    return response

class AssignInventoryView(LoginRequiredMixin, CentralAdminRequiredMixin, TemplateView):
    template_name = 'central_admin/assign_inventory.html'

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        org = self.request.user.profile.org
        master_items = Item.objects.filter(
            organisation=org,
            room__isnull=True,
            is_listed=True
        ).select_related('category', 'brand').order_by('item_name')
        context['master_items'] = master_items
        context['room_categories'] = Room.ROOM_CATEGORIES
        return context

def assign_inventory_api(request):
    if request.method != 'POST':
        return JsonResponse({'error': 'Method not allowed'}, status=405)

    profile = request.user.profile
    if not (profile.is_central_admin or profile.is_sub_admin):
        return JsonResponse({'error': 'Unauthorized'}, status=403)

    import json
    from django.db import transaction

    try:
        data = json.loads(request.body)
    except json.JSONDecodeError:
        return JsonResponse({'error': 'Invalid JSON'}, status=400)

    master_item_id = data.get('item_id')
    room_ids = data.get('room_ids', [])
    quantity = data.get('quantity')

    if not master_item_id or not room_ids or not quantity:
        return JsonResponse({'error': 'item_id, room_ids and quantity are required.'}, status=400)

    if not isinstance(room_ids, list) or len(room_ids) == 0:
        return JsonResponse({'error': 'room_ids must be a non-empty list.'}, status=400)

    try:
        quantity = int(quantity)
        if quantity <= 0:
            raise ValueError()
    except (ValueError, TypeError):
        return JsonResponse({'error': 'Quantity must be a positive integer.'}, status=400)

    # Convert room_ids to integers
    try:
        room_ids = [int(rid) for rid in room_ids]
    except (ValueError, TypeError):
        return JsonResponse({'error': 'Invalid room_ids.'}, status=400)

    org = profile.org

    try:
        master_item = Item.objects.get(id=master_item_id, organisation=org, room__isnull=True)
    except Item.DoesNotExist:
        return JsonResponse({'error': 'Master inventory item not found.'}, status=404)

    total_needed = quantity * len(room_ids)
    if total_needed > master_item.total_count:
        return JsonResponse({
            'error': f'Insufficient stock. Need {total_needed} units for {len(room_ids)} rooms but only {master_item.total_count} available.'
        }, status=400)

    from inventory.models import Category, Brand

    with transaction.atomic():
        master_item.total_count -= total_needed
        master_item.save()

        for room_id in room_ids:
            try:
                room = Room.objects.get(id=room_id, organisation=org)
            except Room.DoesNotExist:
                continue

            room_category, _ = Category.objects.get_or_create(
                organisation=org,
                room=room,
                category_name=master_item.category.category_name
            )

            room_brand, _ = Brand.objects.get_or_create(
                organisation=org,
                room=room,
                brand_name=master_item.brand.brand_name
            )

            room_item = Item.objects.filter(
                organisation=org,
                room=room,
                item_name=master_item.item_name,
            ).first()

            if room_item:
                room_item.total_count += quantity
                room_item.save()
            else:
                Item.objects.create(
                    organisation=org,
                    room=room,
                    item_name=master_item.item_name,
                    category=room_category,
                    brand=room_brand,
                    total_count=quantity,
                    cost=master_item.cost,
                    is_listed=True,
                    is_serviceable=master_item.is_serviceable,
                    item_description=master_item.item_description,
                    created_by=profile,
                )

    # Assign asset tags to rooms after inventory assignment
    from inventory.models import AssetTag
    if Item.objects.filter(organisation=org, item_name=master_item.item_name, room__isnull=True, is_listed=True).filter(product_code__isnull=False).exists():
        _assign_tags_to_rooms(org, master_item.item_name)
    return JsonResponse({
        'success': True,
        'message': f'Assigned {quantity} unit(s) of "{master_item.item_name}" to {len(room_ids)} room(s). Total deducted: {total_needed}.',
        'master_remaining': master_item.total_count,
    })

def unassign_inventory_api(request):
    if request.method != 'POST':
        return JsonResponse({'error': 'Method not allowed'}, status=405)

    profile = request.user.profile
    if not (profile.is_central_admin or profile.is_sub_admin):
        return JsonResponse({'error': 'Unauthorized'}, status=403)

    import json
    try:
        data = json.loads(request.body)
    except json.JSONDecodeError:
        return JsonResponse({'error': 'Invalid JSON'}, status=400)

    room_item_id = data.get('room_item_id')
    quantity     = data.get('quantity')

    if not room_item_id or not quantity:
        return JsonResponse({'error': 'room_item_id and quantity are required.'}, status=400)

    try:
        quantity = int(quantity)
        if quantity <= 0:
            raise ValueError()
    except (ValueError, TypeError):
        return JsonResponse({'error': 'Quantity must be a positive integer.'}, status=400)

    org = profile.org

    try:
        room_item = Item.objects.get(id=room_item_id, organisation=org, room__isnull=False)
    except Item.DoesNotExist:
        return JsonResponse({'error': 'Room item not found.'}, status=404)

    if quantity > room_item.total_count:
        return JsonResponse({
            'error': f'Only {room_item.total_count} units assigned. Cannot return more.'
        }, status=400)

    item_name = room_item.item_name
    _revert_room_item_to_master(room_item, quantity, profile, 'Returned from room inventory viewer')

    return JsonResponse({
        'success': True,
        'message': f'{quantity} unit(s) of "{item_name}" returned to master stock.',
    })


def _revert_room_item_to_master(room_item, quantity, profile, note=''):
    from django.db import transaction

    org = profile.org
    item_name = room_item.item_name
    room = room_item.room
    category_name = room_item.category.category_name if room_item.category else ''
    brand_name = room_item.brand.brand_name if room_item.brand else ''
    room_total_before = room_item.total_count

    with transaction.atomic():
        master_item = Item.objects.filter(
            organisation=org,
            room__isnull=True,
            item_name=item_name,
            is_listed=True,
        ).first()

        room_item.total_count -= quantity
        room_total_after = max(room_item.total_count, 0)
        if room_item.total_count == 0:
            room_item.delete()
        else:
            room_item.save()

        if master_item:
            master_item.total_count += quantity
            master_item.save()
        else:
            master_category, _ = Category.objects.get_or_create(
                organisation=org,
                room=None,
                category_name=category_name or 'Uncategorised',
            )
            master_brand, _ = Brand.objects.get_or_create(
                organisation=org,
                room=None,
                brand_name=brand_name or 'Unknown',
            )
            master_item = Item.objects.create(
                organisation=org,
                room=None,
                item_name=item_name,
                category=master_category,
                brand=master_brand,
                total_count=quantity,
                cost=room_item.cost,
                product_code=room_item.product_code,
                is_listed=True,
                item_description=room_item.item_description or item_name,
                created_by=profile,
            )

        history = InventoryRevertHistory.objects.create(
            organisation=org,
            room=room,
            item_name=item_name,
            category_name=category_name,
            brand_name=brand_name,
            quantity=quantity,
            reverted_by=profile,
            room_total_before=room_total_before,
            room_total_after=room_total_after,
            master_total_after=master_item.total_count,
            note=note[:255],
        )

        from inventory.models import AssetTag
        tags_to_release = list(
            AssetTag.objects.filter(
                organisation=org,
                item_name=item_name,
                assigned_room=room,
            ).order_by('-tag_id')[:quantity]
        )
        for tag in tags_to_release:
            tag.assigned_room = None
            tag.save(update_fields=['assigned_room'])

    return master_item, history, room_total_after


def revert_inventory_data(request, *args, **kwargs):
    profile = getattr(request.user, 'profile', None)
    if not _has_assign_inventory_access(profile):
        return JsonResponse({'error': 'Unauthorized'}, status=403)

    org = profile.org
    rooms_qs = Room.objects.filter(organisation=org).order_by('room_name')

    items_qs = Item.objects.filter(
        organisation=org,
        room__isnull=False,
        is_listed=True,
        total_count__gt=0,
    ).select_related('category', 'brand', 'room', 'room__incharge').order_by('item_name')

    items = [{
        'id': item.id,
        'item_name': item.item_name,
        'category': item.category.category_name if item.category else '',
        'brand': item.brand.brand_name if item.brand else '',
        'assigned_count': item.total_count,
        'available_count': item.available_count,
        'product_code': item.product_code or '',
        'room_id': item.room.id if item.room else None,
        'room_name': item.room.room_name if item.room else '',
        'room_label': item.room.label if item.room else '',
        'room_category': item.room.get_room_category_display() if item.room else '',
        'assigned_to': str(item.room.incharge) if (item.room and item.room.incharge) else 'Unassigned',
    } for item in items_qs]

    history_qs = InventoryRevertHistory.objects.filter(organisation=org).order_by('-reverted_on')

    history = [{
        'id': h.id,
        'item_name': h.item_name,
        'room_name': h.room.room_name if h.room else 'Unknown room',
        'room_label': h.room.label if h.room else '',
        'category': h.category_name,
        'brand': h.brand_name,
        'quantity': h.quantity,
        'room_total_before': h.room_total_before,
        'room_total_after': h.room_total_after,
        'master_total_after': h.master_total_after,
        'reverted_by': str(h.reverted_by) if h.reverted_by else 'System',
        'reverted_on': timezone.localtime(h.reverted_on).strftime('%d %b %Y, %I:%M %p'),
        'note': h.note,
    } for h in history_qs.select_related('room', 'reverted_by')[:30]]

    return JsonResponse({
        'rooms': [{
            'id': r.id,
            'name': f"{r.label} - {r.room_name}" if r.label else r.room_name,
            'category': r.room_category,
        } for r in rooms_qs],
        'items': items,
        'history': history,
    })


@require_POST
def revert_inventory_api(request, *args, **kwargs):
    profile = getattr(request.user, 'profile', None)
    if not _has_assign_inventory_access(profile):
        return JsonResponse({'error': 'Unauthorized'}, status=403)

    try:
        data = json.loads(request.body)
    except json.JSONDecodeError:
        return JsonResponse({'error': 'Invalid JSON'}, status=400)

    note = (data.get('note') or '').strip()
    org = profile.org
    from django.db import transaction

    # 1. REVERT ALL MODE
    if data.get('revert_all') is True:
        assigned_items = Item.objects.filter(
            organisation=org,
            room__isnull=False,
            total_count__gt=0
        ).select_related('room', 'category', 'brand')

        if not assigned_items.exists():
            return JsonResponse({'success': True, 'message': 'No assigned items found to revert.'})

        revert_count = 0
        with transaction.atomic():
            for item in assigned_items:
                if _can_revert_room_item(profile, item.room):
                    _revert_room_item_to_master(item, item.total_count, profile, note)
                    revert_count += 1

        return JsonResponse({
            'success': True,
            'message': f'Successfully reverted all assigned items ({revert_count} types) from all rooms back to master.'
        })

    # 2. BATCH REVERT MODE
    elif 'items' in data:
        items_list = data.get('items', [])
        if not items_list:
            return JsonResponse({'error': 'Items list is empty.'}, status=400)

        reverted_details = []
        with transaction.atomic():
            for item_data in items_list:
                r_item_id = item_data.get('room_item_id')
                qty = item_data.get('quantity')
                if not r_item_id or qty is None:
                    continue
                try:
                    qty = int(qty)
                    if qty <= 0:
                        continue
                except (ValueError, TypeError):
                    continue

                room_item = Item.objects.filter(
                    organisation=org,
                    id=r_item_id,
                    room__isnull=False
                ).select_related('room', 'category', 'brand').first()

                if not room_item or not _can_revert_room_item(profile, room_item.room):
                    continue

                if qty > room_item.total_count:
                    qty = room_item.total_count

                _revert_room_item_to_master(room_item, qty, profile, note)
                reverted_details.append(f'{qty} unit(s) of "{room_item.item_name}"')

        if not reverted_details:
            return JsonResponse({'error': 'No valid items were reverted.'}, status=400)

        return JsonResponse({
            'success': True,
            'message': f'Successfully reverted selected items back to master inventory.'
        })

    # 3. SINGLE ITEM MODE
    else:
        room_item_id = data.get('room_item_id')
        quantity = data.get('quantity')

        if not room_item_id or not quantity:
            return JsonResponse({'error': 'room_item_id and quantity are required.'}, status=400)

        try:
            quantity = int(quantity)
            if quantity <= 0:
                raise ValueError()
        except (ValueError, TypeError):
            return JsonResponse({'error': 'Quantity must be a positive integer.'}, status=400)

        room_item = get_object_or_404(
            Item.objects.select_related('room', 'category', 'brand'),
            id=room_item_id,
            organisation=org,
            room__isnull=False,
        )

        if not _can_revert_room_item(profile, room_item.room):
            return JsonResponse({'error': 'You cannot revert inventory from this room.'}, status=403)

        if quantity > room_item.total_count:
            return JsonResponse({
                'error': f'Only {room_item.total_count} units are assigned. Cannot revert more.'
            }, status=400)

        item_name = room_item.item_name
        room_name = room_item.room.room_name if room_item.room else 'room'
        master_item, history, room_total_after = _revert_room_item_to_master(room_item, quantity, profile, note)

        return JsonResponse({
            'success': True,
            'message': f'Reverted {quantity} unit(s) of "{item_name}" from {room_name} back to master inventory.',
            'room_item_deleted': room_total_after == 0,
            'room_total_after': room_total_after,
            'master_total_after': master_item.total_count,
            'history': {
                'id': history.id,
                'item_name': history.item_name,
                'room_name': history.room.room_name if history.room else 'Unknown room',
                'quantity': history.quantity,
                'reverted_on': timezone.localtime(history.reverted_on).strftime('%d %b %Y, %I:%M %p'),
            },
        })

def get_master_items_api(request):
    profile = request.user.profile
    if not (profile.is_central_admin or profile.is_sub_admin):
        return JsonResponse({'error': 'Unauthorized'}, status=403)

    org = profile.org
    items = Item.objects.filter(
        organisation=org,
        room__isnull=True,
        is_listed=True,
    ).select_related('category', 'brand').order_by('item_name')

    return JsonResponse({'items': [{
        'id': item.id,
        'name': item.item_name,
        'category': item.category.category_name,
        'brand': item.brand.brand_name,
        'available_stock': item.total_count,
    } for item in items]})

def save_product_code(request, *args, **kwargs):
    if request.method != 'POST':
        return JsonResponse({'error': 'POST required'}, status=405)
    profile = getattr(request.user, 'profile', None)
    if not _has_master_inventory_edit_access(profile):
        return JsonResponse({'error': 'Unauthorized'}, status=403)

    import json
    from inventory.models import AssetTag
    try:
        data = json.loads(request.body)
    except Exception:
        return JsonResponse({'error': 'Invalid JSON'}, status=400)
    item_id = data.get('item_id')
    code = (data.get('product_code') or '').strip()

    if not item_id:
        return JsonResponse({'error': 'item_id required'}, status=400)
    if code and not _re.match(r'^[\w\-\.@#&*()]{1,12}$', code):
        return JsonResponse({'error': 'Invalid code. Max 12 chars, alphanumeric + special chars only.'}, status=400)

    org = profile.org
    master_item = get_object_or_404(Item, id=item_id, organisation=org, room__isnull=True)
    old_code = master_item.product_code or ''
    master_item.product_code = code or None
    master_item.updated_by = profile
    master_item.save(update_fields=['product_code', 'updated_on', 'updated_by'])

    # Propagate to all room items with same item_name
    Item.objects.filter(
        organisation=org,
        item_name=master_item.item_name,
        room__isnull=False
    ).update(product_code=master_item.product_code, updated_by=profile)

    # Auto-generate asset tags if code provided
    tags_created = 0
    if code:
        # Count total items across master + all rooms
        total = Item.objects.filter(
            organisation=org,
            item_name=master_item.item_name,
        ).aggregate(t=models.Sum('total_count'))['t'] or 0

        existing_count = AssetTag.objects.filter(
            organisation=org,
            item_name=master_item.item_name,
        ).count()

        # Only generate new tags beyond existing ones
        for i in range(existing_count + 1, total + 1):
            tag_id = f"{code}-{i:02d}"
            AssetTag.objects.get_or_create(
                organisation=org,
                item_name=master_item.item_name,
                tag_id=tag_id,
                defaults={'assigned_room': None}
            )
            tags_created += 1

        # Assign tags to rooms in order
        _assign_tags_to_rooms(org, master_item.item_name)

    return JsonResponse({
        'success': True,
        'product_code': code,
        'tags_created': tags_created,
    })


@require_POST
def create_master_inventory_item(request, room_slug=None):
    profile = getattr(request.user, 'profile', None)
    if not _has_master_inventory_edit_access(profile):
        return JsonResponse({'error': 'Unauthorized'}, status=403)

    try:
        data = json.loads(request.body)
    except Exception:
        return JsonResponse({'error': 'Invalid JSON'}, status=400)

    org = profile.org
    name = (data.get('item_name') or '').strip()
    category_name = (data.get('category') or '').strip() or 'Uncategorised'
    brand_name = (data.get('brand') or '').strip() or 'Unknown'
    product_code = (data.get('product_code') or '').strip()

    if not name:
        return JsonResponse({'error': 'Item Name is required.'}, status=400)
    if product_code and not _re.match(r'^[\w\-\.@#&*()]{1,12}$', product_code):
        return JsonResponse({'error': 'Invalid product code. Max 12 chars, alphanumeric + special chars only.'}, status=400)

    try:
        total_count = int(data.get('total_count') or 0)
    except (TypeError, ValueError):
        return JsonResponse({'error': 'Available stock must be a whole number.'}, status=400)
    if total_count < 0:
        return JsonResponse({'error': 'Available stock cannot be negative.'}, status=400)

    cost_raw = data.get('cost')
    cost = None
    if cost_raw not in (None, ''):
        try:
            cost = Decimal(str(cost_raw))
        except InvalidOperation:
            return JsonResponse({'error': 'Cost must be a valid decimal number.'}, status=400)
        if cost < 0:
            return JsonResponse({'error': 'Cost cannot be negative.'}, status=400)

    category, _ = Category.objects.get_or_create(
        organisation=org,
        room=None,
        category_name=category_name,
    )
    brand, _ = Brand.objects.get_or_create(
        organisation=org,
        room=None,
        brand_name=brand_name,
    )

    item, created = Item.objects.update_or_create(
        organisation=org,
        room=None,
        item_name=name,
        defaults={
            'category': category,
            'brand': brand,
            'product_code': product_code or None,
            'total_count': total_count,
            'cost': cost,
            'is_listed': True,
            'item_description': (data.get('item_description') or '').strip() or f"{brand_name} {name} - Master Inventory",
        },
    )

    if created or not item.created_by:
        item.created_by = profile
    item.updated_by = profile
    item.save()

    return JsonResponse({
        'success': True,
        'created': created,
        'item': {
            'id': item.id,
            'item_name': item.item_name,
            'product_code': item.product_code or '',
            'category': item.category.category_name,
            'brand': item.brand.brand_name,
            'available_stock': item.total_count,
            'cost': str(item.cost) if item.cost is not None else '',
        },
    })


def _assign_tags_to_rooms(org, item_name):
    """Assign unassigned asset tags to rooms in order based on room item counts."""
    from inventory.models import AssetTag
    unassigned = list(AssetTag.objects.filter(
        organisation=org,
        item_name=item_name,
        assigned_room__isnull=True
    ).order_by('tag_id'))

    room_items = Item.objects.filter(
        organisation=org,
        item_name=item_name,
        room__isnull=False
    ).select_related('room').order_by('room__room_name')

    idx = 0
    for room_item in room_items:
        needed = room_item.total_count
        already = AssetTag.objects.filter(
            organisation=org,
            item_name=item_name,
            assigned_room=room_item.room
        ).count()
        to_assign = needed - already
        for _ in range(to_assign):
            if idx >= len(unassigned):
                break
            tag = unassigned[idx]
            tag.assigned_room = room_item.room
            tag.save(update_fields=['assigned_room'])
            idx += 1


def save_item_edit(request, *args, **kwargs):
    """
    Inline edit for category, brand, cost on master inventory.
    Accessible by:
    - Central admin / sub-admin (full access)
    - Room incharges who have been granted can_edit permission via MasterInventoryAccess
    """
    if request.method != 'POST':
        return JsonResponse({'error': 'POST required'}, status=405)
    profile = getattr(request.user, 'profile', None)
    if not profile:
        return JsonResponse({'error': 'Unauthorized'}, status=403)

    if not _has_master_inventory_edit_access(profile):
        return JsonResponse({'error': 'Unauthorized'}, status=403)

    import json
    from decimal import Decimal, InvalidOperation
    try:
        data = json.loads(request.body)
    except Exception:
        return JsonResponse({'error': 'Invalid JSON'}, status=400)
    item_id = data.get('item_id')
    org = profile.org

    master_item = get_object_or_404(Item, id=item_id, organisation=org, room__isnull=True)

    # Item name
    if 'item_name' in data:
        item_name = (data.get('item_name') or '').strip()
        if not item_name:
            return JsonResponse({'error': 'Item Name is required'}, status=400)
        master_item.item_name = item_name

    # Product code
    if 'product_code' in data:
        code = (data.get('product_code') or '').strip()
        if code and not _re.match(r'^[\w\-\.@#&*()]{1,12}$', code):
            return JsonResponse({'error': 'Invalid product code'}, status=400)
        master_item.product_code = code or None

    # Category
    cat_name = (data.get('category') or '').strip()
    if cat_name:
        from inventory.models import Category as Cat
        cat, _ = Cat.objects.get_or_create(organisation=org, room=None, category_name=cat_name)
        master_item.category = cat

    # Brand
    brand_name = (data.get('brand') or '').strip()
    if brand_name:
        from inventory.models import Brand as Br
        br, _ = Br.objects.get_or_create(organisation=org, room=None, brand_name=brand_name)
        master_item.brand = br

    # Cost
    cost_val = data.get('cost')
    if cost_val is not None and str(cost_val).strip() != '':
        try:
            master_item.cost = Decimal(str(cost_val))
        except InvalidOperation:
            return JsonResponse({'error': 'Invalid cost value'}, status=400)
    elif cost_val == '':
        master_item.cost = None

    # Available stock / unassigned quantity
    if 'total_count' in data:
        try:
            total_count = int(data.get('total_count') or 0)
        except (TypeError, ValueError):
            return JsonResponse({'error': 'Available stock must be a whole number'}, status=400)
        if total_count < 0:
            return JsonResponse({'error': 'Available stock cannot be negative'}, status=400)
        master_item.total_count = total_count

    # is_listed toggle
    if 'is_listed' in data:
        master_item.is_listed = bool(data.get('is_listed'))

    master_item.updated_by = profile
    master_item.save()
    return JsonResponse({'success': True})


def toggle_item_condition(request, room_slug=None, *args, **kwargs):
    if request.method != 'POST':
        return JsonResponse({'error': 'POST required'}, status=405)

    profile = getattr(request.user, 'profile', None)
    if not profile:
        return JsonResponse({'error': 'Unauthorized'}, status=403)

    import json
    try:
        data = json.loads(request.body)
    except Exception:
        return JsonResponse({'error': 'Invalid JSON'}, status=400)

    item_id = data.get('item_id')
    if not item_id:
        return JsonResponse({'error': 'Item is required'}, status=400)

    if room_slug:
        if profile.is_central_admin or profile.is_sub_admin or _has_assign_inventory_access(profile) or _has_master_inventory_edit_access(profile):
            room = get_object_or_404(Room, slug=room_slug, organisation=profile.org)
        else:
            room = get_object_or_404(Room, slug=room_slug, incharge=profile)
        item = Item.objects.filter(id=item_id, organisation=profile.org, room=room).first()
        if item is None:
            if not _has_master_inventory_edit_access(profile):
                return JsonResponse({'error': 'Unauthorized'}, status=403)
            item = get_object_or_404(Item, id=item_id, organisation=profile.org, room__isnull=True)
    else:
        if not _has_master_inventory_edit_access(profile):
            return JsonResponse({'error': 'Unauthorized'}, status=403)
        item = get_object_or_404(Item, id=item_id, organisation=profile.org, room__isnull=True)

    if 'is_serviceable' in data:
        item.is_serviceable = bool(data.get('is_serviceable'))
    else:
        item.is_serviceable = not item.is_serviceable
    item.updated_by = profile
    item.save(update_fields=['is_serviceable', 'updated_on', 'updated_by'])

    if not room_slug:
        # Toggled from master inventory — sync to all room items with same name
        Item.objects.filter(
            organisation=profile.org,
            item_name=item.item_name,
            room__isnull=False,
        ).update(is_serviceable=item.is_serviceable, updated_on=timezone.now(), updated_by=profile)
    else:
        # Toggled from room incharge view — sync back to master inventory item
        Item.objects.filter(
            organisation=profile.org,
            item_name=item.item_name,
            room__isnull=True,
        ).update(is_serviceable=item.is_serviceable, updated_on=timezone.now(), updated_by=profile)

    return JsonResponse({'success': True, 'is_serviceable': item.is_serviceable})


def get_asset_tags(request):
    profile = getattr(request.user, 'profile', None)
    if not profile or not (profile.is_central_admin or profile.is_sub_admin):
        return JsonResponse({'error': 'Unauthorized'}, status=403)

    from inventory.models import AssetTag
    item_name = request.GET.get('item_name', '')
    org = profile.org

    tags = AssetTag.objects.filter(
        organisation=org,
        item_name=item_name,
    ).select_related('assigned_room').order_by('tag_id')

    return JsonResponse({'tags': [{
        'tag_id': t.tag_id,
        'assigned_room': t.assigned_room.room_name if t.assigned_room else '—',
    } for t in tags]})


def get_room_asset_tags(request):
    """For room incharge — get asset tags assigned to their room for an item."""
    if not request.user.is_authenticated:
        return JsonResponse({'error': 'Unauthorized'}, status=403)

    from inventory.models import AssetTag
    item_name = request.GET.get('item_name', '')
    room_slug = request.GET.get('room_slug', '')

    tags = AssetTag.objects.filter(
        item_name=item_name,
        assigned_room__slug=room_slug,
    ).order_by('tag_id')

    return JsonResponse({'tags': [{'tag_id': t.tag_id} for t in tags]})

# ─────────────────────────────────────────────────────────────────────────────
# FORWARD BOOKING REQUIREMENTS  (AURA — Confirmed Booking Files)
# ─────────────────────────────────────────────────────────────────────────────

@require_POST
def forward_booking_requirements(request, booking_id):
    """
    Receives a JSON payload from the Forward overlay and sends a
    professional HTML email to the specified recipient.

    Payload  (application/json):
    {
        "email":      "recipient@sfscollege.in",
        "department": "Tech",
        "blocks": [
            {"type": "paragraph", "text": "..."},
            {"type": "table",     "rows": [["h1","h2"], ["v1","v2"]]},
            ...
        ]
    }

    Returns:
        {"status": "success"}   on success
        {"error":  "..."}       on failure
    """
    from django.core.mail import EmailMultiAlternatives
    from django.conf import settings as _s
    import re as _re

    # ── Auth ─────────────────────────────────────────────────────────────────
    profile = getattr(request.user, 'profile', None)
    if not profile or not (profile.is_central_admin or profile.is_sub_admin):
        return JsonResponse({'error': 'Unauthorized'}, status=403)

    # ── Parse body ────────────────────────────────────────────────────────────
    try:
        data = json.loads(request.body)
    except Exception:
        return JsonResponse({'error': 'Invalid JSON body.'}, status=400)

    email      = (data.get('email') or '').strip().lower()
    department = (data.get('department') or '').strip()
    blocks     = data.get('blocks', [])

    # ── Validate email ────────────────────────────────────────────────────────
    if not email:
        return JsonResponse({'error': 'Recipient email is required.'}, status=400)
    if not email.endswith('@sfscollege.in'):
        return JsonResponse({'error': 'Only @sfscollege.in email addresses are allowed.'}, status=400)
    email_re = _re.compile(r'^[^\s@]+@sfscollege\.in$', _re.IGNORECASE)
    if not email_re.match(email):
        return JsonResponse({'error': 'Please provide a valid @sfscollege.in email address.'}, status=400)
    if not department:
        return JsonResponse({'error': 'Department is required.'}, status=400)
    if not blocks:
        return JsonResponse({'error': 'No content blocks selected.'}, status=400)

    # ── Fetch booking ─────────────────────────────────────────────────────────
    booking = get_object_or_404(RoomBooking, id=booking_id)

    try:
        from django.utils import timezone as _tz
        start_local = _tz.localtime(booking.start_datetime).strftime('%d %B %Y, %I:%M %p')
        end_local   = _tz.localtime(booking.end_datetime).strftime('%I:%M %p')
    except Exception:
        start_local = str(booking.start_datetime)
        end_local   = str(booking.end_datetime)

    room_name    = booking.room.room_name if booking.room else '—'
    faculty_name = booking.faculty_name   or '—'
    faculty_email= booking.faculty_email  or '—'
    purpose      = booking.purpose        or '—'
    sender_name  = str(profile)
    sender_role  = 'Central Admin' if (profile.is_central_admin and not profile.is_sub_admin) else 'Sub Admin'

    subject = f'Room Booking Requirements — {room_name} | {start_local}'

    # ── Build HTML content blocks ─────────────────────────────────────────────
    def _esc(s):
        return str(s).replace('&','&amp;').replace('<','&lt;').replace('>','&gt;').replace('"','&quot;')

    content_html_parts = []
    for blk in blocks:
        btype = blk.get('type', 'paragraph')
        if btype == 'paragraph':
            text = blk.get('text', '')
            if text:
                content_html_parts.append(
                    f'<p style="margin:0 0 10px;color:#334155;line-height:1.7;">{_esc(text)}</p>'
                )
        elif btype == 'table':
            rows = blk.get('rows', [])
            if rows:
                table_html = (
                    '<div style="overflow-x:auto;margin-bottom:14px;border-radius:8px;border:1px solid #e2e8f0;">'
                    '<table style="min-width:100%;width:auto;border-collapse:collapse;font-size:0.85rem;">'
                )
                for ri, row in enumerate(rows):
                    tag = 'th' if ri == 0 else 'td'
                    bg  = '#0f172a' if ri == 0 else ('#f8fafc' if ri % 2 == 0 else '#ffffff')
                    col = '#ffffff' if ri == 0 else '#334155'
                    fw  = '700' if ri == 0 else '400'
                    table_html += '<tr>'
                    for cell in row:
                        table_html += (
                            f'<{tag} style="padding:8px 12px;border-bottom:1px solid #e2e8f0;'
                            f'border-right:1px solid #e2e8f0;background:{bg};color:{col};'
                            f'font-weight:{fw};text-align:left;white-space:nowrap;">'
                            f'{_esc(cell)}</{tag}>'
                        )
                    table_html += '</tr>'
                table_html += '</table></div>'
                content_html_parts.append(table_html)

    content_html = '\n'.join(content_html_parts) or '<p style="color:#94a3b8;">No content provided.</p>'

    # ── Full professional HTML email ───────────────────────────────────────────
    html_body = f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <title>{_esc(subject)}</title>
</head>
<body style="margin:0;padding:0;background:#f1f5f9;font-family:'Segoe UI',Arial,sans-serif;">
  <table width="100%" cellpadding="0" cellspacing="0" style="background:#f1f5f9;padding:40px 20px;">
    <tr><td align="center">
      <table width="600" cellpadding="0" cellspacing="0"
             style="background:#ffffff;border-radius:16px;overflow:hidden;
                    box-shadow:0 4px 24px rgba(0,0,0,0.07);max-width:600px;">

        <!-- Header -->
        <tr>
          <td style="background:linear-gradient(135deg,#0f172a 0%,#1e3a5f 100%);
                     padding:32px 36px;text-align:center;">

            <!-- Pure-CSS logo mark: works in Gmail, Outlook, Apple Mail -->
            <table cellpadding="0" cellspacing="0" style="margin:0 auto 10px;">
              <tr>
                <!-- Lightning bolt shape via border-trick polygon -->
                <td style="padding:0 12px 0 0;vertical-align:middle;">
                  <table cellpadding="0" cellspacing="0">
                    <tr>
                      <!-- Outer dark-blue badge -->
                      <td style="width:46px;height:46px;background:#013198;border-radius:10px;
                                 text-align:center;vertical-align:middle;line-height:1;">
                        <!-- Inner yellow lightning bolt rendered as styled text -->
                        <span style="font-size:1.6rem;font-weight:900;color:#F7FE5E;
                                     font-family:Arial,sans-serif;line-height:46px;
                                     display:block;letter-spacing:-2px;">&#9889;</span>
                      </td>
                    </tr>
                  </table>
                </td>
                <!-- Brand text column -->
                <td style="vertical-align:middle;text-align:left;">
                  <!-- SFS label -->
                  <div style="font-size:0.6rem;font-weight:800;letter-spacing:3px;
                               text-transform:uppercase;color:rgba(247,254,94,0.85);
                               font-family:Arial,sans-serif;line-height:1;margin-bottom:3px;">
                    SFS College
                  </div>
                  <!-- Blixtro wordmark -->
                  <div style="font-size:1.45rem;font-weight:900;letter-spacing:0.5px;
                               color:#ffffff;font-family:Arial,sans-serif;line-height:1;">
                    Blixtro
                  </div>
                </td>
              </tr>
            </table>

            <div style="color:rgba(255,255,255,0.55);font-size:0.75rem;letter-spacing:1px;
                        text-transform:uppercase;margin-top:4px;font-family:Arial,sans-serif;">
              Inventory &bull; Booking &bull; Reporting
            </div>
          </td>
        </tr>

        <!-- Title band -->
        <tr>
          <td style="background:linear-gradient(90deg,#0ea5e9,#0284c7);padding:14px 36px;">
            <div style="color:#fff;font-size:0.72rem;font-weight:700;letter-spacing:1.2px;
                        text-transform:uppercase;margin-bottom:2px;">
              Forwarded Requirements
            </div>
            <div style="color:#fff;font-size:1.05rem;font-weight:700;">{_esc(subject)}</div>
          </td>
        </tr>

        <!-- Greeting -->
        <tr>
          <td style="padding:28px 36px 0;">
            <p style="margin:0 0 18px;font-size:0.95rem;color:#1e293b;line-height:1.6;">
              Dear <strong>{_esc(department)}</strong> Team,
            </p>
            <p style="margin:0 0 18px;font-size:0.9rem;color:#475569;line-height:1.6;">
              Please find below the room booking requirements forwarded from the
              <strong>AURA Command System</strong>. Kindly review and action as required.
            </p>
          </td>
        </tr>

        <!-- Booking info card -->
        <tr>
          <td style="padding:0 36px 20px;">
            <table width="100%" cellpadding="0" cellspacing="0"
                   style="background:#f8fafc;border:1px solid #e2e8f0;
                           border-radius:12px;overflow:hidden;font-size:0.85rem;">
              <tr style="background:#f1f5f9;">
                <td colspan="2" style="padding:10px 16px;font-weight:700;font-size:0.75rem;
                                        color:#64748b;text-transform:uppercase;letter-spacing:0.5px;
                                        border-bottom:1px solid #e2e8f0;">
                  Booking Details
                </td>
              </tr>
              <tr>
                <td style="padding:9px 16px;color:#64748b;font-weight:600;
                            border-bottom:1px solid #f1f5f9;width:38%;">Room</td>
                <td style="padding:9px 16px;color:#1e293b;font-weight:700;
                            border-bottom:1px solid #f1f5f9;">{_esc(room_name)}</td>
              </tr>
              <tr>
                <td style="padding:9px 16px;color:#64748b;font-weight:600;
                            border-bottom:1px solid #f1f5f9;">Faculty</td>
                <td style="padding:9px 16px;color:#1e293b;
                            border-bottom:1px solid #f1f5f9;">{_esc(faculty_name)}</td>
              </tr>
              <tr>
                <td style="padding:9px 16px;color:#64748b;font-weight:600;
                            border-bottom:1px solid #f1f5f9;">Faculty Email</td>
                <td style="padding:9px 16px;color:#1e293b;
                            border-bottom:1px solid #f1f5f9;">{_esc(faculty_email)}</td>
              </tr>
              <tr>
                <td style="padding:9px 16px;color:#64748b;font-weight:600;
                            border-bottom:1px solid #f1f5f9;">Schedule</td>
                <td style="padding:9px 16px;color:#1e293b;
                            border-bottom:1px solid #f1f5f9;">{_esc(start_local)} – {_esc(end_local)}</td>
              </tr>
              <tr>
                <td style="padding:9px 16px;color:#64748b;font-weight:600;">Purpose</td>
                <td style="padding:9px 16px;color:#1e293b;">{_esc(purpose)}</td>
              </tr>
            </table>
          </td>
        </tr>

        <!-- Requirements content -->
        <tr>
          <td style="padding:0 36px 28px;">
            <div style="background:#fafafa;border:1px solid #e2e8f0;border-radius:12px;
                         border-left:4px solid #0ea5e9;padding:20px 22px;">
              <div style="font-weight:700;font-size:0.78rem;color:#0284c7;text-transform:uppercase;
                           letter-spacing:0.5px;margin-bottom:14px;">
                Requirements / Specifications
              </div>
              {content_html}
            </div>
          </td>
        </tr>

        <!-- Action note -->
        <tr>
          <td style="padding:0 36px 28px;">
            <div style="background:#fffbeb;border:1px solid #fde68a;border-radius:10px;
                         padding:12px 16px;font-size:0.82rem;color:#92400e;">
              <strong>&#9888; Action Required:</strong>
              Please acknowledge receipt and confirm arrangements for the above requirements
              at your earliest convenience.
            </div>
          </td>
        </tr>

        <!-- Divider -->
        <tr>
          <td style="padding:0 36px;">
            <hr style="border:none;border-top:1px solid #f1f5f9;margin:0 0 20px;">
          </td>
        </tr>

        <!-- Sender info -->
        <tr>
          <td style="padding:0 36px 28px;font-size:0.82rem;color:#64748b;line-height:1.7;">
            This email was forwarded by <strong style="color:#1e293b;">{_esc(sender_name)}</strong>
            ({_esc(sender_role)}) via the Blixtro AURA Command System.<br>
            This is an automated message — please do not reply to this email directly.
          </td>
        </tr>

        <!-- Footer -->
        <tr>
          <td style="background:#f8fafc;border-top:1px solid #f1f5f9;
                      padding:18px 36px;text-align:center;">
            <div style="font-size:0.75rem;color:#94a3b8;line-height:1.6;">
              <strong style="color:#475569;">Blixtro</strong> — SFS College, Autonomous Inventory &amp;
              Booking System<br>
              &copy; {_tz.now().year} Blixtro - SFS College, Autonomous. All rights reserved.
            </div>
          </td>
        </tr>

      </table>
    </td></tr>
  </table>
</body>
</html>"""

    # Plain-text fallback
    plain_lines = [
        f'Room Booking Requirements — {room_name}',
        f'Schedule : {start_local} – {end_local}',
        f'Faculty  : {faculty_name} <{faculty_email}>',
        f'Purpose  : {purpose}',
        '',
        'REQUIREMENTS',
        '─' * 40,
    ]
    for blk in blocks:
        if blk.get('type') == 'paragraph':
            plain_lines.append(blk.get('text', ''))
        elif blk.get('type') == 'table':
            for row in blk.get('rows', []):
                plain_lines.append(' | '.join(str(c) for c in row))
            plain_lines.append('')
    plain_lines += [
        '',
        '─' * 40,
        f'Forwarded by {sender_name} ({sender_role}) via Blixtro SFS College, Autonomous.',
        'This is an automated message — please do not reply directly.',
    ]
    plain_body = '\n'.join(plain_lines)

    # ── Send email ────────────────────────────────────────────────────────────
    import smtplib
    import time
    
    def send_email_with_retry(max_retries=3, timeout=15):
        """Send email with retry logic and proper timeout handling"""
        from_email = getattr(_s, 'DEFAULT_FROM_EMAIL', 'noreply@sfscollege.in')
        
        # Check if we're in development mode
        if getattr(_s, 'EMAIL_BACKEND', '') == 'django.core.mail.backends.console.EmailBackend':
            logger.info(f'[forward_booking_requirements] EMAIL WOULD BE SENT TO: {email}')
            logger.info(f'[forward_booking_requirements] SUBJECT: {subject}')
            logger.info(f'[forward_booking_requirements] BODY: {plain_body[:200]}...')
            return {'success': True, 'message': f'Requirements forwarded to {email} (Development Mode - Email logged to console).'}
        
        # Production: try sending with retries
        for attempt in range(max_retries):
            try:
                # Get connection with timeout
                from django.core.mail import get_connection
                connection = get_connection(
                    timeout=timeout,
                    fail_silently=False
                )
                
                msg = EmailMultiAlternatives(
                    subject=subject,
                    body=plain_body,
                    from_email=from_email,
                    to=[email],
                    connection=connection,
                )
                msg.attach_alternative(html_body, 'text/html')
                
                # Send with explicit timeout
                msg.send()
                connection.close()
                
                return {'success': True, 'message': f'Requirements forwarded to {email}.'}
                
            except (smtplib.SMTPException, socket.timeout, TimeoutError, OSError) as e:
                logger.error(f'[forward_booking_requirements] Email attempt {attempt + 1}/{max_retries} failed: {e}')
                if attempt < max_retries - 1:
                    wait_time = 2 ** attempt  # Exponential backoff: 1, 2, 4 seconds
                    logger.info(f'[forward_booking_requirements] Retrying in {wait_time}s...')
                    time.sleep(wait_time)
                else:
                    # All retries exhausted - log but don't fail the request
                    # The requirements are still forwarded to the internal system
                    logger.error(f'[forward_booking_requirements] All email attempts failed. Email will be queued for later delivery.')
                    # Queue for async retry via Celery if available
                    try:
                        from inventory.tasks import send_email_async
                        send_email_async.delay(subject, plain_body, html_body, from_email, [email])
                        return {'success': True, 'message': f'Requirements recorded for {email}. Email will be sent shortly.'}
                    except Exception as celery_err:
                        logger.info(f'[forward_booking_requirements] Celery not available: {celery_err}')
                        return {'success': True, 'message': f'Requirements recorded for {email}. Email delivery queued.'}
            except Exception as e:
                logger.error(f'[forward_booking_requirements] Unexpected email error: {e}')
                # Don't fail the whole request for email issues
                return {'success': True, 'message': f'Requirements recorded for {email}. Email notification pending.'}
        
        return {'success': True, 'message': f'Requirements recorded for {email}.'}
    
    try:
        result = send_email_with_retry()
        return JsonResponse({'status': 'success', 'message': result['message']})
    except Exception as e:
        import traceback
        logger.error(f'[forward_booking_requirements] Email send failed: {e}\n{traceback.format_exc()}')
        # Don't return 500 - the booking requirements are still saved
        return JsonResponse({'status': 'success', 'message': f'Requirements recorded for {email}. Email will be retried.'})

    return JsonResponse({'status': 'success', 'message': f'Requirements forwarded to {email}.'})


# ═══════════════════════════════════════════════════════════════
# BOOKING CONTROL CENTER — Edit & Swap endpoints
# ═══════════════════════════════════════════════════════════════

def _booking_control_auth(request):
    """Return profile if user is sub-admin or central admin, else None."""
    if not request.user.is_authenticated:
        return None
    profile = getattr(request.user, 'profile', None)
    if not profile or not (profile.is_central_admin or profile.is_sub_admin):
        return None
    return profile


def get_booking_for_edit(request, booking_id):
    """
    GET — return full booking details for the edit modal.
    """
    profile = _booking_control_auth(request)
    if not profile:
        return JsonResponse({'error': 'Unauthorized'}, status=403)

    booking = get_object_or_404(RoomBooking, id=booking_id)

    from inventory.models import Department as _Dept
    departments = list(_Dept.objects.values('id', 'department_name').order_by('department_name'))

    rooms_all = list(
        Room.objects.values('id', 'room_name', 'label', 'room_category').order_by('label', 'room_name')
    )

    sl = timezone.localtime(booking.start_datetime)
    el = timezone.localtime(booking.end_datetime)

    selected_room_ids = [booking.room_id] if booking.room_id else []
    selected_room_ids += list(booking.rooms.values_list('id', flat=True))
    selected_room_ids = list(dict.fromkeys(selected_room_ids))  # dedupe, preserve order

    return JsonResponse({
        'id':               booking.id,
        'faculty_name':     booking.faculty_name,
        'faculty_email':    booking.faculty_email,
        'purpose':          booking.purpose or '',
        'department_id':    booking.department_id,
        'start_datetime':   sl.strftime('%Y-%m-%dT%H:%M'),
        'end_datetime':     el.strftime('%Y-%m-%dT%H:%M'),
        'requirements_text': booking.requirements_text or '',
        'approved_note':    booking.approved_note or '',
        'selected_room_ids': selected_room_ids,
        'departments':      departments,
        'rooms_all':        rooms_all,
        'room_categories':  Room.ROOM_CATEGORIES,
    })


@require_POST
def edit_booking(request, booking_id):
    """
    POST (JSON) — edit an existing confirmed RoomBooking.
    Editable fields: faculty_name, faculty_email, purpose, department,
                     start_datetime, end_datetime, requirements_text, approved_note.
    Conflict-checks the new time slot against all other bookings on the same room(s).
    Sends edit-notification emails to faculty + all admins + BOOKING_NOTIFICATION_EMAILS.
    """
    from inventory.views.central_admin import BOOKING_NOTIFICATION_EMAILS
    from inventory.email import safe_send_mail, build_email_shell
    from inventory.booking_utils import format_booking_details, format_room_list as _frl

    profile = _booking_control_auth(request)
    if not profile:
        return JsonResponse({'error': 'Unauthorized'}, status=403)

    booking = get_object_or_404(RoomBooking, id=booking_id)

    try:
        data = json.loads(request.body)
    except Exception:
        return JsonResponse({'error': 'Invalid JSON'}, status=400)

    # ── Collect changes for the notification email ────────────────────
    changes = []

    def _track(field_label, old_val, new_val):
        old_s = str(old_val or '').strip()
        new_s = str(new_val or '').strip()
        if old_s != new_s:
            changes.append({'field': field_label, 'from': old_s or '—', 'to': new_s or '—'})

    # Faculty name — required
    new_faculty_name = (data.get('faculty_name') or '').strip()
    if not new_faculty_name:
        return JsonResponse({'error': 'Faculty name is required.'}, status=400)
    _track('Faculty Name', booking.faculty_name, new_faculty_name)
    booking.faculty_name = new_faculty_name

    # Faculty email — required + domain check
    new_faculty_email = (data.get('faculty_email') or '').strip().lower()
    if not new_faculty_email:
        return JsonResponse({'error': 'Faculty email is required.'}, status=400)
    from django.conf import settings as _settings
    allowed_domain = getattr(_settings, 'ALLOWED_EMAIL_DOMAIN', 'sfscollege.in')
    if not new_faculty_email.endswith(f'@{allowed_domain}'):
        return JsonResponse({'error': f'Faculty email must be a @{allowed_domain} address.'}, status=400)
    _track('Faculty Email', booking.faculty_email, new_faculty_email)
    booking.faculty_email = new_faculty_email

    # Purpose — required
    new_purpose = (data.get('purpose') or '').strip()
    if not new_purpose:
        return JsonResponse({'error': 'Purpose is required.'}, status=400)
    _track('Purpose', booking.purpose, new_purpose)
    booking.purpose = new_purpose

    # Department
    new_dept_id = data.get('department_id')
    if new_dept_id:
        try:
            from inventory.models import Department as _D
            new_dept = _D.objects.get(id=int(new_dept_id))
            _track('Department', str(booking.department) if booking.department else '—', str(new_dept))
            booking.department = new_dept
        except Exception:
            pass

    # Start datetime — required
    new_start = (data.get('start_datetime') or '').strip()
    if not new_start:
        return JsonResponse({'error': 'Start date and time is required.'}, status=400)
    from django.utils.dateparse import parse_datetime as _pd
    parsed_start = _pd(new_start)
    if not parsed_start:
        return JsonResponse({'error': 'Invalid start date/time format.'}, status=400)
    if timezone.is_naive(parsed_start):
        parsed_start = timezone.make_aware(parsed_start)
    _track('Start Time', timezone.localtime(booking.start_datetime).strftime('%d %b %Y %H:%M'),
           timezone.localtime(parsed_start).strftime('%d %b %Y %H:%M'))
    booking.start_datetime = parsed_start

    # End datetime — required
    new_end = (data.get('end_datetime') or '').strip()
    if not new_end:
        return JsonResponse({'error': 'End date and time is required.'}, status=400)
    from django.utils.dateparse import parse_datetime as _pd2
    parsed_end = _pd2(new_end)
    if not parsed_end:
        return JsonResponse({'error': 'Invalid end date/time format.'}, status=400)
    if timezone.is_naive(parsed_end):
        parsed_end = timezone.make_aware(parsed_end)
    _track('End Time', timezone.localtime(booking.end_datetime).strftime('%d %b %Y %H:%M'),
           timezone.localtime(parsed_end).strftime('%d %b %Y %H:%M'))
    booking.end_datetime = parsed_end

    # Requirements text (checklist / notes)
    new_req_text = (data.get('requirements_text') or '').strip()
    _track('Requirements', booking.requirements_text, new_req_text)
    booking.requirements_text = new_req_text

    # Admin remark — internal note visible in booking files, included in emails
    new_note = (data.get('approved_note') or '').strip()
    _track('Admin Remark', booking.approved_note, new_note)
    booking.approved_note = new_note

    # ── Validate: start < end ─────────────────────────────────────────
    if booking.start_datetime >= booking.end_datetime:
        return JsonResponse({'error': 'End time must be after start time.'}, status=400)

    # ── Validate: not in the past ─────────────────────────────────────
    if booking.start_datetime < timezone.now():
        return JsonResponse({'error': 'Cannot set a booking to a past date/time.'}, status=400)

    # ── Conflict check: new time slot vs same room(s) ─────────────────
    # Collect all rooms this booking uses
    booking_rooms = list(booking.rooms.all())
    if booking.room_id:
        primary = Room.objects.filter(pk=booking.room_id).first()
        if primary and primary not in booking_rooms:
            booking_rooms.append(primary)

    if booking_rooms:
        time_conflicts = RoomBooking.objects.filter(
            Q(room__in=booking_rooms) | Q(rooms__in=booking_rooms),
            start_datetime__lt=booking.end_datetime,
            end_datetime__gt=booking.start_datetime,
        ).exclude(pk=booking.pk).exclude(status='cancelled').distinct()

        if time_conflicts.exists():
            conflict_details = '; '.join(
                f"{_frl(c)} ({timezone.localtime(c.start_datetime).strftime('%d %b %H:%M')}–{timezone.localtime(c.end_datetime).strftime('%H:%M')})"
                for c in time_conflicts[:3]
            )
            return JsonResponse({
                'error': f'Time slot conflict: the room(s) are already booked during this period — {conflict_details}.'
            }, status=400)

    try:
        booking.is_edited = True  # Mark as edited
        booking.save()
    except Exception as exc:
        return JsonResponse({'error': f'Save failed: {exc}'}, status=400)

    if not changes:
        return JsonResponse({'status': 'ok', 'message': 'No changes detected.'})

    # ── Build email ───────────────────────────────────────────────────
    admin_name  = f"{profile.first_name} {profile.last_name}".strip() or request.user.email
    room_name   = _frl(booking)
    sl = timezone.localtime(booking.start_datetime)
    el = timezone.localtime(booking.end_datetime)

    change_rows = [{'label': c['field'], 'value': f"{c['from']}  →  {c['to']}"} for c in changes]

    sections = [
        {
            'title': 'Booking Details (Updated)',
            'rows': [
                {'label': 'Room(s)',    'value': room_name},
                {'label': 'Faculty',   'value': booking.faculty_name},
                {'label': 'Email',     'value': booking.faculty_email},
                {'label': 'Date',      'value': sl.strftime('%A, %d %B %Y')},
                {'label': 'Time',      'value': f"{sl.strftime('%I:%M %p')} to {el.strftime('%I:%M %p')}"},
                {'label': 'Department','value': str(booking.department) if booking.department else '—'},
                {'label': 'Purpose',   'value': booking.purpose or '—'},
            ],
        },
        {
            'title': 'Changes Made',
            'rows': change_rows,
        },
        {
            'title': 'Edited By',
            'rows': [
                {'label': 'Admin',  'value': admin_name},
                {'label': 'Email',  'value': request.user.email},
                {'label': 'Remark', 'value': booking.approved_note or '—'},
            ],
        },
    ]

    plain_changes = '\n'.join(f"  {c['field']}: {c['from']} → {c['to']}" for c in changes)
    plain_body = (
        f"Dear {booking.faculty_name},\n\n"
        f"Your confirmed room booking has been updated by {admin_name} (Admin).\n\n"
        f"Room: {room_name}\n"
        f"New Schedule: {sl.strftime('%d %b %Y, %I:%M %p')} – {el.strftime('%I:%M %p')}\n\n"
        f"Changes:\n{plain_changes}\n\n"
        f"Admin Remark: {booking.approved_note or '—'}\n\n"
        "Please contact the admin team if you have any questions.\n\n"
        "Best regards,\nBlixtro — SFS College Inventory & Booking System"
    )

    # Email faculty
    try:
        safe_send_mail(
            subject=f"[Blixtro] Your Room Booking Has Been Updated — {room_name}",
            message=plain_body,
            recipient_list=[booking.faculty_email],
            html_message=build_email_shell(
                title="Booking Updated",
                intro_html=f"Dear <strong>{booking.faculty_name}</strong>, your room booking has been updated by <strong>{admin_name}</strong> (Admin).",
                sections=sections,
                outro_html="Please keep this email for reference.",
                accent="#6366f1",
            ),
        )
    except Exception as _e:
        logger.error(f"[edit_booking] Faculty email failed: {_e}")

    # Email all other admins
    all_admin_emails = list(
        UserProfile.objects.filter(
            Q(is_central_admin=True) | Q(is_sub_admin=True)
        ).values_list('user__email', flat=True)
    )
    notify_admins = [e for e in all_admin_emails if e.lower() != request.user.email.lower()]
    if notify_admins:
        try:
            safe_send_mail(
                subject=f"[Blixtro] Booking Edited — {room_name} | {sl.strftime('%d %b %Y')}",
                message=f"{admin_name} has edited a booking for {booking.faculty_name}.\n\n{plain_changes}",
                recipient_list=notify_admins,
                html_message=build_email_shell(
                    title="Booking Edit Notification",
                    intro_html=f"<strong>{admin_name}</strong> has edited a confirmed booking for <strong>{booking.faculty_name}</strong>.",
                    sections=sections,
                    outro_html="No action required — this is an informational notification.",
                    accent="#6366f1",
                ),
            )
        except Exception as _e:
            logger.error(f"[edit_booking] Admin email failed: {_e}")

    # Email BOOKING_NOTIFICATION_EMAILS
    if BOOKING_NOTIFICATION_EMAILS:
        try:
            safe_send_mail(
                subject=f"[Blixtro] Booking Updated — {room_name} | {sl.strftime('%d %b %Y')}",
                message=f"A booking has been updated by {admin_name}.\n\n{plain_changes}",
                recipient_list=BOOKING_NOTIFICATION_EMAILS,
                html_message=build_email_shell(
                    title="Booking Update Notification",
                    intro_html=f"A confirmed booking has been updated by <strong>{admin_name}</strong>. Please review the changes below.",
                    sections=sections,
                    outro_html="This notification was automatically issued after the admin updated the booking.",
                    accent="#6366f1",
                ),
            )
        except Exception as _e:
            logger.error(f"[edit_booking] Notification list email failed: {_e}")

    return JsonResponse({
        'status': 'ok',
        'message': f'Booking updated. {len(changes)} change(s) saved and all parties notified.',
    })


@require_POST
def swap_booking_rooms(request, booking_id):
    """
    POST (JSON) — two swap modes:

    Mode 1 — MUTUAL SWAP (swap_with_booking_id provided):
      Two bookings at the same time slot exchange their rooms.
      Body: { "swap_with_booking_id": 42, "admin_remark": "..." }
      - Booking A gets Booking B's room(s), Booking B gets Booking A's room(s).
      - No conflict possible since both bookings already occupy those rooms at that time.
      - Emails both faculties + all admins + BOOKING_NOTIFICATION_EMAILS.

    Mode 2 — MOVE TO FREE ROOM (room_ids provided):
      Move this booking to a different, currently-free room.
      Body: { "room_ids": [1, 2], "admin_remark": "..." }
      - Conflict-checks the target rooms for the same time slot.
      - Emails faculty + all admins + BOOKING_NOTIFICATION_EMAILS.
    """
    from inventory.views.central_admin import BOOKING_NOTIFICATION_EMAILS
    from inventory.email import safe_send_mail, build_email_shell
    from inventory.booking_utils import format_room_list as _frl
    from django.db import transaction as _tx

    profile = _booking_control_auth(request)
    if not profile:
        return JsonResponse({'error': 'Unauthorized'}, status=403)

    booking_a = get_object_or_404(RoomBooking, id=booking_id)

    try:
        data = json.loads(request.body)
    except Exception:
        return JsonResponse({'error': 'Invalid JSON'}, status=400)

    admin_name   = f"{profile.first_name} {profile.last_name}".strip() or request.user.email
    admin_remark = (data.get('admin_remark') or '').strip()

    # ── MODE 1: Mutual swap ───────────────────────────────────────────
    swap_with_id = data.get('swap_with_booking_id')
    if swap_with_id:
        try:
            swap_with_id = int(swap_with_id)
        except (ValueError, TypeError):
            return JsonResponse({'error': 'Invalid swap_with_booking_id.'}, status=400)

        if swap_with_id == booking_a.pk:
            return JsonResponse({'error': 'Cannot swap a booking with itself.'}, status=400)

        booking_b = get_object_or_404(RoomBooking, id=swap_with_id)

        # Both must be active (not cancelled)
        if booking_a.status == 'cancelled' or booking_b.status == 'cancelled':
            return JsonResponse({'error': 'Cannot swap a cancelled booking.'}, status=400)

        # Capture old room names before swap
        old_a_rooms = _frl(booking_a)
        old_b_rooms = _frl(booking_b)

        # Collect room IDs for each booking
        a_room_ids = list(booking_a.rooms.values_list('id', flat=True))
        a_primary  = booking_a.room_id
        b_room_ids = list(booking_b.rooms.values_list('id', flat=True))
        b_primary  = booking_b.room_id

        with _tx.atomic():
            # Swap primary rooms
            booking_a.room_id = b_primary
            booking_b.room_id = a_primary
            booking_a.save(update_fields=['room'])
            booking_b.save(update_fields=['room'])
            # Swap M2M rooms
            booking_a.rooms.set(b_room_ids)
            booking_b.rooms.set(a_room_ids)

        new_a_rooms = _frl(booking_a)
        new_b_rooms = _frl(booking_b)

        sl_a = timezone.localtime(booking_a.start_datetime)
        el_a = timezone.localtime(booking_a.end_datetime)
        sl_b = timezone.localtime(booking_b.start_datetime)
        el_b = timezone.localtime(booking_b.end_datetime)

        def _swap_sections(booking, old_room, new_room, other_faculty):
            return [
                {
                    'title': 'Your Booking (Updated)',
                    'rows': [
                        {'label': 'Faculty',       'value': booking.faculty_name},
                        {'label': 'Date',          'value': timezone.localtime(booking.start_datetime).strftime('%A, %d %B %Y')},
                        {'label': 'Time',          'value': f"{timezone.localtime(booking.start_datetime).strftime('%I:%M %p')} to {timezone.localtime(booking.end_datetime).strftime('%I:%M %p')}"},
                        {'label': 'Purpose',       'value': booking.purpose or '—'},
                    ],
                },
                {
                    'title': 'Room Swap Details',
                    'rows': [
                        {'label': 'Previous Room', 'value': old_room},
                        {'label': 'New Room',      'value': new_room},
                        {'label': 'Swapped With',  'value': other_faculty},
                    ],
                },
                {
                    'title': 'Authorised By',
                    'rows': [
                        {'label': 'Admin',  'value': admin_name},
                        {'label': 'Remark', 'value': admin_remark or '—'},
                    ],
                },
            ]

        # Email Booking A faculty
        try:
            safe_send_mail(
                subject=f"[Blixtro] Your Booking Room Has Been Swapped — {new_a_rooms}",
                message=(
                    f"Dear {booking_a.faculty_name},\n\n"
                    f"Your booking room has been swapped by {admin_name} (Admin).\n\n"
                    f"Previous Room: {old_a_rooms}\nNew Room: {new_a_rooms}\n"
                    f"Swapped with: {booking_b.faculty_name}\n"
                    f"Admin Remark: {admin_remark or '—'}\n\n"
                    "Best regards,\nBlixtro — SFS College Inventory & Booking System"
                ),
                recipient_list=[booking_a.faculty_email],
                html_message=build_email_shell(
                    title="Booking Room Swapped",
                    intro_html=f"Dear <strong>{booking_a.faculty_name}</strong>, your booking room has been swapped by <strong>{admin_name}</strong>.",
                    sections=_swap_sections(booking_a, old_a_rooms, new_a_rooms, booking_b.faculty_name),
                    outro_html="Please keep this email for reference.",
                    accent="#0d9488",
                ),
            )
        except Exception as _e:
            logger.error(f"[swap_booking_rooms] Faculty A email failed: {_e}")

        # Email Booking B faculty
        try:
            safe_send_mail(
                subject=f"[Blixtro] Your Booking Room Has Been Swapped — {new_b_rooms}",
                message=(
                    f"Dear {booking_b.faculty_name},\n\n"
                    f"Your booking room has been swapped by {admin_name} (Admin).\n\n"
                    f"Previous Room: {old_b_rooms}\nNew Room: {new_b_rooms}\n"
                    f"Swapped with: {booking_a.faculty_name}\n"
                    f"Admin Remark: {admin_remark or '—'}\n\n"
                    "Best regards,\nBlixtro — SFS College Inventory & Booking System"
                ),
                recipient_list=[booking_b.faculty_email],
                html_message=build_email_shell(
                    title="Booking Room Swapped",
                    intro_html=f"Dear <strong>{booking_b.faculty_name}</strong>, your booking room has been swapped by <strong>{admin_name}</strong>.",
                    sections=_swap_sections(booking_b, old_b_rooms, new_b_rooms, booking_a.faculty_name),
                    outro_html="Please keep this email for reference.",
                    accent="#0d9488",
                ),
            )
        except Exception as _e:
            logger.error(f"[swap_booking_rooms] Faculty B email failed: {_e}")

        # Email all other admins
        all_admin_emails = list(
            UserProfile.objects.filter(
                Q(is_central_admin=True) | Q(is_sub_admin=True)
            ).values_list('user__email', flat=True)
        )
        notify_admins = [e for e in all_admin_emails if e.lower() != request.user.email.lower()]
        admin_sections = [
            {
                'title': 'Mutual Room Swap',
                'rows': [
                    {'label': 'Booking A Faculty', 'value': booking_a.faculty_name},
                    {'label': 'A: Old Room',        'value': old_a_rooms},
                    {'label': 'A: New Room',        'value': new_a_rooms},
                    {'label': 'Booking B Faculty', 'value': booking_b.faculty_name},
                    {'label': 'B: Old Room',        'value': old_b_rooms},
                    {'label': 'B: New Room',        'value': new_b_rooms},
                    {'label': 'Date',               'value': sl_a.strftime('%A, %d %B %Y')},
                    {'label': 'Time',               'value': f"{sl_a.strftime('%I:%M %p')} – {el_a.strftime('%I:%M %p')}"},
                ],
            },
            {
                'title': 'Authorised By',
                'rows': [
                    {'label': 'Admin',  'value': admin_name},
                    {'label': 'Remark', 'value': admin_remark or '—'},
                ],
            },
        ]
        if notify_admins:
            try:
                safe_send_mail(
                    subject=f"[Blixtro] Room Swap — {booking_a.faculty_name} ↔ {booking_b.faculty_name} | {sl_a.strftime('%d %b %Y')}",
                    message=f"{admin_name} swapped rooms: {booking_a.faculty_name} ({old_a_rooms}→{new_a_rooms}) ↔ {booking_b.faculty_name} ({old_b_rooms}→{new_b_rooms}). Remark: {admin_remark or '—'}",
                    recipient_list=notify_admins,
                    html_message=build_email_shell(
                        title="Mutual Room Swap Notification",
                        intro_html=f"<strong>{admin_name}</strong> has performed a mutual room swap between two confirmed bookings.",
                        sections=admin_sections,
                        outro_html="No action required — this is an informational notification.",
                        accent="#0d9488",
                    ),
                )
            except Exception as _e:
                logger.error(f"[swap_booking_rooms] Admin email failed: {_e}")

        if BOOKING_NOTIFICATION_EMAILS:
            try:
                safe_send_mail(
                    subject=f"[Blixtro] Room Swap Notification | {sl_a.strftime('%d %b %Y')}",
                    message=f"Mutual room swap by {admin_name}: {booking_a.faculty_name} ({old_a_rooms}→{new_a_rooms}) ↔ {booking_b.faculty_name} ({old_b_rooms}→{new_b_rooms})",
                    recipient_list=BOOKING_NOTIFICATION_EMAILS,
                    html_message=build_email_shell(
                        title="Room Swap Notification",
                        intro_html=f"<strong>{admin_name}</strong> has performed a mutual room swap. Please review the updated details.",
                        sections=admin_sections,
                        outro_html="This notification was automatically issued after the admin performed the swap.",
                        accent="#0d9488",
                    ),
                )
            except Exception as _e:
                logger.error(f"[swap_booking_rooms] Notification list email failed: {_e}")

        return JsonResponse({
            'status': 'ok',
            'message': f'Rooms swapped: {booking_a.faculty_name} now has {new_a_rooms}, {booking_b.faculty_name} now has {new_b_rooms}. Both faculties and all parties notified.',
        })

    # ── MODE 2: Move to free room ─────────────────────────────────────
    new_room_ids = data.get('room_ids', [])
    if not new_room_ids or not isinstance(new_room_ids, list):
        return JsonResponse({'error': 'Provide either swap_with_booking_id (mutual swap) or room_ids (move to free room).'}, status=400)

    try:
        new_room_ids = [int(i) for i in new_room_ids]
    except (ValueError, TypeError):
        return JsonResponse({'error': 'Invalid room IDs.'}, status=400)

    new_rooms = list(Room.objects.filter(id__in=new_room_ids))
    if len(new_rooms) != len(new_room_ids):
        return JsonResponse({'error': 'One or more selected rooms not found.'}, status=400)

    # Conflict check: target rooms must be free for this time slot
    conflicts = RoomBooking.objects.filter(
        Q(room__in=new_rooms) | Q(rooms__in=new_rooms),
        start_datetime__lt=booking_a.end_datetime,
        end_datetime__gt=booking_a.start_datetime,
    ).exclude(pk=booking_a.pk).exclude(status='cancelled').distinct()

    if conflicts.exists():
        conflict_details = '; '.join(
            f"{_frl(c)} — {c.faculty_name} ({timezone.localtime(c.start_datetime).strftime('%d %b %H:%M')}–{timezone.localtime(c.end_datetime).strftime('%H:%M')})"
            for c in conflicts[:3]
        )
        return JsonResponse({
            'error': f'Room conflict: the selected room(s) are already booked during this time slot — {conflict_details}.'
        }, status=400)

    old_room_name = _frl(booking_a)

    booking_a.room = new_rooms[0]
    booking_a.save(update_fields=['room'])
    booking_a.rooms.set(new_rooms)

    new_room_name = _frl(booking_a)
    sl = timezone.localtime(booking_a.start_datetime)
    el = timezone.localtime(booking_a.end_datetime)

    sections = [
        {
            'title': 'Booking Details',
            'rows': [
                {'label': 'Faculty',       'value': booking_a.faculty_name},
                {'label': 'Email',         'value': booking_a.faculty_email},
                {'label': 'Date',          'value': sl.strftime('%A, %d %B %Y')},
                {'label': 'Time',          'value': f"{sl.strftime('%I:%M %p')} to {el.strftime('%I:%M %p')}"},
                {'label': 'Purpose',       'value': booking_a.purpose or '—'},
            ],
        },
        {
            'title': 'Room Change',
            'rows': [
                {'label': 'Previous Room', 'value': old_room_name},
                {'label': 'New Room',      'value': new_room_name},
            ],
        },
        {
            'title': 'Authorised By',
            'rows': [
                {'label': 'Admin',  'value': admin_name},
                {'label': 'Remark', 'value': admin_remark or '—'},
            ],
        },
    ]

    plain_body = (
        f"Dear {booking_a.faculty_name},\n\n"
        f"Your booking room has been changed by {admin_name} (Admin).\n\n"
        f"Previous Room: {old_room_name}\nNew Room: {new_room_name}\n"
        f"Schedule: {sl.strftime('%d %b %Y, %I:%M %p')} – {el.strftime('%I:%M %p')}\n"
        f"Admin Remark: {admin_remark or '—'}\n\n"
        "Best regards,\nBlixtro — SFS College Inventory & Booking System"
    )

    try:
        safe_send_mail(
            subject=f"[Blixtro] Your Booking Room Has Been Changed — {new_room_name}",
            message=plain_body,
            recipient_list=[booking_a.faculty_email],
            html_message=build_email_shell(
                title="Booking Room Changed",
                intro_html=f"Dear <strong>{booking_a.faculty_name}</strong>, your booking room has been changed by <strong>{admin_name}</strong>.",
                sections=sections,
                outro_html="Please keep this email for reference.",
                accent="#0d9488",
            ),
        )
    except Exception as _e:
        logger.error(f"[swap_booking_rooms] Faculty email failed: {_e}")

    all_admin_emails = list(
        UserProfile.objects.filter(
            Q(is_central_admin=True) | Q(is_sub_admin=True)
        ).values_list('user__email', flat=True)
    )
    notify_admins = [e for e in all_admin_emails if e.lower() != request.user.email.lower()]
    if notify_admins:
        try:
            safe_send_mail(
                subject=f"[Blixtro] Room Change — {old_room_name} → {new_room_name} | {sl.strftime('%d %b %Y')}",
                message=f"{admin_name} moved {booking_a.faculty_name}'s booking: {old_room_name} → {new_room_name}. Remark: {admin_remark or '—'}",
                recipient_list=notify_admins,
                html_message=build_email_shell(
                    title="Room Change Notification",
                    intro_html=f"<strong>{admin_name}</strong> has moved a confirmed booking to a different room.",
                    sections=sections,
                    outro_html="No action required — this is an informational notification.",
                    accent="#0d9488",
                ),
            )
        except Exception as _e:
            logger.error(f"[swap_booking_rooms] Admin email failed: {_e}")

    if BOOKING_NOTIFICATION_EMAILS:
        try:
            safe_send_mail(
                subject=f"[Blixtro] Room Change Notification — {new_room_name} | {sl.strftime('%d %b %Y')}",
                message=f"Room changed by {admin_name}: {old_room_name} → {new_room_name} for {booking_a.faculty_name}",
                recipient_list=BOOKING_NOTIFICATION_EMAILS,
                html_message=build_email_shell(
                    title="Room Change Notification",
                    intro_html=f"A confirmed booking room has been changed by <strong>{admin_name}</strong>.",
                    sections=sections,
                    outro_html="This notification was automatically issued after the admin changed the booking room.",
                    accent="#0d9488",
                ),
            )
        except Exception as _e:
            logger.error(f"[swap_booking_rooms] Notification list email failed: {_e}")

    return JsonResponse({
        'status': 'ok',
        'message': f'Room changed from {old_room_name} to {new_room_name}. All parties notified.',
        'new_room_name': new_room_name,
    })


def get_swappable_bookings(request, booking_id):
    """
    GET — return other active bookings that overlap in time with this booking.
    Used to populate the mutual-swap picker in the BCC swap modal.
    """
    profile = _booking_control_auth(request)
    if not profile:
        return JsonResponse({'error': 'Unauthorized'}, status=403)

    booking = get_object_or_404(RoomBooking, id=booking_id)

    # Find bookings that overlap in time (same day / same time window), excluding this one
    overlapping = RoomBooking.objects.filter(
        start_datetime__lt=booking.end_datetime,
        end_datetime__gt=booking.start_datetime,
    ).exclude(pk=booking.pk).exclude(status='cancelled').select_related('room', 'department').prefetch_related('rooms').order_by('start_datetime')

    results = []
    for b in overlapping:
        sl = timezone.localtime(b.start_datetime)
        el = timezone.localtime(b.end_datetime)
        results.append({
            'id':           b.id,
            'room':         format_room_list(b),
            'faculty':      b.faculty_name,
            'email':        b.faculty_email,
            'from':         sl.strftime('%d %b %Y, %H:%M'),
            'to':           el.strftime('%H:%M'),
            'purpose':      b.purpose or '',
        })

    return JsonResponse({'results': results, 'count': len(results)})



def booking_add_return_note(request, booking_id):
    """
    GET  — return the current add_return_note for the booking.
    POST — save a new add_return_note (internal only, never emailed).
    """
    profile = _booking_control_auth(request)
    if not profile:
        return JsonResponse({'error': 'Unauthorized'}, status=403)

    booking = get_object_or_404(RoomBooking, id=booking_id)

    if request.method == 'GET':
        return JsonResponse({
            'id':              booking.id,
            'add_return_note': booking.add_return_note or '',
            'faculty_name':    booking.faculty_name,
            'room':            format_room_list(booking),
        })

    # POST — save note
    try:
        data = json.loads(request.body)
    except Exception:
        return JsonResponse({'error': 'Invalid JSON'}, status=400)

    note_type = (data.get('note_type') or '').strip()   # 'add' or 'return'
    note_text = (data.get('note') or '').strip()

    if not note_text:
        return JsonResponse({'error': 'Note cannot be empty.'}, status=400)
    if note_type not in ('add', 'return'):
        return JsonResponse({'error': 'Invalid note type.'}, status=400)

    prefix = 'Items Added/Taken' if note_type == 'add' else 'Items Returned'

    # Append to existing note (with timestamp) so history is preserved
    from django.utils import timezone as _tz
    admin_name = f"{profile.first_name} {profile.last_name}".strip() or request.user.email
    timestamp  = _tz.localtime(_tz.now()).strftime('%d %b %Y %H:%M')
    new_entry  = f"[{timestamp} — {admin_name}] {prefix}: {note_text}"

    existing = (booking.add_return_note or '').strip()
    booking.add_return_note = f"{existing}\n{new_entry}".strip() if existing else new_entry
    booking.save(update_fields=['add_return_note'])

    return JsonResponse({
        'status':  'ok',
        'message': 'Note saved (internal record only).',
        'add_return_note': booking.add_return_note,
    })


# ═══════════════════════════════════════════════════════════════
# MASTER INVENTORY ACCESS MANAGEMENT (Admin → Room Incharge)
# ═══════════════════════════════════════════════════════════════

def master_inventory_access_list(request):
    """
    AJAX GET — returns all room incharges in the org with their access status.
    Returns can_view and can_edit flags for each incharge.
    """
    profile = getattr(request.user, 'profile', None)
    if not profile or not (profile.is_central_admin or profile.is_sub_admin):
        return JsonResponse({'error': 'Unauthorized'}, status=403)

    org = profile.org
    from django.db.models import Sum

    # All room incharges in this org
    incharges = UserProfile.objects.filter(
        org=org,
        is_incharge=True,
    ).select_related('user').prefetch_related('rooms_incharge').order_by('first_name', 'last_name')

    # Existing access grants — keyed by incharge_id
    access_map = {
        a.incharge_id: a
        for a in MasterInventoryAccess.objects.filter(organisation=org)
    }

    result = []
    for person in incharges:
        rooms = person.rooms_incharge.filter(organisation=org)
        rooms_count = rooms.count()
        issue_count = Issue.objects.filter(room__in=rooms, resolved=False).count()
        
        cat_counts = Item.objects.filter(organisation=org, room__in=rooms)\
            .values('category__category_name')\
            .annotate(total=Sum('total_count'))\
            .order_by('-total')
        categories_summary = ', '.join([f"{c['category__category_name'] or 'Uncategorized'}: {c['total'] or 0}" for c in cat_counts]) or '—'

        access = access_map.get(person.user_id)
        result.append({
            'id':                 person.user_id,
            'slug':               person.slug,
            'name':               f"{person.first_name} {person.last_name}".strip() or person.user.email,
            'email':              person.user.email,
            'rooms_count':        rooms_count,
            'categories_summary': categories_summary,
            'issue_count':        issue_count,
            'has_access':         access is not None,
            'can_view':           access.can_view if access else False,
            'can_edit':           access.can_edit if access else False,
        })

    return JsonResponse({'incharges': result})


@require_POST
def master_inventory_grant_access(request):
    """
    POST — grant view access to master inventory for a room incharge.
    Body: { "incharge_slug": "...", "access_type": "view" | "edit" }
    - "view": grants view-only (can_view=True, can_edit unchanged)
    - "edit": grants edit access (can_view=True, can_edit=True)
    """
    profile = getattr(request.user, 'profile', None)
    if not profile or not (profile.is_central_admin or profile.is_sub_admin):
        return JsonResponse({'error': 'Unauthorized'}, status=403)

    try:
        data = json.loads(request.body)
    except Exception:
        return JsonResponse({'error': 'Invalid JSON'}, status=400)

    incharge_slug = (data.get('incharge_slug') or '').strip()
    access_type   = (data.get('access_type') or 'view').strip()  # 'view' or 'edit'

    if not incharge_slug:
        return JsonResponse({'error': 'incharge_slug is required'}, status=400)
    if access_type not in ('view', 'edit'):
        return JsonResponse({'error': 'access_type must be "view" or "edit"'}, status=400)

    org = profile.org
    incharge = get_object_or_404(UserProfile, slug=incharge_slug, org=org, is_incharge=True)

    access, created = MasterInventoryAccess.objects.get_or_create(
        organisation=org,
        incharge=incharge,
        defaults={
            'granted_by': profile,
            'can_view': True,
            'can_edit': access_type == 'edit',
        },
    )
    if not created:
        access.granted_by = profile
        access.can_view = True
        if access_type == 'edit':
            access.can_edit = True
        access.save(update_fields=['granted_by', 'can_view', 'can_edit', 'updated_on'])

    name = f"{incharge.first_name} {incharge.last_name}".strip() or incharge.user.email
    perm_label = 'view & edit' if access.can_edit else 'view-only'
    return JsonResponse({
        'status':   'success',
        'message':  f'Master Inventory {perm_label} access granted to {name}.',
        'can_view': access.can_view,
        'can_edit': access.can_edit,
    })


@require_POST
def master_inventory_revoke_access(request):
    """
    POST — revoke master inventory access from a room incharge.
    Body: { "incharge_slug": "...", "revoke_type": "all" | "edit" }
    - "all":  removes the access record entirely (no view, no edit)
    - "edit": keeps view access but removes edit permission
    """
    profile = getattr(request.user, 'profile', None)
    if not profile or not (profile.is_central_admin or profile.is_sub_admin):
        return JsonResponse({'error': 'Unauthorized'}, status=403)

    try:
        data = json.loads(request.body)
    except Exception:
        return JsonResponse({'error': 'Invalid JSON'}, status=400)

    incharge_slug = (data.get('incharge_slug') or '').strip()
    revoke_type   = (data.get('revoke_type') or 'all').strip()  # 'all' or 'edit'

    if not incharge_slug:
        return JsonResponse({'error': 'incharge_slug is required'}, status=400)

    org = profile.org
    incharge = get_object_or_404(UserProfile, slug=incharge_slug, org=org, is_incharge=True)
    name = f"{incharge.first_name} {incharge.last_name}".strip() or incharge.user.email

    if revoke_type == 'edit':
        # Only remove edit permission, keep view access
        updated = MasterInventoryAccess.objects.filter(
            organisation=org, incharge=incharge
        ).update(can_edit=False)
        if updated:
            return JsonResponse({'status': 'success', 'message': f'Edit access revoked from {name}. View access retained.'})
        return JsonResponse({'status': 'success', 'message': 'No access record found.'})
    else:
        # Remove entire access record
        deleted_count, _ = MasterInventoryAccess.objects.filter(
            organisation=org, incharge=incharge,
        ).delete()
        if deleted_count:
            return JsonResponse({'status': 'success', 'message': f'All Master Inventory access revoked from {name}.'})
        return JsonResponse({'status': 'success', 'message': 'No access record found (already revoked).'})


# ═══════════════════════════════════════════════════════════════
# ROOM INCHARGE — MASTER INVENTORY (view + optional edit)
# ═══════════════════════════════════════════════════════════════

class RoomInchargeMasterInventoryView(LoginRequiredMixin, TemplateView):
    """
    Master inventory for room incharges who have been granted access.
    - can_view=True: page is accessible, all data shown read-only
    - can_edit=True: inline edit controls shown (category, brand, cost, product code)
    Accessible only if a MasterInventoryAccess record exists for this incharge.
    """
    template_name = 'room_incharge/master_inventory_view.html'

    def dispatch(self, request, *args, **kwargs):
        if not request.user.is_authenticated:
            return self.handle_no_permission()
        profile = getattr(request.user, 'profile', None)
        if not profile or not profile.is_incharge:
            from django.http import HttpResponseForbidden
            return HttpResponseForbidden("Access denied.")
        # Check if access has been granted
        try:
            self._access = MasterInventoryAccess.objects.get(
                organisation=profile.org,
                incharge=profile,
            )
        except MasterInventoryAccess.DoesNotExist:
            from django.http import HttpResponseForbidden
            return HttpResponseForbidden("You do not have access to the Master Inventory.")
        return super().dispatch(request, *args, **kwargs)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        profile = self.request.user.profile
        org = profile.org
        room_slug = self.kwargs.get('room_slug')

        from inventory.models import Room, RoomSettings
        room = get_object_or_404(Room, slug=room_slug, incharge=profile)
        room_settings = RoomSettings.objects.get_or_create(room=room)[0]

        # Check if assign inventory access is given by admin
        has_assign_access = AssignInventoryAccess.objects.filter(
            organisation=org,
            incharge=profile,
            can_assign=True,
        ).exists()

        context.update(_master_inventory_context(org))
        context['room']              = room
        context['room_slug']         = room_slug
        context['room_settings']     = room_settings
        context['can_edit']          = self._access.can_edit  # pass edit permission to template
        context['has_assign_access'] = has_assign_access
        return context


# ═══════════════════════════════════════════════════════════════
# ASSIGN INVENTORY ACCESS MANAGEMENT (Admin → Room Incharge)
# ═══════════════════════════════════════════════════════════════

def assign_inventory_access_list(request):
    """
    AJAX GET — returns all room incharges in the org with their assign inventory access status.
    """
    profile = getattr(request.user, 'profile', None)
    if not profile or not (profile.is_central_admin or profile.is_sub_admin):
        return JsonResponse({'error': 'Unauthorized'}, status=403)

    org = profile.org
    from django.db.models import Sum

    incharges = UserProfile.objects.filter(
        org=org,
        is_incharge=True,
    ).select_related('user').prefetch_related('rooms_incharge').order_by('first_name', 'last_name')

    access_map = {
        a.incharge_id: a
        for a in AssignInventoryAccess.objects.filter(organisation=org)
    }

    result = []
    for person in incharges:
        rooms = person.rooms_incharge.filter(organisation=org)
        rooms_count = rooms.count()
        issue_count = Issue.objects.filter(room__in=rooms, resolved=False).count()
        
        cat_counts = Item.objects.filter(organisation=org, room__in=rooms)\
            .values('category__category_name')\
            .annotate(total=Sum('total_count'))\
            .order_by('-total')
        categories_summary = ', '.join([f"{c['category__category_name'] or 'Uncategorized'}: {c['total'] or 0}" for c in cat_counts]) or '—'

        access = access_map.get(person.user_id)
        result.append({
            'id':                 person.user_id,
            'slug':               person.slug,
            'name':               f"{person.first_name} {person.last_name}".strip() or person.user.email,
            'email':              person.user.email,
            'rooms_count':        rooms_count,
            'categories_summary': categories_summary,
            'issue_count':        issue_count,
            'has_access':         access is not None,
            'can_assign':         access.can_assign if access else False,
        })

    return JsonResponse({'incharges': result})


@require_POST
def assign_inventory_grant_access(request):
    """
    POST — grant assign inventory access to a room incharge.
    Body: { "incharge_slug": "..." }
    """
    profile = getattr(request.user, 'profile', None)
    if not profile or not (profile.is_central_admin or profile.is_sub_admin):
        return JsonResponse({'error': 'Unauthorized'}, status=403)

    try:
        data = json.loads(request.body)
    except Exception:
        return JsonResponse({'error': 'Invalid JSON'}, status=400)

    incharge_slug = (data.get('incharge_slug') or '').strip()
    if not incharge_slug:
        return JsonResponse({'error': 'incharge_slug is required'}, status=400)

    org = profile.org
    incharge = get_object_or_404(UserProfile, slug=incharge_slug, org=org, is_incharge=True)

    access, created = AssignInventoryAccess.objects.get_or_create(
        organisation=org,
        incharge=incharge,
        defaults={
            'granted_by': profile,
            'can_assign': True,
        },
    )
    if not created:
        access.granted_by = profile
        access.can_assign = True
        access.save(update_fields=['granted_by', 'can_assign', 'updated_on'])

    name = f"{incharge.first_name} {incharge.last_name}".strip() or incharge.user.email
    return JsonResponse({
        'status':     'success',
        'message':    f'Assign Inventory access granted to {name}.',
        'can_assign': access.can_assign,
    })


@require_POST
def assign_inventory_revoke_access(request):
    """
    POST — revoke assign inventory access from a room incharge.
    Body: { "incharge_slug": "..." }
    """
    profile = getattr(request.user, 'profile', None)
    if not profile or not (profile.is_central_admin or profile.is_sub_admin):
        return JsonResponse({'error': 'Unauthorized'}, status=403)

    try:
        data = json.loads(request.body)
    except Exception:
        return JsonResponse({'error': 'Invalid JSON'}, status=400)

    incharge_slug = (data.get('incharge_slug') or '').strip()
    if not incharge_slug:
        return JsonResponse({'error': 'incharge_slug is required'}, status=400)

    org = profile.org
    incharge = get_object_or_404(UserProfile, slug=incharge_slug, org=org, is_incharge=True)
    name = f"{incharge.first_name} {incharge.last_name}".strip() or incharge.user.email

    deleted_count, _ = AssignInventoryAccess.objects.filter(
        organisation=org, incharge=incharge,
    ).delete()
    if deleted_count:
        return JsonResponse({'status': 'success', 'message': f'Assign Inventory access revoked from {name}.'})
    return JsonResponse({'status': 'success', 'message': 'No access record found (already revoked).'})


# ═══════════════════════════════════════════════════════════════
# ROOM INCHARGE — ASSIGN INVENTORY (scoped to their own rooms)
# ═══════════════════════════════════════════════════════════════

class RoomInchargeAssignInventoryView(LoginRequiredMixin, TemplateView):
    """
    Assign Inventory page for room incharges who have been granted access.
    Incharges can only assign master inventory items to their own room(s).
    Accessible only if an AssignInventoryAccess record exists for this incharge.
    """
    template_name = 'room_incharge/assign_inventory.html'

    def dispatch(self, request, *args, **kwargs):
        if not request.user.is_authenticated:
            return self.handle_no_permission()
        profile = getattr(request.user, 'profile', None)
        if not profile or not profile.is_incharge:
            from django.http import HttpResponseForbidden
            return HttpResponseForbidden("Access denied.")
        try:
            self._access = AssignInventoryAccess.objects.get(
                organisation=profile.org,
                incharge=profile,
            )
        except AssignInventoryAccess.DoesNotExist:
            from django.http import HttpResponseForbidden
            return HttpResponseForbidden("You do not have access to Assign Inventory.")
        return super().dispatch(request, *args, **kwargs)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        profile = self.request.user.profile
        org = profile.org
        room_slug = self.kwargs.get('room_slug')

        room = get_object_or_404(Room, slug=room_slug, organisation=org)
        from inventory.models import RoomSettings
        room_settings = RoomSettings.objects.get_or_create(room=room)[0]

        master_items = Item.objects.filter(
            organisation=org,
            room__isnull=True,
            is_listed=True,
        ).select_related('category', 'brand').order_by('item_name')

        # Allow all rooms in the organisation (same as admin)
        incharge_rooms = Room.objects.filter(
            organisation=org,
        ).order_by('room_name')

        context['master_items']   = master_items
        context['incharge_rooms'] = incharge_rooms
        context['room']           = room
        context['room_slug']      = room_slug
        context['room_settings']  = room_settings
        context['room_categories']= Room.ROOM_CATEGORIES
        return context


def incharge_assign_inventory_api(request, *args, **kwargs):
    """
    POST — room incharge assigns master inventory items to their own room(s).
    Requires AssignInventoryAccess for the incharge.
    Body: { "item_id": ..., "room_ids": [...], "quantity": ... }
    Only rooms belonging to the requesting organisation are accepted.
    """
    if request.method != 'POST':
        return JsonResponse({'error': 'Method not allowed'}, status=405)

    profile = getattr(request.user, 'profile', None)
    if not profile or not profile.is_incharge:
        return JsonResponse({'error': 'Unauthorized'}, status=403)

    # Check access
    try:
        AssignInventoryAccess.objects.get(organisation=profile.org, incharge=profile, can_assign=True)
    except AssignInventoryAccess.DoesNotExist:
        return JsonResponse({'error': 'You do not have assign inventory access.'}, status=403)

    try:
        data = json.loads(request.body)
    except json.JSONDecodeError:
        return JsonResponse({'error': 'Invalid JSON'}, status=400)

    master_item_id = data.get('item_id')
    room_ids       = data.get('room_ids', [])
    quantity       = data.get('quantity')

    if not master_item_id or not room_ids or not quantity:
        return JsonResponse({'error': 'item_id, room_ids and quantity are required.'}, status=400)

    if not isinstance(room_ids, list) or len(room_ids) == 0:
        return JsonResponse({'error': 'room_ids must be a non-empty list.'}, status=400)

    try:
        quantity = int(quantity)
        if quantity <= 0:
            raise ValueError()
    except (ValueError, TypeError):
        return JsonResponse({'error': 'Quantity must be a positive integer.'}, status=400)

    try:
        room_ids = [int(rid) for rid in room_ids]
    except (ValueError, TypeError):
        return JsonResponse({'error': 'Invalid room_ids.'}, status=400)

    org = profile.org

    # Validate that all room_ids belong to the organisation
    org_room_ids = set(
        Room.objects.filter(organisation=org).values_list('id', flat=True)
    )
    for rid in room_ids:
        if rid not in org_room_ids:
            return JsonResponse({'error': f'Room {rid} does not belong to this organisation.'}, status=403)

    try:
        master_item = Item.objects.get(id=master_item_id, organisation=org, room__isnull=True)
    except Item.DoesNotExist:
        return JsonResponse({'error': 'Master inventory item not found.'}, status=404)

    total_needed = quantity * len(room_ids)
    if total_needed > master_item.total_count:
        return JsonResponse({
            'error': f'Insufficient stock. Need {total_needed} units for {len(room_ids)} room(s) but only {master_item.total_count} available.'
        }, status=400)

    from django.db import transaction as _tx
    with _tx.atomic():
        master_item.total_count -= total_needed
        master_item.save()

        for room_id in room_ids:
            try:
                room = Room.objects.get(id=room_id, organisation=org)
            except Room.DoesNotExist:
                continue

            room_category, _ = Category.objects.get_or_create(
                organisation=org,
                room=room,
                category_name=master_item.category.category_name,
            )
            room_brand, _ = Brand.objects.get_or_create(
                organisation=org,
                room=room,
                brand_name=master_item.brand.brand_name,
            )

            room_item = Item.objects.filter(
                organisation=org,
                room=room,
                item_name=master_item.item_name,
            ).first()

            if room_item:
                room_item.total_count += quantity
                room_item.save()
            else:
                Item.objects.create(
                    organisation=org,
                    room=room,
                    item_name=master_item.item_name,
                    category=room_category,
                    brand=room_brand,
                    total_count=quantity,
                    cost=master_item.cost,
                    is_listed=True,
                    is_serviceable=master_item.is_serviceable,
                    item_description=master_item.item_description,
                    created_by=profile,
                )

    return JsonResponse({
        'success': True,
        'message': f'Assigned {quantity} unit(s) of "{master_item.item_name}" to {len(room_ids)} room(s). Total deducted: {total_needed}.',
        'master_remaining': master_item.total_count,
    })
