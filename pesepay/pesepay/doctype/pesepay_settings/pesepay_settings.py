import base64
import json
import time
import uuid

import frappe
from frappe import _
from frappe.integrations.utils import create_request_log
from frappe.model.document import Document
from frappe.utils import call_hook_method, cint, get_url
from payments.utils import create_payment_gateway


class PesepaySettings(Document):
	"""PesePay payment gateway settings — multi-instance, supports redirect + seamless flows."""

	def validate(self):
		self._validate_encryption_key()

	def on_update(self):
		gw = f"Pesepay-{self.gateway_name}"
		create_payment_gateway(gw, settings="Pesepay Settings", controller=self.gateway_name)
		call_hook_method("payment_gateway_enabled", gateway=gw)
		if not self.flags.ignore_mandatory:
			self._create_mode_of_payment()
			self._create_gateway_accounts()
			self._create_mode_of_payment_accounts()

	def get_payment_url(self, **kwargs):
		"""Return the checkout URL for the PesePay redirect flow.

		Does NOT call PesePay API here — that happens in the redirect page.
		"""
		self.validate_transaction_currency(kwargs.get("currency", "USD"))

		reference_doctype = kwargs.get("reference_doctype")
		reference_docname = kwargs.get("reference_docname")
		merchant_ref = f"PES-{int(time.time() * 1000)}-{uuid.uuid4().hex[:12].upper()}"

		# Idempotency: check for existing pending IR for same reference
		if reference_doctype and reference_docname:
			existing = frappe.db.get_value(
				"Integration Request",
				{
					"reference_doctype": reference_doctype,
					"reference_docname": reference_docname,
					"integration_request_service": "Pesepay",
					"status": ("in", ("", "Queued", "Authorized")),
				},
				"name",
			)
			if existing:
				return get_url(f"./pesepay_redirect?token={existing}")

		# Store ALL payment details in IR for the redirect page to consume
		ir_data = {
			"amount": kwargs.get("amount"),
			"title": kwargs.get("title"),
			"description": kwargs.get("description"),
			"reference_doctype": reference_doctype,
			"reference_docname": reference_docname,
			"payer_email": kwargs.get("payer_email"),
			"payer_name": kwargs.get("payer_name"),
			"order_id": kwargs.get("order_id"),
			"currency": kwargs.get("currency"),
			"payment_gateway": f"Pesepay-{self.gateway_name}",
			"redirect_to": kwargs.get("redirect_to"),
			"merchant_reference": merchant_ref,
		}

		ir = create_request_log(
			{k: v for k, v in ir_data.items() if v is not None},
			service_name="Pesepay",
			name=merchant_ref,
		)
		ir.db_set("status", "Queued")
		frappe.db.commit()

		return get_url(f"./pesepay_redirect?token={merchant_ref}")

	def validate_transaction_currency(self, currency):
		"""Check that *currency* is supported by this PesePay instance."""
		valid_currencies = set()
		if hasattr(self, "currency_map") and self.currency_map:
			for row in self.currency_map:
				valid_currencies.add(row.frappe_currency)
		# Fallback: accept USD and ZWL
		if not valid_currencies:
			valid_currencies = {"USD", "ZWL"}
		if currency not in valid_currencies:
			frappe.throw(
				_("Currency {0} is not supported by PesePay gateway '{1}'. Supported: {2}").format(
					currency, self.gateway_name, ", ".join(sorted(valid_currencies))
				)
			)

	def validate_minimum_transaction_amount(self, currency, amount):
		"""Placeholder — PesePay minimum amounts vary by method."""
		pass

	# ---- Payment Processing (called from redirect page / seamless page) ----

	def _get_connector(self):
		from pesepay.pesepay.doctype.pesepay_settings.pesepay_connector import PesePayConnector

		return PesePayConnector(
			integration_key=self.integration_key,
			encryption_key=self.get_password("encryption_key", raise_exception=False) or "",
			use_sandbox=cint(self.use_sandbox),
		)

	def _get_pesepay_currency(self, frappe_currency):
		"""Map Frappe currency code to PesePay currency code via the child table."""
		if hasattr(self, "currency_map") and self.currency_map:
			for row in self.currency_map:
				if row.frappe_currency == frappe_currency:
					return row.pesepay_currency
		# Default mapping
		if frappe_currency == "ZWL":
			return "ZiG"
		return frappe_currency

	def _validate_encryption_key(self):
		key = self.get_password("encryption_key", raise_exception=False)
		if not key:
			return
		key_bytes = len(key.encode("utf-8"))
		if key_bytes != 32:
			frappe.throw(
				_("Encryption key must produce exactly 32 UTF-8 bytes for AES-256 (got {0} bytes).").format(
					key_bytes
				)
			)

	def _create_mode_of_payment(self):
		"""Create Mode of Payment for this gateway if ERPNext is installed."""
		if "erpnext" not in frappe.get_installed_apps():
			return
		mop_name = f"Pesepay-{self.gateway_name}"
		if not frappe.db.exists("Mode of Payment", mop_name):
			try:
				frappe.get_doc(
					{
						"doctype": "Mode of Payment",
						"mode_of_payment": mop_name,
						"enabled": 1,
						"type": "Bank",
					}
				).insert(ignore_permissions=True)
			except Exception:
				frappe.log_error(frappe.get_traceback(), "Pesepay Mode of Payment creation failed")

	def _get_companies(self):
		"""All companies on the site."""
		return [row.name for row in frappe.get_all("Company", fields=["name"], order_by="name")]

	def _find_pesepay_account(self, gateway, company):
		"""The PesePay bank account name for *company*, or None."""
		return frappe.db.get_value(
			"Account",
			{"account_name": gateway, "company": company},
			"name",
		)

	def _create_gateway_accounts(self, company=None):
		"""Create a Payment Gateway Account for every company on the site.

		POS mode detection joins Mode of Payment Account -> Payment Gateway
		Account -> Payment Gateway, so every company that should accept PesePay
		needs its own Payment Gateway Account row. Without this, the Pay with
		PesePay button silently never renders in POS for those companies.

		Existence is checked per company. ERPNext's shared helper
		(`create_payment_gateway_account`) de-duplicates by gateway + currency
		only, so it silently skips every company after the first — which is how
		companies set up later end up without an account.

		Pass *company* to scope provisioning to a single company (used by the
		new-company hook).
		"""
		if "erpnext" not in frappe.get_installed_apps():
			return
		gateway = f"Pesepay-{self.gateway_name}"
		companies = [company] if company else self._get_companies()
		for company in companies:
			try:
				self._create_gateway_account(gateway, company)
			except Exception:
				frappe.log_error(
					frappe.get_traceback(),
					"Pesepay Payment Gateway Account creation failed",
				)

	def _create_gateway_account(self, gateway, company):
		"""Ensure a Payment Gateway Account exists for one gateway + company."""
		from erpnext.accounts.doctype.account.account import get_root_company
		from erpnext.setup.setup_wizard.operations.install_fixtures import create_bank_account

		bank_account = self._find_pesepay_account(gateway, company) or self._find_pesepay_account(
			_(gateway), company
		)

		if not bank_account:
			# Child companies must get new accounts via their root company
			# (ERPNext then syncs the account down to the child automatically).
			root = get_root_company(company)
			account_doc = create_bank_account(
				{"company_name": root[0] if root else company, "bank_account": gateway}
			)
			if not account_doc:
				frappe.msgprint(
					_("Payment Gateway Account not created for {0}, please create one manually.").format(
						frappe.bold(company)
					)
				)
				return
			if root:
				bank_account = self._find_pesepay_account(gateway, company) or self._find_pesepay_account(
					_(gateway), company
				)
			else:
				bank_account = account_doc.name

		if not bank_account:
			frappe.msgprint(
				_("Payment Gateway Account not created for {0}, please create one manually.").format(
					frappe.bold(company)
				)
			)
			return

		currency = frappe.db.get_value("Account", bank_account, "account_currency")
		if frappe.db.exists(
			"Payment Gateway Account",
			{"payment_gateway": gateway, "company": company, "currency": currency},
		):
			return

		frappe.get_doc(
			{
				"doctype": "Payment Gateway Account",
				"is_default": 1,
				"payment_gateway": gateway,
				"payment_account": bank_account,
				"currency": currency,
				"payment_channel": "Email",
				"company": company,
			}
		).insert(ignore_permissions=True, ignore_if_duplicate=True)

	def _create_mode_of_payment_accounts(self, company=None):
		"""Create a Mode of Payment Account row for every company that has a
		PesePay bank account, defaulting to that company's PesePay account.

		Without these rows the Mode of Payment can't be used in POS for the
		company, so this removes the manual per-company setup step.

		Pass *company* to scope provisioning to a single company (used by the
		new-company hook).
		"""
		if "erpnext" not in frappe.get_installed_apps():
			return
		gateway = f"Pesepay-{self.gateway_name}"
		if not frappe.db.exists("Mode of Payment", gateway):
			return

		mop = frappe.get_doc("Mode of Payment", gateway)
		existing = {row.company for row in mop.accounts}
		appended = False

		companies = [company] if company else self._get_companies()
		for company in companies:
			if company in existing:
				continue
			account = self._find_pesepay_account(gateway, company)
			if not account:
				continue
			mop.append(
				"accounts",
				{
					"company": company,
					"default_account": account,
				},
			)
			appended = True
		if appended:
			mop.save(ignore_permissions=True)


# ── MODULE-LEVEL FUNCTIONS (whitelisted / scheduler) ──────────────────


CALLBACK_PATH = "/api/method/pesepay.pesepay.doctype.pesepay_settings.pesepay_settings.callback"


def callback_url(gateway_name):
	"""The result URL Pesepay posts to. The gateway name is query-encoded:
	names with spaces (e.g. "Pesepay-Main Shop") otherwise make an invalid
	URL that Pesepay never calls."""
	from urllib.parse import urlencode

	return get_url(f"{CALLBACK_PATH}?{urlencode({'gateway': gateway_name})}")


@frappe.whitelist(allow_guest=True)  # nosemgrep: guest-whitelisted-method
def callback(**kwargs):
	"""Webhook endpoint for PesePay's result callback.

	URL format: /api/method/pesepay.pesepay.doctype.pesepay_settings.pesepay_settings.callback

	Pesepay posts the transaction result as **plain JSON** (unlike its API
	replies, the callback is not encrypted), once, when the transaction
	reaches a terminal status, with the application's integration key in the
	``Authorization`` header. The body is unsigned, so it is only a signal:
	the status acted on comes from an authenticated Check Payment Status call.
	https://developers.pesepay.com/webhooks/verifying-callbacks/
	"""
	gateway_name = kwargs.get("gateway") or frappe.request.args.get("gateway") or ""
	if not gateway_name:
		frappe.log_error("PesePay webhook received without gateway parameter", "PesePay Webhook")
		frappe.response["http_status_code"] = 400
		return "Missing 'gateway' parameter"

	if frappe.request.data:
		try:
			body = json.loads(frappe.request.data)
		except (json.JSONDecodeError, TypeError):
			body = {}
	else:
		body = kwargs

	try:
		outcome = handle_callback(
			gateway_name,
			body if isinstance(body, dict) else {},
			authorization=frappe.get_request_header("Authorization"),
			reference_number=kwargs.get("reference") or frappe.request.args.get("reference") or "",
		)
	except Exception:
		frappe.log_error(frappe.get_traceback(), "PesePay Webhook Error")
		outcome = "error"

	# Pesepay never retries a callback, so the status code changes nothing on
	# its side; only a forged post gets a 401.
	frappe.response["http_status_code"] = 401 if outcome == "unauthorized" else 200
	return "OK"


def handle_callback(gateway_name, body, authorization=None, reference_number=""):
	"""Process one result callback; returns a short outcome label (for tests
	and logs): unauthorized, no_reference, unknown_reference, done, pending,
	completed, failed, amount_mismatch."""
	import hmac

	from pesepay.pesepay.doctype.pesepay_settings.pesepay_connector import PesePayConnector

	gateway = frappe.get_doc("Payment Gateway", gateway_name)
	settings = frappe.get_doc(gateway.gateway_settings, gateway.gateway_controller)
	connector = PesePayConnector(
		integration_key=settings.integration_key,
		encryption_key=settings.get_password("encryption_key", raise_exception=False) or "",
		use_sandbox=cint(settings.use_sandbox),
	)

	# Pesepay sends our own integration key. It occasionally can't and sends
	# no header at all; that post is still confirmed below before anything
	# is settled, so only a *wrong* key is refused.
	if authorization and not hmac.compare_digest(
		authorization.strip().encode(), (settings.integration_key or "").encode()
	):
		frappe.log_error(
			f"PesePay webhook refused: Authorization header does not match gateway {gateway_name}",
			"PesePay Webhook",
		)
		return "unauthorized"

	# Older integrations described an encrypted envelope; accept it if sent.
	if body.get("payload"):
		body = connector._decrypt_response(body)

	ref = body.get("referenceNumber") or reference_number
	if not ref:
		frappe.log_error(
			f"PesePay webhook missing referenceNumber. Gateway: {gateway_name}", "PesePay Webhook"
		)
		return "no_reference"

	ir_name = _find_pending_request(ref)
	if not ir_name:
		# Not ours, or already settled by the poller. Never create anything
		# from a callback we didn't originate.
		if not frappe.db.exists(
			"Integration Request",
			{"integration_request_service": "Pesepay", "data": ("like", f"%{ref}%")},
		):
			frappe.log_error(f"PesePay webhook: no pending IR found for ref {ref}", "PesePay Webhook")
			return "unknown_reference"
		return "done"

	return settle_from_status(ir_name, settings, ref, connector.check_payment_status(ref))


def _find_pending_request(reference_number):
	"""The Queued/Authorized Pesepay Integration Request carrying *reference_number*."""
	for ir in frappe.get_all(
		"Integration Request",
		filters={
			"integration_request_service": "Pesepay",
			"status": ("in", ("Queued", "Authorized")),
			"data": ("like", f"%{reference_number}%"),
		},
		fields=["name", "data"],
	):
		try:
			ir_data = json.loads(ir.data) if isinstance(ir.data, str) else ir.data or {}
		except (json.JSONDecodeError, TypeError):
			continue
		if ir_data.get("reference_number") == reference_number:
			return ir.name
	return None


def _amount_mismatch(ir_data, settings, result):
	"""Why *result* doesn't pay for the order in *ir_data*, or None.

	``amountDetails.amount`` is the amount before Pesepay's fee (the fee is
	``transactionServiceFee``), so it should be at least what we asked for. It
	can be more, under an ADD_ON split. Skipped when we never stored an amount.
	"""
	details = result.get("amountDetails") or {}
	try:
		expected = float(ir_data.get("amount"))
	except (TypeError, ValueError):
		return None
	try:
		paid = float(details.get("amount"))
	except (TypeError, ValueError):
		return "Pesepay returned no amount"
	if paid + 0.005 < expected:
		return f"paid {paid:.2f}, expected {expected:.2f}"
	currency = ir_data.get("currency")
	paid_currency = details.get("currencyCode")
	if currency and paid_currency and paid_currency != settings._get_pesepay_currency(currency):
		return f"paid in {paid_currency}, expected {currency}"
	return None


def _not_paid_reason(result):
	"""Short reason for the Integration Request's error field, e.g.
	``INSUFFICIENT_FUNDS: <Pesepay's description>``."""
	status = result.get("transactionStatus") or ""
	description = str(result.get("transactionStatusDescription") or "").strip()
	return f"{status}: {description}" if description else status


def settle_from_status(ir_name, settings, reference_number, result):
	"""Apply a Check Payment Status *result* to the Integration Request, once.

	Shared by the callback and the poller so a payment settles the same way
	whichever finds it first. The IR row is locked so the two can't both
	settle it. Pesepay's reply is kept in ``output``, and the reason a payment
	wasn't paid in ``error``."""
	from pesepay.overrides.invoice import TERMINAL_NOT_PAID_STATUSES

	status = result.get("transactionStatus")
	if status != "SUCCESS" and status not in TERMINAL_NOT_PAID_STATUSES:
		return "pending"  # still in flight; the poller keeps checking

	row = frappe.db.get_value(
		"Integration Request", ir_name, ["status", "data"], as_dict=True, for_update=True
	)
	if not row or row.status not in ("Queued", "Authorized"):
		return "done"
	try:
		ir_data = json.loads(row.data) if isinstance(row.data, str) else row.data or {}
	except (json.JSONDecodeError, TypeError):
		ir_data = {}

	output = frappe.as_json(result)
	if status != "SUCCESS":
		frappe.db.set_value(
			"Integration Request",
			ir_name,
			{"status": "Failed", "output": output, "error": _not_paid_reason(result)},
			update_modified=True,
		)
		frappe.db.commit()  # nosemgrep: frappe-manual-commit -- release the row lock before replying
		return "failed"

	mismatch = _amount_mismatch(ir_data, settings, result)
	if mismatch:
		# Money may have moved, so this needs a person, not a retry.
		# radius_desk matches on the "Amount mismatch" prefix to alert operators.
		frappe.db.set_value(
			"Integration Request",
			ir_name,
			{"status": "Failed", "output": output, "error": f"Amount mismatch: {mismatch}"},
			update_modified=True,
		)
		frappe.db.commit()  # nosemgrep: frappe-manual-commit -- release the row lock before logging
		frappe.log_error(
			f"PesePay {reference_number} succeeded but {mismatch}; not fulfilled, reconcile manually.",
			"PesePay Amount Mismatch",
		)
		return "amount_mismatch"

	ir_data["reference_number"] = reference_number
	frappe.db.set_value(
		"Integration Request",
		ir_name,
		{"status": "Completed", "data": json.dumps(ir_data), "output": output},
		update_modified=True,
	)
	frappe.db.commit()  # nosemgrep: frappe-manual-commit -- the payment is recorded before fulfilment runs
	_process_payment_success(frappe.get_doc("Integration Request", ir_name), settings, reference_number)
	# Fulfilment may have done things a rollback can't undo (e.g. created a WiFi
	# voucher), so save it before the poller moves on: its next request may roll back.
	frappe.db.commit()  # nosemgrep: frappe-manual-commit -- one payment's fulfilment must not depend on the next
	return "completed"


def _process_payment_success(integration_request, settings, reference_number):
	"""Handle successful payment: update reference doc and create payment entry."""
	try:
		data = (
			json.loads(integration_request.data)
			if isinstance(integration_request.data, str)
			else integration_request.data or {}
		)
	except (json.JSONDecodeError, TypeError):
		data = {}

	reference_doctype = data.get("reference_doctype")
	reference_docname = data.get("reference_docname")

	if not reference_doctype or not reference_docname:
		return

	try:
		# Try on_payment_authorized first (works for web forms, custom doctypes)
		ref_doc = frappe.get_doc(reference_doctype, reference_docname)
		if hasattr(ref_doc, "on_payment_authorized"):
			try:
				ref_doc.run_method("on_payment_authorized", "Completed")
			except Exception:
				frappe.log_error(frappe.get_traceback(), "PesePay on_payment_authorized")

		# If ERPNext, try creating a Payment Entry for Payment Request
		if "erpnext" in frappe.get_installed_apps() and reference_doctype == "Payment Request":
			_create_payment_entry(ref_doc, data, reference_number)

	except Exception:
		frappe.log_error(frappe.get_traceback(), "PesePay Payment Processing Error")


def _create_payment_entry(payment_request, data, reference_number):
	"""Create a Payment Entry for a successful Payment Request."""
	if payment_request.status == "Paid":
		return  # Already handled

	try:
		payment_request.db_set("status", "Paid")
		payment_request.db_set("reference_no", reference_number)
		payment_request.db_set("reference_date", frappe.utils.nowdate())
		frappe.db.commit()
	except Exception:
		frappe.log_error(frappe.get_traceback(), "PesePay Payment Request update failed")


# Requests checked per scheduler run, and how many of those slots go to the
# newest requests. The rest go to whichever were checked longest ago.
POLL_BATCH = 10
POLL_NEWEST = 5


def _requests_to_poll(cutoff):
	"""Queued requests for this run. A customer who just paid is waiting, so the
	newest go first; the remaining slots rotate through the backlog (``modified``
	is bumped on every check) so old requests are never starved."""

	def queued(order_by, limit, exclude=()):
		filters = {
			"integration_request_service": "Pesepay",
			"status": "Queued",
			"creation": ("<", cutoff.strftime("%Y-%m-%d %H:%M:%S")),
			# Never sent to Pesepay (e.g. an unopened redirect link): nothing to check.
			"data": ("like", '%"reference_number"%'),
		}
		if exclude:
			filters["name"] = ("not in", exclude)
		return frappe.get_all(
			"Integration Request", filters=filters, fields=["name", "data"], order_by=order_by, limit=limit
		)

	newest = queued("creation desc", POLL_NEWEST)
	return newest + queued("modified asc", POLL_BATCH - len(newest), [ir.name for ir in newest])


def poll_pending_payments():
	"""Scheduler: poll PesePay for Integration Requests in 'Queued' > 60s.

	Called every minute via hooks.py scheduler_events.all.
	"""
	from datetime import timedelta

	from pesepay.pesepay.doctype.pesepay_settings.pesepay_connector import PesePayConnector

	try:
		cutoff = frappe.utils.now_datetime() - timedelta(seconds=60)
		pending = _requests_to_poll(cutoff)
	except Exception:
		frappe.log_error(frappe.get_traceback(), "PesePay Scheduler Query")
		return

	for ir in pending:
		try:
			# Before anything can skip or fail, so one bad request can't hold its slot.
			frappe.db.set_value(
				"Integration Request", ir.name, "modified", frappe.utils.now(), update_modified=False
			)
			frappe.db.commit()  # nosemgrep: frappe-manual-commit -- don't hold the row lock during the HTTP call
		except (frappe.QueryTimeoutError, frappe.QueryDeadlockError):
			frappe.db.rollback()  # another request is settling it right now
			continue

		try:
			ir_data = json.loads(ir.data) if isinstance(ir.data, str) else ir.data or {}
		except (json.JSONDecodeError, TypeError):
			continue

		reference_number = ir_data.get("reference_number")
		if not reference_number:
			continue

		gateway_name = ir_data.get("payment_gateway")
		if not gateway_name:
			continue

		current_status = frappe.db.get_value("Integration Request", ir.name, "status")
		if current_status != "Queued":
			continue

		try:
			gateway = frappe.get_doc("Payment Gateway", gateway_name)
			settings = frappe.get_doc(gateway.gateway_settings, gateway.gateway_controller)
		except Exception:
			continue

		connector = PesePayConnector(
			integration_key=settings.integration_key,
			encryption_key=settings.get_password("encryption_key", raise_exception=False) or "",
			use_sandbox=cint(settings.use_sandbox),
		)

		try:
			settle_from_status(
				ir.name, settings, reference_number, connector.check_payment_status(reference_number)
			)
		except Exception:
			frappe.log_error(frappe.get_traceback(), "PesePay Scheduler Poll")


@frappe.whitelist(allow_guest=True)  # nosemgrep: guest-whitelisted-method
def poll_payment_status(poll_url: str, gateway_name: str):
	"""Client-side polling endpoint for pending payments.

	Only allows polling to known PesePay API domains to prevent SSRF.
	"""
	from urllib.parse import urlparse

	from pesepay.pesepay.doctype.pesepay_settings.pesepay_connector import PesePayConnector

	url = (poll_url or "").strip()
	if not url:
		return {}

	parsed = urlparse(url)
	allowed_hosts = {"api.pesepay.com", "api.test.sandbox.pesepay.com"}
	if parsed.scheme and parsed.scheme not in ("http", "https"):
		frappe.response["http_status_code"] = 403
		return {}

	if parsed.netloc and not parsed.hostname:
		frappe.response["http_status_code"] = 403
		return {}

	if parsed.hostname and parsed.hostname not in allowed_hosts:
		frappe.response["http_status_code"] = 403
		return {}

	try:
		gateway = frappe.get_doc("Payment Gateway", gateway_name)
		settings = frappe.get_doc(gateway.gateway_settings, gateway.gateway_controller)

		connector = PesePayConnector(
			integration_key=settings.integration_key,
			encryption_key=settings.get_password("encryption_key", raise_exception=False) or "",
			use_sandbox=cint(settings.use_sandbox),
		)

		return connector.poll_payment(url)
	except Exception:
		frappe.log_error(frappe.get_traceback(), "PesePay Poll Payment")
		return {}


@frappe.whitelist()
def poll_payment_reference(reference_number: str, gateway_name: str):
	"""Client-side polling by PesePay reference number (used when no poll_url).

	Only resolves known PesePay payment gateways before hitting the API.
	"""
	if not reference_number:
		return {}
	if not _is_known_pesepay_gateway(gateway_name):
		frappe.response["http_status_code"] = 403
		return {}

	try:
		gateway = frappe.get_doc("Payment Gateway", gateway_name)
		settings = frappe.get_doc(gateway.gateway_settings, gateway.gateway_controller)

		from pesepay.pesepay.doctype.pesepay_settings.pesepay_connector import PesePayConnector

		connector = PesePayConnector(
			integration_key=settings.integration_key,
			encryption_key=settings.get_password("encryption_key", raise_exception=False) or "",
			use_sandbox=cint(settings.use_sandbox),
		)

		return connector.check_payment_status(reference_number)
	except Exception:
		frappe.log_error(frappe.get_traceback(), "PesePay Poll Reference")
		return {}


def _is_known_pesepay_gateway(gateway_name):
	if not gateway_name:
		return False
	settings = frappe.db.get_value("Payment Gateway", gateway_name, "gateway_settings")
	return settings == "Pesepay Settings"


def get_gateway_controller(doctype, docname, payment_gateway=None):
	"""Resolve PesePay Settings record from Payment Gateway registry.

	Used by checkout pages to get gateway credentials.
	"""
	if not payment_gateway:
		reference_doc = frappe.get_doc(doctype, docname)
		payment_gateway = reference_doc.payment_gateway
	controller = frappe.db.get_value("Payment Gateway", payment_gateway, "gateway_controller")
	if not controller:
		frappe.throw(_("Payment Gateway {0} not configured").format(payment_gateway))
	return controller
