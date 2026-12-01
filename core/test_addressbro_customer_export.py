import csv
import io

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from .models import MobileCustomerProfile, ShiprocketOrder, Tenant, TenantMembership


IMPORT_COLUMNS = [
    "Customer name", "Mobile number", "Address", "Address line 2", "Landmark",
    "City", "State", "PIN code", "Email",
]


class AddressBroCustomerExportTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.shop = Tenant.objects.create(name="Address Test Shop", slug="address-test-shop")
        cls.other = Tenant.objects.create(name="Other Test Shop", slug="other-address-test")
        cls.inactive = Tenant.objects.create(name="Inactive Test", slug="inactive-address", is_active=False)
        users = get_user_model().objects
        cls.admin = users.create_user(username="address-test-staff", is_staff=True)
        cls.owner = users.create_user(username="address-test-owner")
        cls.viewer = users.create_user(username="address-test-viewer")
        cls.outsider = users.create_user(username="address-test-unassigned")
        for user, role in ((cls.owner, TenantMembership.ROLE_VENDOR_OWNER),
                           (cls.viewer, TenantMembership.ROLE_VENDOR_VIEWER)):
            TenantMembership.objects.create(tenant=cls.shop, user=user, role=role)

    def setUp(self):
        self.url = reverse("dashboard_addressbro_customers_csv")

    def profile(self, name, phone, **fields):
        defaults = dict(tenant=self.shop, address_1="18 Test Street", city="Chennai",
                        state="Tamil Nadu", pincode="600001")
        return MobileCustomerProfile.objects.create(name=name, phone=phone, **{**defaults, **fields})

    def ordersource(self, code, tenant=None, **fields):
        return ShiprocketOrder.objects.create(tenant=tenant or self.shop, shiprocket_order_id=code, **fields)

    def download(self, **params):
        response = self.client.get(self.url, {"business": self.shop.slug, **params})
        self.assertEqual(response.status_code, 200)
        self.assertIn("attachment", response["Content-Disposition"])
        self.assertIn("text/csv", response["Content-Type"])
        self.assertIn("no-store", response["Cache-Control"])
        body = b"".join(response.streaming_content) if response.streaming else response.content
        reader = csv.DictReader(io.StringIO(body.decode("utf-8-sig"), newline=""))
        rows = list(reader)
        self.assertTrue(all(None not in row for row in rows))
        return reader.fieldnames, rows

    def test_import_format_profile_only_order_only_and_exact_repeat(self):
        self.client.force_login(self.owner)
        name, phone = "மதி, Sample", "9876500001"
        street = 'Flat 4, "South Block"\nTest Lane'
        self.profile(name, phone, address_1=street, address_2="Floor 3", email="buyer@example.test")
        self.ordersource("duplicate", manual_customer_name=name, manual_customer_phone=phone,
                         manual_shipping_address_1=street, manual_shipping_address_2="Floor 3",
                         manual_shipping_city="Chennai", manual_shipping_state="Tamil Nadu",
                         manual_shipping_pincode="600001", manual_customer_email="buyer@example.test")
        self.profile("Only in address book", "9876500002")
        self.ordersource("order-only", local_status=ShiprocketOrder.STATUS_CANCELLED,
                         shipping_address=dict(name="Order-only buyer", address_1="16 Mill St",
                            phone="9876500003", pincode="625001", landmark="Next to clock tower",
                            state="Tamil Nadu", city="Madurai"),
                         raw_payload={"api_token": "never-export-this-test-field"})
        fields, rows = self.download()
        self.assertEqual(fields, IMPORT_COLUMNS)
        self.assertEqual(len(rows), 3)
        indexed = {r["Customer name"]: r for r in rows}
        self.assertEqual(list(indexed[name].values()), [name, phone, street, "Floor 3", "",
                         "Chennai", "Tamil Nadu", "600001", "buyer@example.test"])
        self.assertEqual(indexed["Order-only buyer"]["Landmark"], "Next to clock tower")
        self.assertEqual(indexed["Only in address book"]["Email"], "")
        self.assertNotIn("never-export-this-test-field", str(rows))

    def test_conflicts_missing_data_and_unsafe_cells_are_separate_from_import(self):
        self.client.force_login(self.owner)
        self.profile("Same customer", "9876500010", address_1="Old Street")
        self.profile("Same customer", "+91 9876500010", address_1="New Street")
        self.profile("Other person sharing phone", "9876500010", address_1="Another Street")
        self.profile("Missing street", "9876500011", address_1="")
        self.profile("=1+2", "9876500012")
        self.profile("Valid neighbour", "9876500013")
        fields, ready = self.download(kind="import")
        self.assertEqual(fields, IMPORT_COLUMNS)
        self.assertEqual([r["Customer name"] for r in ready], ["Valid neighbour"])
        fields, review = self.download(kind="review")
        self.assertTrue(set(IMPORT_COLUMNS).issubset(fields))
        self.assertCountEqual([r["Customer name"] for r in review], [
            "Same customer", "Same customer", "Other person sharing phone", "Missing street", "'=1+2",
        ])
        self.assertEqual(next(r["Address"] for r in review if r["Customer name"] == "Missing street"), "")

    def test_verified_landmark_only_and_text_identifiers_survive_round_trip(self):
        self.client.force_login(self.owner)
        self.profile("Saved customer", "+91 98765-00021", pincode="012345", email="Saved@example.test")
        self.ordersource("edited", manual_customer_name="Saved customer", manual_customer_phone="9876500021",
                         manual_shipping_address_1="18 Test Street", manual_shipping_pincode="012345",
                         manual_shipping_city="Chennai", manual_shipping_state="Tamil Nadu",
                         manual_customer_email="saved@example.test",
                         shipping_address={"address_1": "Former street", "pincode": "012345", "landmark": "Old landmark"})
        _, rows = self.download()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["PIN code"], "012345")
        self.assertEqual(rows[0]["Mobile number"], "919876500021")
        self.assertEqual(rows[0]["Landmark"], "")
        self.assertFalse(self.download(kind="review")[1])

    def test_permissions_scope_both_downloads_and_dashboard(self):
        self.profile("Foreign profile", "9876500004", tenant=self.other)
        self.ordersource("foreign-order", tenant=self.other, manual_customer_name="Foreign order")
        self.profile("Local profile", "9876500004")
        for kind in ("import", "review"):
            params = {"business": self.shop.slug, "kind": kind}
            self.client.logout()
            self.assertEqual(self.client.get(self.url, params).status_code, 302)
            for user in (self.viewer, self.outsider):
                self.client.force_login(user)
                self.assertNotContains(self.client.get(reverse("home")), self.url)
                self.assertIn(self.client.get(self.url, params).status_code, (403, 404))
            for user in (self.owner, self.admin):
                self.client.force_login(user)
                self.assertContains(self.client.get(reverse("home")), self.url)
                _, rows = self.download(kind=kind)
                self.assertNotIn("Foreign", str(rows))
                if kind == "import":
                    self.assertEqual([r["Customer name"] for r in rows], ["Local profile"])
                if user == self.owner:
                    self.assertIn(self.client.get(self.url, {**params, "business": self.other.slug}).status_code,
                                  (403, 404))
        TenantMembership.objects.filter(user=self.owner).update(is_active=False)
        self.client.force_login(self.owner)
        self.assertIn(self.client.get(self.url, {"business": self.shop.slug}).status_code, (403, 404))

    def test_import_is_header_only_when_empty_and_requires_explicit_valid_selection(self):
        self.client.force_login(self.admin)
        self.assertEqual(self.download(), (IMPORT_COLUMNS, []))
        for params in ({}, {"business": [self.shop.slug, self.other.slug]}, {"business": self.inactive.slug},
                       {"business": self.shop.slug, "kind": ["import", "review"]},
                       {"business": self.shop.slug, "kind": "unknown"}):
            with self.subTest(params=params):
                self.assertIn(self.client.get(self.url, params).status_code, (400, 404))
        self.assertEqual(self.client.post(self.url, {"business": self.shop.slug}).status_code, 405)
