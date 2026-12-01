"""Read-only, tenant-scoped order download for the QuickShip home dashboard."""
import csv
import json

from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.db.models.functions import Coalesce
from django.http import HttpResponseBadRequest, StreamingHttpResponse
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.utils.http import content_disposition_header
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET

from .access import get_active_tenant, is_super_admin
from .models import ShiprocketOrder, Tenant, TenantMembership


def export_businesses(request):
    """Used for both the visible selector and the actual download authorization."""
    tenants = Tenant.objects.filter(is_active=True).only("id", "slug", "name").order_by("name", "pk")
    user = request.user
    if not user.is_authenticated or not user.is_active:
        return tenants.none()
    if is_super_admin(user):
        return tenants
    tenant = get_active_tenant(request)
    if tenant is None:
        return tenants.none()
    return tenants.filter(pk=tenant.pk, memberships__user=user, memberships__is_active=True,
                          memberships__role=TenantMembership.ROLE_VENDOR_OWNER)


HEADERS = (
    "quickship_order_id", "order_number", "source", "channel_order_id", "woocommerce_order_id",
    "order_date", "created_at", "status", "customer_name", "customer_phone", "customer_email",
    "address_line_1", "address_line_2", "city", "state", "pin_code", "country",
    "payment_method", "payment_received_at", "total", "courier", "tracking_number", "items",
)


class _RowBuffer:
    def write(self, text):
        return text


def _safe_text(value):
    # csv.writer handles quoting, not formulas. Preserve numeric totals as numbers.
    if isinstance(value, str) and (value.lstrip().startswith(("=", "+", "-", "@"))
                                   or value.startswith(("\t", "\r", "\n"))):
        return "'" + value
    return value


def _local_iso(dt):
    return timezone.localtime(dt).isoformat() if dt else ""


def _items(items):
    # Include line details, not arbitrary marketplace metadata or credentials.
    keys = ("name", "sku", "quantity", "price", "unit_price", "total", "line_type")
    lines = [{k: item[k] for k in keys if k in item and isinstance(item[k], (str, int, float))}
             for item in items if isinstance(item, dict)] if isinstance(items, list) else []
    return json.dumps(lines, ensure_ascii=False, separators=(",", ":"))


def _csv_rows(orders):
    writer = csv.writer(_RowBuffer())
    yield "\ufeff" + writer.writerow(HEADERS)
    for order in orders.iterator(chunk_size=250):
        address = order.display_shipping_address
        row = (
            order.pk, order.shiprocket_order_id, order.source, order.channel_order_id, order.woocommerce_order_id,
            _local_iso(order.order_date), _local_iso(order.created_at), order.local_status,
            address.get("name"), address.get("phone"), address.get("email"), address.get("address_1"),
            address.get("address_2"), address.get("city"), address.get("state"), address.get("pincode"),
            address.get("country"), order.payment_method, _local_iso(order.payment_received_at),
            order.total, order.courier_name, order.tracking_number, _items(order.order_items),
        )
        yield writer.writerow(_safe_text(cell) for cell in row)


@login_required
@require_GET
@never_cache
def dashboard_order_export_csv(request):
    businesses = export_businesses(request)
    if not businesses.exists():
        raise PermissionDenied
    slugs = request.GET.getlist("business")
    periods = request.GET.getlist("period") or ["all"]
    if len(slugs) != 1 or not slugs[0] or len(periods) != 1 or periods[0] not in ("all", "month"):
        return HttpResponseBadRequest("Choose one business and either all dates or this month.")
    business = get_object_or_404(businesses, slug=slugs[0])
    today = timezone.localdate()
    orders = ShiprocketOrder.objects.filter(tenant_id=business.pk).annotate(
        effective_date=Coalesce("order_date", "created_at"))
    period = periods[0]
    if period == "month":
        orders = orders.filter(effective_date__year=today.year, effective_date__month=today.month)
    label = today.strftime("%Y-%m") if period == "month" else "all-dates"
    response = StreamingHttpResponse(_csv_rows(orders.order_by("-effective_date", "-pk")),
                                     content_type="text/csv; charset=utf-8")
    response["Content-Disposition"] = content_disposition_header(
        True, f"quickship-orders-{business.slug}-{label}-{today.isoformat()}.csv")
    return response
