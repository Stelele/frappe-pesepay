"""The guest checkout endpoint only accepts payment references of known
doctypes; other apps extend the list through the `pesepay_reference_doctypes`
hook (radius_desk registers "Voucher Sale")."""

from unittest.mock import patch

import frappe
from frappe.tests import UnitTestCase

from pesepay.templates.pages import pesepay_checkout

ARGS = dict(
	gateway_name="Pesepay-None",
	amount="",
	currency="USD",
	email="",
	phone_number="0770000000",
	customer_name="Test",
	payment_method="EcoCash",
	reference_docname="X-1",
	title="Test",
)


class TestReferenceDoctypes(UnitTestCase):
	def test_builtin_invoice_doctypes_are_allowed(self):
		allowed = pesepay_checkout.allowed_reference_doctypes()
		self.assertIn("Sales Invoice", allowed)
		self.assertIn("POS Invoice", allowed)

	def test_hook_registered_doctype_passes_the_guard(self):
		real_get_hooks = frappe.get_hooks

		def fake_get_hooks(hook=None, *args, **kwargs):
			if hook == "pesepay_reference_doctypes":
				# A core doctype, so the test doesn't need radius_desk installed.
				return ["ToDo"]
			return real_get_hooks(hook, *args, **kwargs)

		with patch.object(frappe, "get_hooks", side_effect=fake_get_hooks):
			self.assertIn("ToDo", pesepay_checkout.allowed_reference_doctypes())
			# Past the guard, the empty amount is what stops it.
			with self.assertRaisesRegex(frappe.ValidationError, "payment amount"):
				pesepay_checkout.make_seamless_payment(reference_doctype="ToDo", **ARGS)

	def test_unregistered_doctype_is_rejected(self):
		with self.assertRaisesRegex(frappe.ValidationError, "does not support payment references"):
			pesepay_checkout.make_seamless_payment(reference_doctype="User", **ARGS)
