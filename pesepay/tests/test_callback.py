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
		self.assertEqual(
			frappe.db.get_value("Integration Request", ir, "error"),
			"Amount mismatch: paid 1.00, expected 10.00",
		)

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

	def _ir(self, name):
		return frappe.db.get_value("Integration Request", name, ["status", "output", "error"], as_dict=True)

	def test_unpaid_response_and_reason_are_recorded(self):
		ir, ref = self._request()
		reply = {**_status(ref, "INSUFFICIENT_FUNDS"), "transactionStatusDescription": "Not enough money"}
		with patch(CHECK, return_value=reply):
			ps.handle_callback(GATEWAY, {"referenceNumber": ref}, authorization=KEY)
		row = self._ir(ir)
		self.assertEqual(row.status, "Failed")
		self.assertEqual(row.error, "INSUFFICIENT_FUNDS: Not enough money")
		self.assertEqual(json.loads(row.output), reply)

	def test_paid_response_is_recorded(self):
		ir, ref = self._request()
		with patch(CHECK, return_value=_status(ref)), patch(FULFIL):
			ps.handle_callback(GATEWAY, {"referenceNumber": ref}, authorization=KEY)
		row = self._ir(ir)
		self.assertEqual(json.loads(row.output), _status(ref))
		self.assertFalse(row.error)

	def test_mismatched_response_is_recorded(self):
		ir, ref = self._request(amount="10.00")
		with patch(CHECK, return_value=_status(ref, amount=1.0)):
			ps.handle_callback(GATEWAY, {"referenceNumber": ref}, authorization=KEY)
		self.assertEqual(json.loads(self._ir(ir).output)["amountDetails"]["amount"], 1.0)

	def _age(self, ir, creation, modified):
		frappe.db.set_value(
			"Integration Request", ir, {"creation": creation, "modified": modified}, update_modified=False
		)
		frappe.db.commit()

	def test_poller_rotates_through_the_backlog(self):
		"""Requests stuck in flight must not stop older ones from being checked."""
		refs = []
		for i in range(4):
			ir, ref = self._request()
			# Older than any leftover row, so these are the backlog's head.
			self._age(ir, f"2000-01-01 00:0{i}:00", f"2000-01-01 00:0{i}:00")
			refs.append(ref)
		self._age(self._request()[0], frappe.utils.add_to_date(None, seconds=-61), frappe.utils.now())
		checked = []

		def check(_self, ref):
			checked.append(ref)
			return _status(ref, "PENDING")

		with (
			patch(CHECK, autospec=True, side_effect=check),
			patch.object(ps, "POLL_BATCH", 3),
			patch.object(ps, "POLL_NEWEST", 1),
		):
			ps.poll_pending_payments()
			ps.poll_pending_payments()
		self.assertEqual([ref for ref in checked if ref in refs], refs)

	def test_poller_always_checks_the_newest(self):
		old, old_ref = self._request()
		self._age(old, "2000-01-01 00:00:00", "2000-01-01 00:00:00")
		new, new_ref = self._request()
		self._age(new, frappe.utils.add_to_date(None, seconds=-61), frappe.utils.now())
		with (
			patch(CHECK, side_effect=lambda ref: _status(ref, "PENDING")) as check,
			patch.object(ps, "POLL_BATCH", 2),
			patch.object(ps, "POLL_NEWEST", 1),
		):
			ps.poll_pending_payments()
		self.assertEqual([c.args[0] for c in check.call_args_list], [new_ref, old_ref])

	def test_fulfilment_survives_a_rollback_on_the_next_request(self):
		"""The poller rolls back when the next request is locked; that must not
		undo the payment it just fulfilled."""
		paid, _ = self._request()
		locked, _ = self._request()
		rows = [self._row(paid), self._row(locked)]
		real_set_value = frappe.db.set_value

		def set_value(doctype, name, *args, **kwargs):
			if name == locked:
				raise frappe.QueryTimeoutError
			return real_set_value(doctype, name, *args, **kwargs)

		def fulfil(request, *_args):
			real_set_value("Integration Request", request.name, "request_description", "fulfilled")

		with (
			patch.object(ps, "_requests_to_poll", return_value=rows),
			patch(CHECK, side_effect=lambda ref: _status(ref)),
			patch(FULFIL, side_effect=fulfil),
			patch.object(frappe.db, "set_value", side_effect=set_value),
		):
			ps.poll_pending_payments()
		self.assertEqual(frappe.db.get_value("Integration Request", paid, "request_description"), "fulfilled")

	def _row(self, ir):
		return frappe.db.get_value("Integration Request", ir, ["name", "data"], as_dict=True)

	def test_unsent_request_does_not_take_a_slot(self):
		ir, _ = self._request()
		frappe.db.set_value("Integration Request", ir, "data", json.dumps({"payment_gateway": GATEWAY}))
		self._age(ir, "1999-01-01 00:00:00", "1999-01-01 00:00:00")
		cutoff = frappe.utils.now_datetime()
		self.assertNotIn(ir, [r.name for r in ps._requests_to_poll(cutoff)])


class TestCallbackUrl(IntegrationTestCase):
	def test_gateway_name_is_query_encoded(self):
		# Pesepay never calls a result URL with a raw space in it (seen live).
		url = ps.callback_url("Pesepay-Main Shop & Co")
		self.assertTrue(url.endswith(f"{ps.CALLBACK_PATH}?gateway=Pesepay-Main+Shop+%26+Co"), url)
		self.assertNotIn(" ", url)
