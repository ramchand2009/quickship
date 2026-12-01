import codecs
import csv
import io
import json
from datetime import datetime, time, timedelta
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from .models import ShiprocketOrder, Tenant, TenantMembership


class DashboardOrderExportTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.shop = Tenant.objects.create(name="Export Shop", slug="export-shop")
        cls.other = Tenant.objects.create(name="Other Export Shop", slug="other-export-shop")
        cls.inactive = Tenant.objects.create(name="Inactive Export Shop", slug="inactive-export", is_active=False)
        user = get_user_model().objects.create_user
        cls.staff = user(username="export-admin", is_staff=True)
        cls.owner = user(username="export-owner")
        cls.viewer = user(username="export-viewer")
        cls.ordinary = user(username="export-ordinary")
        TenantMembership.objects.create(tenant=cls.shop, user=cls.owner, role=TenantMembership.ROLE_VENDOR_OWNER)
        TenantMembership.objects.create(tenant=cls.shop, user=cls.viewer, role=TenantMembership.ROLE_VENDOR_VIEWER)
        cls.active_order = ShiprocketOrder.objects.create(
            tenant=cls.shop, shiprocket_order_id="00121", local_status=ShiprocketOrder.STATUS_PACKED,
            manual_customer_name="மதி, Kumar", manual_customer_phone="0987654321",
            manual_customer_email="buyer@example.test", manual_shipping_address_1='First floor, "Block A"\nLane 2',
            manual_shipping_pincode="001234", tracking_number="001122", total=Decimal("30.50"),
            order_items=[{"name": "Filter coffee", "sku": "COFFEE", "quantity": 2, "price": "15.25",
                          "internal_token": "never-export-item-secret"}],
            raw_payload={"internal": "never-export-raw-payload"},
        )
        cls.cancelled = ShiprocketOrder.objects.create(tenant=cls.shop, shiprocket_order_id="C-991",
            local_status=ShiprocketOrder.STATUS_CANCELLED, manual_customer_name="=1+1")
        cls.foreign = ShiprocketOrder.objects.create(tenant=cls.other, shiprocket_order_id="foreign-private-order")

    def setUp(self):
        self.url = reverse("dashboard_order_export_csv")

    def download(self, **params):
        response = self.client.get(self.url, params)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.streaming)
        self.assertIn("attachment", response["Content-Disposition"])
        self.assertIn("text/csv", response["Content-Type"])
        raw = b"".join(response.streaming_content)
        self.assertTrue(raw.startswith(codecs.BOM_UTF8))
        reader = csv.DictReader(io.StringIO(raw.decode("utf-8-sig"), newline=""))
        self.assertTrue({"quickship_order_id", "order_number", "customer_name", "customer_phone",
                         "customer_email", "address_line_1", "pin_code", "status", "total",
                         "tracking_number", "items"}.issubset(reader.fieldnames))
        return list(reader), raw

    def test_dashboard_controls_and_direct_permission(self):
        self.assertEqual(self.client.get(self.url, {"business": self.shop.slug}).status_code, 302)
        for who in (self.viewer, self.ordinary):
            with self.subTest(who=who):
                self.client.force_login(who)
                self.assertIn(self.client.get(self.url, {"business": self.shop.slug}).status_code, (403, 404))
                self.assertNotContains(self.client.get(reverse("home")), self.url)
        for who in (self.owner, self.staff):
            with self.subTest(who=who):
                self.client.force_login(who)
                dashboard = self.client.get(reverse("home"))
                self.assertContains(dashboard, self.url)
                if who == self.staff:
                    self.assertContains(dashboard, reverse("customer_export_xlsx"))

    def test_business_selection_fails_closed(self):
        self.client.force_login(self.staff)
        for params in ({}, {"business": "does-not-exist"}, {"business": self.inactive.slug},
                       {"business": self.shop.slug, "period": "invalid"}):
            with self.subTest(params=params):
                self.assertIn(self.client.get(self.url, params).status_code, (400, 404))
        self.client.force_login(self.owner)
        self.assertIn(self.client.get(self.url, {"business": self.other.slug}).status_code, (403, 404))
        TenantMembership.objects.filter(tenant=self.shop, user=self.owner).update(is_active=False)
        self.assertIn(self.client.get(self.url, {"business": self.shop.slug}).status_code, (403, 404))

    def test_staff_and_owner_export_same_tenant_all_statuses_without_writes(self):
        exports = []
        for who in (self.owner, self.staff):
            self.client.force_login(who)
            with CaptureQueriesContext(connection) as queries:
                rows, raw = self.download(business=self.shop.slug)
            self.assertFalse(any(q["sql"].lstrip().split(" ", 1)[0].upper() in {"INSERT", "DELETE", "UPDATE", "REPLACE"}
                and "core_" in q["sql"].lower() for q in queries.captured_queries))
            self.assertNotIn(self.foreign.shiprocket_order_id.encode(), raw)
            self.assertNotIn(b"never-export", raw)
            exports.append(rows)
        self.assertEqual(exports[0], exports[1])
        indexed = {r["quickship_order_id"]: r for r in exports[0]}
        self.assertEqual(set(indexed), {str(self.active_order.pk), str(self.cancelled.pk)})
        row = indexed[str(self.active_order.pk)]
        self.assertEqual(row["order_number"], "00121")
        self.assertEqual(row["customer_name"], self.active_order.manual_customer_name)
        self.assertEqual(row["customer_phone"], "0987654321")
        self.assertEqual(row["customer_email"], "buyer@example.test")
        self.assertIn('"Block A"', row["address_line_1"])
        self.assertEqual(row["pin_code"], "001234")
        self.assertEqual(row["status"], ShiprocketOrder.STATUS_PACKED)
        self.assertEqual(Decimal(row["total"]), Decimal("30.50"))
        self.assertEqual(row["tracking_number"], "001122")
        items = json.loads(row["items"])
        self.assertIsInstance(items, list)
        self.assertEqual([i["sku"] for i in items], ["COFFEE"])
        cancelled = indexed[str(self.cancelled.pk)]
        self.assertEqual(cancelled["status"], ShiprocketOrder.STATUS_CANCELLED)
        self.assertEqual(cancelled["customer_name"], "'=1+1")
        self.assertEqual(json.loads(cancelled["items"]), [])
        empty = Tenant.objects.create(name="Empty Export", slug="empty-export")
        self.assertEqual(self.download(business=empty.slug)[0], [])

    def test_month_uses_local_boundaries_and_creation_date_if_no_order_date(self):
        self.client.force_login(self.owner)
        with timezone.override("Asia/Kolkata"):
            first_date = timezone.localdate().replace(day=1)
            next_date = (first_date + timedelta(days=32)).replace(day=1)
            start = timezone.make_aware(datetime.combine(first_date, time.min))
            end = timezone.make_aware(datetime.combine(next_date, time.min))
            just_before = start - timedelta(seconds=1)
            ShiprocketOrder.objects.filter(pk=self.active_order.pk).update(order_date=start, created_at=just_before)
            ShiprocketOrder.objects.filter(pk=self.cancelled.pk).update(order_date=None, created_at=end - timedelta(seconds=1))
            for num, order_date, created in (("previous", just_before, start), ("future", end, start),
                                             ("old-created", None, just_before)):
                order = ShiprocketOrder.objects.create(tenant=self.shop, shiprocket_order_id=num)
                ShiprocketOrder.objects.filter(pk=order.pk).update(order_date=order_date, created_at=created)
            rows, _ = self.download(business=self.shop.slug, period="month")
        self.assertEqual({r["order_number"] for r in rows}, {"00121", "C-991"})

    def test_all_orders_not_limited_to_existing_management_export_cap(self):
        self.client.force_login(self.owner)
        ShiprocketOrder.objects.bulk_create(
            [ShiprocketOrder(tenant=self.shop, shiprocket_order_id=f"bulk-export-{n}") for n in range(5000)],
            batch_size=200)
        rows, _ = self.download(business=self.shop.slug, period="all")
        self.assertEqual(len(rows), 5002)
        self.assertEqual(len({r["quickship_order_id"] for r in rows}), 5002)
