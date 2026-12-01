"""Download Address Bro customer imports from the selected QuickShip business."""
import csv
import re
from collections import Counter

from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.validators import validate_email
from django.http import HttpResponseBadRequest, StreamingHttpResponse
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.utils.http import content_disposition_header
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET

from .dashboard_order_export import export_businesses
from .models import MobileCustomerProfile, ShiprocketOrder


HEADERS = ("Customer name", "Mobile number", "Address", "Address line 2", "Landmark",
           "City", "State", "PIN code", "Email")
FIELDS = ("name", "phone", "address_1", "address_2", "landmark", "city", "state", "pincode", "email")
PROFILE_FIELDS = tuple(k for k in FIELDS if k != "landmark")
ORDER_FIELDS = ("source", "shipping_address", "billing_address", "raw_payload", "customer_name",
                "customer_phone", "customer_email", "manual_customer_name", "manual_customer_phone",
                "manual_customer_email", "manual_customer_alternate_phone", "manual_shipping_address_1",
                "manual_shipping_address_2", "manual_shipping_city", "manual_shipping_state",
                "manual_shipping_pincode", "manual_shipping_country")


def _norm(value):
    return " ".join(str(value or "").casefold().split())


def _order_contact(order):
    address = order.display_shipping_address
    # Use a separately recorded landmark only for the same address. In particular,
    # never borrow an old landmark after a manual change to an order's street.
    if address.get("address_1") and address.get("pincode"):
        landmarks = set()
        for candidate in (order.shipping_address, order.billing_address):
            if not isinstance(candidate, dict):
                continue
            landmark = candidate.get("landmark")
            if not isinstance(landmark, str) or not landmark.strip():
                continue
            if all(_norm(candidate.get(k)) == _norm(address.get(k)) for k in ("address_1", "address_2", "pincode")):
                landmarks.add(landmark.strip())
        if len(landmarks) == 1:
            address["landmark"] = landmarks.pop()
    return address


def _contact_rows(tenant_id):
    profiles = MobileCustomerProfile.objects.filter(tenant_id=tenant_id).order_by("pk").values(*PROFILE_FIELDS)
    orders = ShiprocketOrder.objects.filter(tenant_id=tenant_id).order_by("pk").only(*ORDER_FIELDS)
    for profile in profiles.iterator(chunk_size=500):
        yield profile
    for order in orders.iterator(chunk_size=250):
        yield _order_contact(order)


def _mobile(value):
    if not re.fullmatch(r"\+?[0-9][0-9 ()-]*", value):
        return ""
    digits = re.sub("[^0-9]", "", value)
    return digits if 7 <= len(digits) <= 15 else ""


def _phone_key(digits):
    # Compare local Indian mobiles with +91 equivalents; don't truncate
    # international numbers, change PINs, or coerce numbers into Excel floats.
    return digits[2:] if re.fullmatch(r"91[6-9][0-9]{9}", digits) else digits


def _unsafe(value):
    return value.lstrip().startswith(("=", "+", "-", "@", "＝", "＋", "－", "＠")) or any(
        ord(c) < 32 and c not in "\r\n" for c in value)


def _prepared_contacts(tenant_id):
    rows = {}
    phones, emails = Counter(), Counter()
    for contact in _contact_rows(tenant_id):
        row = [str(contact.get(k) or "").strip() for k in FIELDS]
        if not any(row):
            continue
        digits = _mobile(row[1])
        if digits:
            row[1] = digits
        row = tuple(row)
        phone, email = _phone_key(digits), row[8].casefold()
        # A profile and an order may differ only by +91 or email casing. If the
        # name and all address fields also agree, keep the first representation.
        identity = (row[0], phone or row[1], *row[2:8], email)
        if identity in rows:
            continue
        rows[identity] = (row, phone, email)
        if phone:
            phones[phone] += 1
        if email:
            emails[email] += 1

    for row, phone, email in rows.values():
        reasons = []
        if not row[0] or not row[2] or not phone:
            reasons.append("Missing name, street address or usable mobile number")
        if not all(row[5:8]):
            reasons.append("Incomplete city, state or PIN")
        if (phone and phones[phone] > 1) or (email and emails[email] > 1):
            reasons.append("Shared contact details on different records")
        if email:
            try:
                validate_email(row[8])
            except ValidationError:
                reasons.append("Check email address")
        if any(map(_unsafe, row)):
            reasons.append("Potential spreadsheet formula or control character")
        yield row, "; ".join(reasons)


class _CsvBuffer:
    def write(self, value):
        return value


def _csv_rows(tenant_id, review):
    writer = csv.writer(_CsvBuffer())
    yield writer.writerow((*HEADERS, "Review reason") if review else HEADERS)
    for row, reason in _prepared_contacts(tenant_id):
        if review and reason:
            yield writer.writerow((*("'" + v if _unsafe(v) else v for v in row), reason))
        elif not review and not reason:
            yield writer.writerow(row)


@login_required
@require_GET
@never_cache
def dashboard_addressbro_customers_csv(request):
    allowed = export_businesses(request)
    if not allowed.exists():
        raise PermissionDenied
    business = request.GET.getlist("business")
    kind = request.GET.getlist("kind") or ["import"]
    if len(business) != 1 or not business[0] or len(kind) != 1 or kind[0] not in ("import", "review"):
        return HttpResponseBadRequest("Choose one business and a customer file type.")
    tenant = get_object_or_404(allowed, slug=business[0])
    response = StreamingHttpResponse(_csv_rows(tenant.pk, kind[0] == "review"), content_type="text/csv; charset=utf-8")
    filename = f"addressbro-customers-{tenant.slug}-{kind[0]}-{timezone.localdate().isoformat()}.csv"
    response["Content-Disposition"] = content_disposition_header(True, filename)
    return response
