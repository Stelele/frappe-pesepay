"""InnBucks and Omari have no approval prompt on the customer's phone.

- InnBucks: Pesepay gives a short code the customer enters in *569# or the app.
- Omari: Omari texts a 6-digit code that must be posted to Pesepay's Omari
  charge endpoint; only that debits the wallet.

Docs: https://developers.pesepay.com/payment-methods/innbucks/ and
https://developers.pesepay.com/payment-methods/omari/
"""

import json
from unittest.mock import MagicMock, patch

import frappe
from frappe.tests import IntegrationTestCase, UnitTestCase

from pesepay.pesepay.doctype.pesepay_settings import pesepay_connector as pc
from pesepay.templates.pages import pesepay_checkout

SETTINGS_NAME = "Code Methods Test"
GATEWAY = f"Pesepay-{SETTINGS_NAME}"
CONNECTOR = "pesepay.pesepay.doctype.pesepay_settings.pesepay_connector.PesePayConnector"
# Test payments reference this user so their Integration Requests are easy to
# clean up (the guard tests assert none reference Administrator).
REFERENCE_USER = "Guest"
LIMITS = f"{CONNECTOR}.amount_limits"
# From GET v1/payment-methods/for-currency?currencyCode=USD on 2026-11-30.
LIVE_USD_LIMITS = {"PZW211": (0.01, 500.0), "PZW212": (1.0, 1000.0), "PZW216": (0.5, 500.0)}


class TestConnectorHelpers(UnitTestCase):
	def test_omari_numbers_are_sent_in_international_form(self):
		for raw in ("0771234567", "771234567", "+263 77 123 4567", "00263771234567", "263771234567"):
			with self.subTest(raw=raw):
				self.assertEqual(pc.to_msisdn(raw), "263771234567")

	def test_amount_limits_come_from_the_api(self):
		connector = pc.PesePayConnector("key", "a" * 32, use_sandbox=True)
		with patch.object(connector, "amount_limits", return_value=LIVE_USD_LIMITS):
			self.assertIn(
				"between USD 1.00 and 1000.00", pc.amount_limit_error(connector, "InnBucks", "USD", 0.5)
			)
			self.assertIsNone(pc.amount_limit_error(connector, "InnBucks", "USD", 1))
			self.assertIsNone(pc.amount_limit_error(connector, "Omari", "USD", 0.5))
			self.assertIn("and 500.00", pc.amount_limit_error(connector, "Omari", "USD", 501))
			# The docs say EcoCash USD starts at $1; the live API allows $0.01.
			self.assertIsNone(pc.amount_limit_error(connector, "EcoCash", "USD", 0.5))
			# Above $500 Pesepay collects EcoCash in parts instead of refusing.
			self.assertIsNone(pc.amount_limit_error(connector, "EcoCash", "USD", 1200))
			self.assertIn("at least USD 0.01", pc.amount_limit_error(connector, "EcoCash", "USD", 0.001))

	def test_amount_limits_read_and_cached(self):
		connector = pc.PesePayConnector("key", "a" * 32, use_sandbox=True)
		frappe.cache.delete_value(f"pesepay:limits:{connector._base_url}:USD")
		methods = [
			{"code": "PZW211", "minimumAmount": 0.01, "maximumAmount": 500.0},
			{"code": "PZW212", "minimumAmount": 1.0, "maximumAmount": 1000.0},
		]
		with patch.object(connector, "_get", return_value=methods) as get:
			first = connector.amount_limits("USD")
			second = connector.amount_limits("USD")
		self.assertEqual(first, {"PZW211": (0.01, 500.0), "PZW212": (1.0, 1000.0)})
		self.assertEqual(second, first)
		get.assert_called_once()
		frappe.cache.delete_value(f"pesepay:limits:{connector._base_url}:USD")

	def test_unreadable_limits_let_the_payment_through(self):
		connector = pc.PesePayConnector("key", "a" * 32, use_sandbox=True)
		frappe.cache.delete_value(f"pesepay:limits:{connector._base_url}:USD")
		with (
			patch.object(connector, "_get", side_effect=pc.PesePayException("down")) as get,
			patch.object(frappe, "log_error") as log_error,
		):
			self.assertEqual(connector.amount_limits("USD"), {})
			self.assertIsNone(pc.amount_limit_error(connector, "InnBucks", "USD", 0.5))
		# Logged once, and the failure is remembered instead of retried per payment.
		get.assert_called_once()
		log_error.assert_called_once()
		self.assertIn("down", log_error.call_args.args[0])
		frappe.cache.delete_value(f"pesepay:limits:{connector._base_url}:USD")

	def test_code_details_come_from_metadata(self):
		# Shapes from live make-payment replies (2026-11-30).
		innbucks = {"transactionMetadata": {"qrCode": "iVBORw0KGgo=", "code": "774080501"}}
		self.assertEqual(
			pc.code_method_details(innbucks),
			{"innbucks_code": "774080501", "innbucks_qr": "iVBORw0KGgo=", "otp_reference": None},
		)
		omari = {"transactionMetadata": {"otpReference": "LK1V"}}
		self.assertEqual(pc.code_method_details(omari)["otp_reference"], "LK1V")
		self.assertEqual(
			pc.code_method_details({}), {"innbucks_code": None, "innbucks_qr": None, "otp_reference": None}
		)

	def test_non_base64_qr_is_dropped(self):
		bad = {"transactionMetadata": {"code": "1", "qrCode": '"><script>alert(1)</script>'}}
		self.assertIsNone(pc.code_method_details(bad)["innbucks_qr"])

	def test_omari_payment_sends_the_international_number(self):
		connector = pc.PesePayConnector("key", "a" * 32, use_sandbox=True)
		with (
			patch.object(connector, "_encrypt", side_effect=lambda d: d),
			patch.object(connector, "_post", side_effect=lambda path, payload: payload),
			patch.object(connector, "_decrypt_response", side_effect=lambda d: d),
		):
			sent = connector.initiate_seamless_payment(
				method="Omari",
				currency="USD",
				amount=1,
				reason="t",
				merchant_ref="m",
				email="",
				phone="0771234567",
				customer_name="c",
				result_url="https://example.com/cb",
			)
		self.assertEqual(sent["payment_method_code"], "PZW216")
		self.assertEqual(sent["payment_method_required_fields"], {"customerPhoneNumber": "263771234567"})

	def test_omari_charge_posts_code_and_reference(self):
		connector = pc.PesePayConnector("key", "a" * 32, use_sandbox=False)
		response = MagicMock(status_code=400)
		response.json.return_value = {"transactionStatus": "DECLINED", "paymentProviderMessage": "Bad OTP"}
		with patch.object(pc, "get_request_session") as session:
			session.return_value.post.return_value = response
			result = connector.charge_omari_otp("REF-1", "123456")
		session.return_value.post.assert_called_once()
		_, kwargs = session.return_value.post.call_args
		self.assertEqual(session.return_value.post.call_args.args[0], pc.OMARI_CHARGE_URL)
		self.assertEqual(kwargs["json"], {"otp": "123456", "referenceNumber": "REF-1"})
		# A 4xx with a JSON body is Pesepay's answer, not a transport error.
		self.assertEqual(result["transactionStatus"], "DECLINED")

	def test_pesepay_error_message_is_kept(self):
		connector = pc.PesePayConnector("key", "a" * 32, use_sandbox=True)
		response = MagicMock(status_code=404)
		response.json.return_value = {"message": "Payment method record was not found for the given code"}
		with patch.object(pc, "get_request_session") as session:
			session.return_value.post.return_value = response
			with self.assertRaisesRegex(pc.PesePayException, "HTTP 404: Payment method record was not found"):
				connector._post("v2/payments/make-payment", {})

	def test_omari_charge_refused_in_sandbox(self):
		connector = pc.PesePayConnector("key", "a" * 32, use_sandbox=True)
		with self.assertRaisesRegex(pc.PesePayException, "sandbox"):
			connector.charge_omari_otp("REF-1", "123456")


def _settings():
	if not frappe.db.exists("Pesepay Settings", SETTINGS_NAME):
		frappe.get_doc(
			{
				"doctype": "Pesepay Settings",
				"gateway_name": SETTINGS_NAME,
				"integration_key": "code-methods-test-key",
				"encryption_key": "b" * 32,
				"use_sandbox": 1,
			}
		).insert(ignore_permissions=True)


def _pay(method, amount, reply):
	frappe.response.pop("message", None)
	# The Integration Request links to its reference document, so point it at
	# one that always exists instead of building an invoice.
	with (
		patch(f"{CONNECTOR}.initiate_seamless_payment", return_value=reply),
		patch(LIMITS, return_value=LIVE_USD_LIMITS),
		patch.object(pesepay_checkout, "allowed_reference_doctypes", return_value={"User"}),
	):
		pesepay_checkout.make_seamless_payment(
			gateway_name=GATEWAY,
			amount=str(amount),
			currency="USD",
			email="",
			phone_number="0771234567",
			customer_name="Test",
			payment_method=method,
			reference_doctype="User",
			reference_docname=REFERENCE_USER,
			title="Test",
		)
	return frappe.response.pop("message", None)


def _omari_request(**data):
	ir = frappe.get_doc(
		{
			"doctype": "Integration Request",
			"integration_request_service": "Pesepay",
			"status": "Queued",
			"data": json.dumps(
				{
					"payment_gateway": GATEWAY,
					"payment_method": "Omari",
					"reference_number": "REF-" + frappe.generate_hash(length=6),
					**data,
				}
			),
		}
	).insert(ignore_permissions=True)
	frappe.db.commit()
	return ir.name


class TestCodeMethodCheckout(IntegrationTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		_settings()
		frappe.db.commit()

	@classmethod
	def tearDownClass(cls):
		frappe.db.delete(
			"Integration Request",
			{"reference_doctype": "User", "reference_docname": REFERENCE_USER},
		)
		frappe.db.delete("Integration Request", {"data": ("like", f'%"payment_gateway": "{GATEWAY}"%')})
		frappe.db.commit()
		super().tearDownClass()

	def test_omari_asks_for_the_sms_code(self):
		reply = {
			"referenceNumber": "R1",
			"transactionStatus": "PENDING",
			"transactionMetadata": {"otpReference": "LK1V"},
		}
		msg = _pay("Omari", 1, reply)
		self.assertTrue(msg["success"])
		self.assertEqual(msg["next_step"], "otp")
		self.assertEqual(msg["otp_reference"], "LK1V")
		data = json.loads(frappe.db.get_value("Integration Request", msg["merchant_reference"], "data"))
		self.assertEqual(data["pesepay_response"]["referenceNumber"], "R1")

	def test_innbucks_returns_the_code_and_keeps_the_reply(self):
		reply = {
			"referenceNumber": "R2",
			"transactionStatus": "PENDING",
			"transactionMetadata": {"qrCode": "iVBORw0KGgo=", "code": "774080501"},
		}
		msg = _pay("InnBucks", 1, reply)
		self.assertEqual(msg["next_step"], "innbucks_code")
		self.assertEqual(msg["innbucks_code"], "774080501")
		self.assertEqual(msg["innbucks_qr"], "iVBORw0KGgo=")
		data = json.loads(frappe.db.get_value("Integration Request", msg["merchant_reference"], "data"))
		self.assertEqual(data["pesepay_response"], reply)

	def test_innbucks_below_minimum_never_reaches_pesepay(self):
		frappe.response.pop("message", None)
		with (
			patch(f"{CONNECTOR}.initiate_seamless_payment") as initiate,
			patch(LIMITS, return_value=LIVE_USD_LIMITS),
		):
			msg = pesepay_checkout.make_seamless_payment(
				gateway_name=GATEWAY,
				amount="0.5",
				currency="USD",
				email="",
				phone_number="0771234567",
				customer_name="Test",
				payment_method="InnBucks",
				reference_doctype="Sales Invoice",
				reference_docname="CODE-METHODS-MIN",
				title="Test",
			)
		initiate.assert_not_called()
		self.assertFalse(msg["success"])
		self.assertIn("USD 1.00", msg["error"])

	def test_ecocash_has_no_next_step(self):
		msg = _pay("EcoCash", 1, {"referenceNumber": "R3", "transactionStatus": "PENDING"})
		self.assertIsNone(msg["next_step"])
		data = json.loads(frappe.db.get_value("Integration Request", msg["merchant_reference"], "data"))
		self.assertNotIn("pesepay_response", data)

	def test_otp_is_charged_once(self):
		name = _omari_request()
		with patch(f"{CONNECTOR}.charge_omari_otp", return_value={"transactionStatus": "SUCCESS"}) as charge:
			first = pesepay_checkout.submit_omari_otp(name, "123456")
			second = pesepay_checkout.submit_omari_otp(name, "123456")
		self.assertEqual(first["status"], "SUCCESS")
		self.assertEqual(charge.call_count, 1)
		self.assertEqual(second["status"], "")
		self.assertIn("already submitted", second["message"])

	def test_mistyped_otp_can_be_retyped(self):
		name = _omari_request()
		with patch(f"{CONNECTOR}.charge_omari_otp") as charge:
			res = pesepay_checkout.submit_omari_otp(name, "12345")
		charge.assert_not_called()
		self.assertTrue(res["retry"])
		data = json.loads(frappe.db.get_value("Integration Request", name, "data"))
		self.assertNotIn("otp_submitted", data)

	def test_otp_refused_for_other_methods_and_finished_payments(self):
		innbucks = _omari_request(payment_method="InnBucks")
		done = _omari_request()
		frappe.db.set_value("Integration Request", done, "status", "Completed")
		frappe.db.commit()
		with patch(f"{CONNECTOR}.charge_omari_otp") as charge:
			for name in (innbucks, done, "PES-DOES-NOT-EXIST"):
				with self.subTest(name=name):
					res = pesepay_checkout.submit_omari_otp(name, "123456")
					self.assertEqual(res["status"], "")
					self.assertIn("no longer waiting", res["message"])
		charge.assert_not_called()

	def test_otp_can_be_resent_when_pesepay_is_unreachable(self):
		name = _omari_request()
		with patch(f"{CONNECTOR}.charge_omari_otp", side_effect=pc.PesePayException("timeout")):
			first = pesepay_checkout.submit_omari_otp(name, "123456")
		self.assertTrue(first["retry"])
		data = json.loads(frappe.db.get_value("Integration Request", name, "data"))
		self.assertNotIn("otp_submitted", data)
		with patch(f"{CONNECTOR}.charge_omari_otp", return_value={"transactionStatus": "SUCCESS"}) as charge:
			second = pesepay_checkout.submit_omari_otp(name, "123456")
		charge.assert_called_once()
		self.assertEqual(second["status"], "SUCCESS")

	def test_malformed_amount_is_refused_cleanly(self):
		frappe.response.pop("message", None)
		with patch(f"{CONNECTOR}.initiate_seamless_payment") as initiate:
			msg = pesepay_checkout.make_seamless_payment(
				gateway_name=GATEWAY,
				amount="abc",
				currency="USD",
				email="",
				phone_number="0771234567",
				customer_name="Test",
				payment_method="EcoCash",
				reference_doctype="Sales Invoice",
				reference_docname="CODE-METHODS-AMOUNT",
				title="Test",
			)
		initiate.assert_not_called()
		self.assertFalse(msg["success"])
		self.assertIn("Invalid payment amount", msg["error"])

	def test_declined_code_is_reported(self):
		name = _omari_request()
		reply = {"transactionStatus": "DECLINED", "paymentProviderMessage": "Invalid OTP"}
		with patch(f"{CONNECTOR}.charge_omari_otp", return_value=reply):
			res = pesepay_checkout.submit_omari_otp(name, "654321")
		self.assertEqual(res, {"status": "DECLINED", "message": "Invalid OTP"})
