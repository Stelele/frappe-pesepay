import frappe
from frappe import _
from frappe.rate_limiter import rate_limit

from pesepay.pesepay.doctype.pesepay_settings.pesepay_settings import callback_url

no_cache = 1

# Doctypes this app itself creates checkouts for. Other installed apps add
# their own via the `pesepay_reference_doctypes` hook (e.g. radius_desk's
# "Voucher Sale"), so pesepay never has to know their doctype names.
ALLOWED_REFERENCE_DOCTYPES = ("Sales Invoice", "POS Invoice")


def allowed_reference_doctypes() -> set[str]:
	return set(ALLOWED_REFERENCE_DOCTYPES) | set(frappe.get_hooks("pesepay_reference_doctypes"))


# Methods with no approval prompt on the phone, and the step the customer takes
# instead (see make_seamless_payment's "next_step").
CODE_METHODS = {"Omari": "otp", "InnBucks": "innbucks_code"}

EXPECTED_KEYS = (
	"amount",
	"title",
	"description",
	"reference_doctype",
	"reference_docname",
	"payer_name",
	"payer_email",
	"currency",
	"payment_gateway",
)


def get_context(context):
	context.no_cache = 1
	for key in EXPECTED_KEYS:
		if key not in frappe.form_dict:
			frappe.redirect_to_message(
				title=_("Invalid Request"),
				message=_("Missing required payment parameter: {0}").format(key),
			)
			raise frappe.Redirect
		context[key] = frappe.form_dict[key]

	context.amount = frappe.utils.fmt_money(amount=context.amount, currency=context.currency)

	# Payment methods available
	context.payment_methods = [
		{"code": "EcoCash", "label": "EcoCash"},
		{"code": "InnBucks", "label": "InnBucks"},
		{"code": "Omari", "label": "Omari"},
		{"code": "Visa", "label": "Visa"},
		{"code": "MasterCard", "label": "MasterCard"},
		{"code": "Zimswitch", "label": "Zimswitch"},
	]


@frappe.whitelist(allow_guest=True)  # nosemgrep: guest-whitelisted-method
def make_seamless_payment(
	gateway_name: str,
	amount: str,
	currency: str,
	email: str,
	phone_number: str,
	customer_name: str,
	payment_method: str,
	reference_doctype: str,
	reference_docname: str,
	title: str,
	card_number: str | None = None,
	card_cvv: str | None = None,
	card_expiry: str | None = None,
	card_holder: str | None = None,
):
	"""Process a seamless (server-to-server) payment."""
	from payments.utils import get_payment_gateway_controller

	# The reference comes from a guest-accessible endpoint, so restrict it to
	# the doctypes this app actually creates checkouts for. Anything else
	# could be used to probe arbitrary documents.
	if reference_doctype not in allowed_reference_doctypes():
		frappe.throw(
			_("Pesepay checkout does not support payment references of type {0}.").format(reference_doctype)
		)

	if reference_doctype and reference_docname and not amount:
		try:
			ref_doc = frappe.get_doc(reference_doctype, reference_docname)
			if hasattr(ref_doc, "grand_total"):
				amount = str(ref_doc.grand_total)
			elif hasattr(ref_doc, "amount"):
				amount = str(ref_doc.amount)
		except frappe.DoesNotExistError:
			pass

	if not amount:
		frappe.throw(_("Could not determine the payment amount. Please go back and try the payment again."))

	from pesepay.pesepay.doctype.pesepay_settings.pesepay_connector import (
		PesePayConnector,
		amount_limit_error,
		code_method_details,
	)

	controller = get_payment_gateway_controller(gateway_name)
	settings = (
		controller
		if controller.doctype == "Pesepay Settings"
		else frappe.get_doc("Pesepay Settings", controller)
	)

	connector = PesePayConnector(
		integration_key=settings.integration_key,
		encryption_key=settings.get_password("encryption_key", raise_exception=False) or "",
		use_sandbox=int(settings.use_sandbox or 0),
	)

	pesepay_currency = settings._get_pesepay_currency(currency)
	try:
		amount_value = float(amount)
	except (TypeError, ValueError):
		return {"success": False, "error": _("Invalid payment amount.")}
	limit_error = amount_limit_error(connector, payment_method, pesepay_currency, amount_value)
	if limit_error:
		return {"success": False, "error": limit_error}

	# Build merchant reference
	import time
	import uuid

	merchant_ref = f"PES-{int(time.time() * 1000)}-{uuid.uuid4().hex[:12].upper()}"

	# Build result URL
	result_url = callback_url(gateway_name)

	card_details = None
	if payment_method in ("Visa", "MasterCard", "Zimswitch") and card_number:
		card_details = {
			"number": card_number,
			"cvv": card_cvv or "",
			"expiry": card_expiry or "",
			"holder": card_holder or "",
		}

	# Create Integration Request
	from frappe.integrations.utils import create_request_log

	ir_data = {
		"amount": amount,
		"title": title,
		"reference_doctype": reference_doctype,
		"reference_docname": reference_docname,
		"payer_email": email,
		"payer_name": customer_name,
		"currency": currency,
		"payment_gateway": gateway_name,
		"merchant_reference": merchant_ref,
		"payment_method": payment_method,
	}

	ir = create_request_log(
		{k: v for k, v in ir_data.items() if v is not None},
		service_name="Pesepay",
		name=merchant_ref,
	)
	ir.db_set("status", "Queued")
	frappe.db.commit()

	try:
		result = connector.initiate_seamless_payment(
			method=payment_method,
			currency=pesepay_currency,
			amount=amount_value,
			reason=title or "Payment",
			merchant_ref=merchant_ref,
			email=email,
			phone=phone_number or "",
			customer_name=customer_name or "",
			card_details=card_details,
			result_url=result_url,
		)

		# Store result
		ir_data["reference_number"] = result.get("referenceNumber")
		ir_data["poll_url"] = str(result.get("pollUrl") or "")
		if payment_method in CODE_METHODS:
			# Keep Pesepay's reply: the code fields aren't in Pesepay's docs,
			# so this is where to look if they ever change.
			ir_data["pesepay_response"] = result
		frappe.db.set_value(
			"Integration Request", ir.name, "data", frappe.as_json(ir_data), update_modified=True
		)
		frappe.db.commit()

		frappe.response["message"] = {
			"success": True,
			"is_paid": result.get("transactionStatus") == "SUCCESS",
			"reference_number": result.get("referenceNumber", ""),
			"merchant_reference": merchant_ref,
			"poll_url": str(result.get("pollUrl", "")) if result.get("pollUrl") else None,
			"redirect_url": str(result.get("redirectUrl", "")) if result.get("redirectUrl") else None,
			"status": result.get("transactionStatus", ""),
			# What the customer does next, for methods without a phone prompt:
			#   "otp"           Omari texted a 6-digit code; submit_omari_otp it.
			#   "innbucks_code" show innbucks_code (and the innbucks_qr image) to
			#                   enter in *569# or scan with the InnBucks app.
			"next_step": CODE_METHODS.get(payment_method),
			**(code_method_details(result) if payment_method in CODE_METHODS else {}),
		}
	except Exception as exc:
		frappe.log_error(frappe.get_traceback(), "PesePay Seamless Payment")
		frappe.db.set_value(
			"Integration Request",
			ir.name,
			{"status": "Failed", "error": f"Could not start the payment: {exc}"},
			update_modified=True,
		)
		frappe.db.commit()
		frappe.response["message"] = {
			"success": False,
			"error": _("Payment processing failed. Please try again."),
		}


@frappe.whitelist(allow_guest=True, methods=["POST"])  # nosemgrep: guest-whitelisted-method
@rate_limit(limit=10, seconds=10 * 60)
def submit_omari_otp(merchant_reference: str, otp: str):
	"""Post the 6-digit code Omari texted the customer; this is what debits
	the wallet. Returns ``{"status", "message"}`` with Pesepay's transaction
	status. Callers keep polling as usual afterwards.

	Guest-callable because the web checkout is; the merchant reference is an
	unguessable token, and each payment accepts one code: Pesepay ends the
	transaction on a wrong code, so a second submission would only fail."""
	otp = (otp or "").strip()
	if not (otp.isdigit() and len(otp) == 6):
		# Nothing was sent to Pesepay, so the customer can simply retype it.
		return {"status": "", "retry": 1, "message": _("Enter the 6-digit code from the Omari SMS.")}

	try:
		# Don't wait on a lock: a second tab or double-tap gets an answer now
		# instead of holding a worker.
		row = frappe.db.get_value(
			"Integration Request",
			merchant_reference,
			["status", "data", "integration_request_service"],
			as_dict=True,
			for_update=True,
			wait=False,
		)
	except (frappe.QueryTimeoutError, frappe.QueryDeadlockError):
		return {"status": "", "message": _("This payment is already being processed.")}

	if not row or row.integration_request_service != "Pesepay" or row.status != "Queued":
		return {"status": "", "message": _("This payment is no longer waiting for a code.")}
	data = frappe.parse_json(row.data) or {}
	if data.get("payment_method") != "Omari" or not data.get("reference_number"):
		return {"status": "", "message": _("This payment is no longer waiting for a code.")}
	if data.get("otp_submitted"):
		return {"status": "", "message": _("A code was already submitted for this payment.")}

	# Mark before calling Pesepay, and commit to release the row lock: the
	# charge can take seconds and must not hold the lock while it runs.
	data["otp_submitted"] = 1
	frappe.db.set_value("Integration Request", merchant_reference, "data", frappe.as_json(data))
	frappe.db.commit()  # nosemgrep: frappe-manual-commit -- lock the single OTP attempt before calling Omari

	from payments.utils import get_payment_gateway_controller

	from pesepay.pesepay.doctype.pesepay_settings.pesepay_connector import PesePayConnector, PesePayException

	controller = get_payment_gateway_controller(data.get("payment_gateway"))
	settings = (
		controller
		if controller.doctype == "Pesepay Settings"
		else frappe.get_doc("Pesepay Settings", controller)
	)
	connector = PesePayConnector(
		integration_key=settings.integration_key,
		encryption_key=settings.get_password("encryption_key", raise_exception=False) or "",
		use_sandbox=int(settings.use_sandbox or 0),
	)
	try:
		result = connector.charge_omari_otp(data["reference_number"], otp)
	except PesePayException:
		frappe.log_error(frappe.get_traceback(), "PesePay Omari OTP")
		# No answer from Pesepay, so the code may never have arrived: let the
		# customer send it again. Only a status from Pesepay locks it out (a
		# repeat after a lost reply just gets the same transaction's answer).
		data.pop("otp_submitted", None)
		frappe.db.set_value("Integration Request", merchant_reference, "data", frappe.as_json(data))
		frappe.db.commit()  # nosemgrep: frappe-manual-commit -- reopen OTP entry before replying
		return {"status": "", "retry": 1, "message": _("Could not reach Omari. Please enter the code again.")}

	return {
		"status": result.get("transactionStatus") or "",
		"message": result.get("paymentProviderMessage") or result.get("transactionStatusDescription") or "",
	}
