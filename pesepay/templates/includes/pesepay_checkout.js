frappe.ready(function () {
	let $form = $("#pesepay-seamless-form");
	let $method = $("#payment-method");
	let $phoneFields = $("#phone-fields");
	let $cardFields = $("#card-fields");
	let $submitBtn = $("#submit-btn");
	let $error = $("#payment-error");
	let $processing = $("#payment-processing");
	let $processingMsg = $("#processing-message");

	let $innbucksStep = $("#innbucks-step");
	let $omariStep = $("#omari-step");
	let $omariOtp = $("#omari-otp");
	let $omariSubmit = $("#omari-submit");
	let $omariError = $("#omari-error");

	const CARD_METHODS = ["Visa", "MasterCard", "Zimswitch"];
	// Statuses that mean the payment will never be paid (mirror of
	// pesepay.overrides.invoice.TERMINAL_NOT_PAID_STATUSES).
	const TERMINAL_NOT_PAID_STATUSES = [
		"FAILED",
		"TERMINATED",
		"TIME_OUT",
		"CLOSED",
		"CLOSED_PERIOD_ELAPSED",
		"INSUFFICIENT_FUNDS",
		"CANCELLED",
		"ERROR",
		"DECLINED",
		"AUTHORIZATION_FAILED",
		"SERVICE_UNAVAILABLE",
		"REVERSED",
	];
	const MOBILE_METHODS = ["EcoCash", "InnBucks", "Omari", "PayGo"];

	$method.on("change", function () {
		let val = $(this).val();
		if (CARD_METHODS.indexOf(val) >= 0) {
			$phoneFields.hide();
			$cardFields.show();
			$cardFields.find("input").attr("required", true);
			$phoneFields.find("input").removeAttr("required");
		} else if (MOBILE_METHODS.indexOf(val) >= 0) {
			$cardFields.hide();
			$phoneFields.show();
			$cardFields.find("input").removeAttr("required");
			$phoneFields.find("input").attr("required", true);
		} else {
			$cardFields.hide();
			$phoneFields.show();
		}
	});

	$form.on("submit", function (e) {
		e.preventDefault();
		$error.hide();
		$submitBtn.prop("disabled", true).text("Processing...");

		const data = {};
		$form.serializeArray().forEach(function (f) {
			data[f.name] = f.value;
		});

		frappe.call({
			method: "pesepay.templates.pages.pesepay_checkout.make_seamless_payment",
			args: data,
			freeze: false,
			callback: function (r) {
				if (!r.message) {
					showError("Unexpected response from server.");
					return;
				}

				if (!r.message.success) {
					showError(r.message.error || "Payment failed. Please try again.");
					return;
				}

				if (r.message.is_paid) {
					window.location.href = "/payment-success";
					return;
				}

				if (r.message.redirect_url) {
					window.location.href = r.message.redirect_url;
					return;
				}

				if (r.message.next_step === "otp") {
					showOmariStep(r.message, data.gateway_name);
					return;
				}

				showProcessing(
					r.message.poll_url,
					data.payment_method,
					r.message.reference_number,
					data.gateway_name,
					r.message.innbucks_code,
					r.message.innbucks_qr
				);
			},
			error: function (err) {
				showError(err.status_message || "Payment request failed.");
			},
		});
	});

	function showError(msg) {
		$error.text(msg).show();
		$submitBtn.prop("disabled", false).text("Pay Now");
	}

	function showOmariStep(msg, gatewayName) {
		// Omari has no approval prompt: it texts a 6-digit code, and the money
		// only moves once that code is submitted.
		$form.hide();
		if (msg.otp_reference) {
			$("#omari-reference").text("(SMS reference " + msg.otp_reference + ")");
		}
		$omariStep.show();
		$omariOtp.trigger("focus");
		$omariStep.off("submit").on("submit", function (e) {
			e.preventDefault();
			const otp = String($omariOtp.val() || "").trim();
			if (!/^\d{6}$/.test(otp)) {
				$omariError.text("Enter the 6-digit code from the SMS.").show();
				return;
			}
			$omariError.hide();
			$omariSubmit.prop("disabled", true).text("Paying...");
			frappe.call({
				method: "pesepay.templates.pages.pesepay_checkout.submit_omari_otp",
				args: { merchant_reference: msg.merchant_reference, otp: otp },
				freeze: false,
				callback: function (r) {
					const res = r.message || {};
					if (res.status === "SUCCESS") {
						window.location.href = "/payment-success";
					} else if (res.retry) {
						$omariSubmit.prop("disabled", false).text("Pay");
						$omariError.text(res.message).show();
					} else if (TERMINAL_NOT_PAID_STATUSES.indexOf(res.status) >= 0) {
						$omariStep.hide();
						$form.show();
						showError(
							res.message || "The code was not accepted. Please start the payment again."
						);
					} else {
						$omariStep.hide();
						showProcessing(msg.poll_url, "Omari", msg.reference_number, gatewayName);
					}
				},
				error: function () {
					$omariStep.hide();
					showProcessing(msg.poll_url, "Omari", msg.reference_number, gatewayName);
				},
			});
		});
	}

	function showProcessing(pollUrl, method, reference, gatewayName, innbucksCode, innbucksQr) {
		$form.hide();
		$processing.show();

		if (method === "InnBucks") {
			if (innbucksCode) {
				$("#innbucks-code").text(innbucksCode);
				if (innbucksQr) {
					// Base64 PNG from Pesepay, validated server-side.
					$("#innbucks-qr")
						.attr("src", "data:image/png;base64," + innbucksQr)
						.show();
				}
				$innbucksStep.show();
				$processingMsg.text("Waiting for your InnBucks payment...");
			} else {
				$processingMsg.text("Open InnBucks (app or *569#) and approve the pending payment.");
			}
		} else if (method === "Omari") {
			$processingMsg.text("Confirming your Omari payment...");
		} else if (MOBILE_METHODS.indexOf(method) >= 0) {
			$processingMsg.text(
				"Please check your phone for a payment prompt and enter your PIN."
			);
		}

		if (!pollUrl) {
			$processingMsg.text("Waiting for payment confirmation... Reference: " + reference);
			return;
		}

		let attempts = 0;
		const maxAttempts = 24;

		function poll() {
			attempts++;
			frappe.call({
				method: "pesepay.pesepay.doctype.pesepay_settings.pesepay_settings.poll_payment_status",
				args: { poll_url: pollUrl, gateway_name: gatewayName },
				freeze: false,
				callback: function (r) {
					if (r.message && r.message.transactionStatus === "SUCCESS") {
						window.location.href = "/payment-success";
					} else if (
						r.message &&
						TERMINAL_NOT_PAID_STATUSES.indexOf(r.message.transactionStatus) >= 0
					) {
						$processing.hide();
						$innbucksStep.hide();
						$form.show();
						showError("Payment was declined. Please try another method.");
					} else if (attempts < maxAttempts) {
						setTimeout(poll, 5000);
					} else {
						$processing.hide();
						$innbucksStep.hide();
						$form.show();
						showError(
							"Payment is taking longer than expected. Please check your payment status later."
						);
					}
				},
				error: function () {
					if (attempts < maxAttempts) {
						setTimeout(poll, 5000);
					}
				},
			});
		}

		setTimeout(poll, 5000);
	}
});
