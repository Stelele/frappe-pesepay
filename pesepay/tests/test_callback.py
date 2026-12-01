"""The result callback is plain JSON, carries our integration key in the
Authorization header, and is unsigned: the status acted on comes from Check
Payment Status. https://developers.pesepay.com/webhooks/verifying-callbacks/
"""

import json
from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase

from pesepay.pesepay.doctype.pesepay_settings import pesepay_settings as ps

SETTINGS_NAME = "Callback Test"
GATEWAY = f"Pesepay-{SETTINGS_NAME}"
KEY = "callback-test-key"
CONNECTOR = "pesepay.pesepay.doctype.pesepay_settings.pesepay_connector.PesePayConnector"
CHECK = f"{CONNECTOR}.check_payment_status"
FULFIL = "pesepay.pesepay.doctype.pesepay_settings.pesepay_settings._process_payment_success"


def _status(ref, status="SUCCESS", amount=10.0, currency="USD"):
	return {
		"referenceNumber": ref,
		"transactionStatus": status,
		"amountDetails": {
			"amount": amount,
			"currencyCode": currency,
			"transactionServiceFee": 0.3,
			"customerPayableAmount": amount + 0.3,
		},
	}


class TestResultCallback(IntegrationTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		if not frappe.db.exists("Pesepay Settings", SETTINGS_NAME):
			frappe.get_doc(
				{
					"doctype": "Pesepay Settings",
					"gateway_name": SETTINGS_NAME,
					"integration_key": KEY,
					"encryption_key": "c" * 32,
					"use_sandbox": 1,
				}
			).insert(ignore_permissions=True)
			frappe.db.commit()

	def _request(self, amount="10.00"):
		ref = "CB-" + frappe.generate_hash(length=8)
		ir = frappe.get_doc(
			{
				"doctype": "Integration Request",
				"integration_request_service": "Pesepay",
				"status": "Queued",
				"data": json.dumps(
					{
						"payment_gateway": GATEWAY,
						"reference_number": ref,
						"amount": amount,
						"currency": "USD",
					}
				),
			}
		).insert(ignore_permissions=True)
		frappe.db.commit()
		self.addCleanup(frappe.db.delete, "Integration Request", ir.name)
		return ir.name, ref

	def _status_of(self, ir_name):
		return frappe.db.get_value("Integration Request", ir_name, "status")

	def test_plain_json_callback_is_confirmed_then_settled(self):
		ir, ref = self._request()
		# The body claims success; settlement follows the status check.
		with patch(CHECK, return_value=_status(ref)) as check, patch(FULFIL) as fulfil:
			outcome = ps.handle_callback(GATEWAY, _status(ref), authorization=KEY)
		self.assertEqual(outcome, "completed")
		check.assert_called_once_with(ref)
		fulfil.assert_called_once()
		self.assertEqual(self._status_of(ir), "Completed")

	def test_wrong_authorization_is_refused_without_a_status_check(self):
		ir, ref = self._request()
		with patch(CHECK) as check, patch(FULFIL) as fulfil:
			outcome = ps.handle_callback(GATEWAY, _status(ref), authorization="not-our-key")
		self.assertEqual(outcome, "unauthorized")
		check.assert_not_called()
		fulfil.assert_not_called()
		self.assertEqual(self._status_of(ir), "Queued")

	def test_missing_authorization_still_settles_after_the_status_check(self):
		# Pesepay sometimes can't resolve the key and sends no header at all.
		ir, ref = self._request()
		with patch(CHECK, return_value=_status(ref)), patch(FULFIL):
			self.assertEqual(ps.handle_callback(GATEWAY, _status(ref)), "completed")
		self.assertEqual(self._status_of(ir), "Completed")

	def test_forged_success_is_ignored_when_pesepay_says_pending(self):
		ir, ref = self._request()
		with patch(CHECK, return_value=_status(ref, "PENDING")), patch(FULFIL) as fulfil:
			outcome = ps.handle_callback(GATEWAY, _status(ref), authorization=KEY)
		self.assertEqual(outcome, "pending")
		fulfil.assert_not_called()
		self.assertEqual(self._status_of(ir), "Queued")

	def test_terminal_unpaid_status_fails_the_request(self):
		ir, ref = self._request()
		with patch(CHECK, return_value=_status(ref, "CANCELLED")), patch(FULFIL) as fulfil:
			self.assertEqual(
				ps.handle_callback(GATEWAY, {"referenceNumber": ref}, authorization=KEY), "failed"
			)
		fulfil.assert_not_called()
		self.assertEqual(self._status_of(ir), "Failed")

	def test_short_payment_is_not_fulfilled(self):
		ir, ref = self._request(amount="10.00")
		with patch(CHECK, return_value=_status(ref, amount=1.0)), patch(FULFIL) as fulfil:
			outcome = ps.handle_callback(GATEWAY, {"referenceNumber": ref}, authorization=KEY)
		self.assertEqual(outcome, "amount_mismatch")
		fulfil.assert_not_called()
		self.assertEqual(self._status_of(ir), "Failed")
		self.assertIn("paid 1.00, expected 10.00", frappe.db.get_value("Integration Request", ir, "error"))

	def test_wrong_currency_is_not_fulfilled(self):
		_, ref = self._request()
		with patch(CHECK, return_value=_status(ref, currency="ZiG")), patch(FULFIL) as fulfil:
			outcome = ps.handle_callback(GATEWAY, {"referenceNumber": ref}, authorization=KEY)
		self.assertEqual(outcome, "amount_mismatch")
		fulfil.assert_not_called()

	def test_repeat_callback_settles_once(self):
		_, ref = self._request()
		with patch(CHECK, return_value=_status(ref)), patch(FULFIL) as fulfil:
			ps.handle_callback(GATEWAY, {"referenceNumber": ref}, authorization=KEY)
			self.assertEqual(ps.handle_callback(GATEWAY, {"referenceNumber": ref}, authorization=KEY), "done")
		fulfil.assert_called_once()

	def test_unknown_reference_creates_nothing(self):
		with patch(CHECK) as check:
			outcome = ps.handle_callback(GATEWAY, {"referenceNumber": "NOT-OURS-1"}, authorization=KEY)
		self.assertEqual(outcome, "unknown_reference")
		check.assert_not_called()

	def test_encrypted_envelope_is_still_accepted(self):
		_, ref = self._request()
		with (
			patch(f"{CONNECTOR}._decrypt_response", return_value={"referenceNumber": ref}),
			patch(CHECK, return_value=_status(ref)),
			patch(FULFIL),
		):
			self.assertEqual(ps.handle_callback(GATEWAY, {"payload": "x"}, authorization=KEY), "completed")

	def test_poller_settles_through_the_same_path(self):
		ir, ref = self._request(amount="10.00")
		frappe.db.set_value("Integration Request", ir, "creation", frappe.utils.add_to_date(None, minutes=-5))
		frappe.db.commit()
		with patch(CHECK, return_value=_status(ref, amount=1.0)), patch(FULFIL) as fulfil:
			ps.poll_pending_payments()
		fulfil.assert_not_called()
		self.assertEqual(self._status_of(ir), "Failed")


class TestCallbackUrl(IntegrationTestCase):
	def test_gateway_name_is_query_encoded(self):
		# Pesepay never calls a result URL with a raw space in it (seen live).
		url = ps.callback_url("Pesepay-Main Shop & Co")
		self.assertTrue(url.endswith(f"{ps.CALLBACK_PATH}?gateway=Pesepay-Main+Shop+%26+Co"), url)
		self.assertNotIn(" ", url)
