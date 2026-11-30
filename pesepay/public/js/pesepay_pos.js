frappe.provide("pesepay.pos");

(function () {
	const MOBILE_METHODS = ["EcoCash", "InnBucks", "Omari"];

	// Pesepay statuses that mean the payment is definitively NOT going to be
	// paid (mirror of pesepay.overrides.invoice.TERMINAL_NOT_PAID_STATUSES —
	// the server list is authoritative; if they ever drift the server still
	// marks the request dead and the next dialog open stops resuming it).
	// Everything else except SUCCESS is still in flight — keep polling.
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

	// Pesepay's minimum per method (USD). Mirrors AMOUNT_LIMITS in the
	// connector; the server re-checks.
	const METHOD_MINIMUMS = { InnBucks: 1, Omari: 0.5 };

	const METHOD_BY_MODE_NAME = {
		ecocash: "EcoCash",
		innbucks: "InnBucks",
		omari: "Omari",
	};

	const CACHE = {
		mode_map: null, // { mode_of_payment: payment_gateway }
	};

	const state = {
		active_dialog: null, // the frappe.ui.Dialog currently open, or null
	};

	// ---------------------------------------------------------------------
	// Mode-of-payment detection (PesePay-gated modes for this company)
	// ---------------------------------------------------------------------

	function fetch_mode_map(company) {
		if (CACHE.mode_map) return Promise.resolve(CACHE.mode_map);
		return frappe
			.call({
				method: "pesepay.overrides.invoice.get_pos_pesepay_mode_names",
				args: { company: company },
			})
			.then((r) => {
				CACHE.mode_map = {};
				(r.message || []).forEach((d) => {
					CACHE.mode_map[d.mode_of_payment] = d.payment_gateway;
				});
				return CACHE.mode_map;
			})
			.catch(() => {
				CACHE.mode_map = {};
				return CACHE.mode_map;
			});
	}

	function get_pesepay_row(frm, mode_map) {
		return (frm.doc.payments || []).find(
			(p) => mode_map[p.mode_of_payment] && flt(p.amount) > 0
		);
	}

	// ---------------------------------------------------------------------
	// State from the server (resume / confirm detection)
	// ---------------------------------------------------------------------

	function get_state(frm) {
		return frappe
			.call({
				method: "pesepay.overrides.invoice.get_pesepay_payment_state",
				args: { invoice_doctype: frm.doc.doctype, invoice_name: frm.doc.name },
			})
			.then((r) => r.message || {});
	}

	// ---------------------------------------------------------------------
	// Entry point: "Pay with Pesepay" button in the POS payment panel
	// ---------------------------------------------------------------------

	function mount_pay_button(frm) {
		if (!window.cur_pos || !cur_pos.payment) return;
		fetch_mode_map(frm.doc.company).then((mode_map) => {
			const has_pesepay_mode = (frm.doc.payments || []).some(
				(p) => mode_map[p.mode_of_payment]
			);
			if (!has_pesepay_mode) return;

			const container = $(cur_pos.payment.$component).find(".payment-container-left");
			if (!container.length) return;
			if (container.find(".pesepay-pay-button").length) return;

			const $wrap = $(
				`<div class="pesepay-pay-button-wrapper mt-2" style="display: none;">
					<button class="btn btn-primary btn-sm w-full pesepay-pay-button">
						${__("Pay with Pesepay")}
					</button>
				</div>`
			);
			$wrap.on("click", () => open_pesepay_dialog(frm));
			container.append($wrap);
			toggle_pesepay_button(frm);
		});
	}

	function toggle_pesepay_button(frm) {
		if (!window.cur_pos || !cur_pos.payment) return;

		const container = $(cur_pos.payment.$component).find(".payment-container-left");
		const $wrap = container.find(".pesepay-pay-button-wrapper");
		if (!$wrap.length) return;

		fetch_mode_map(frm.doc.company).then((mode_map) => {
			const has_amount = (frm.doc.payments || []).some(
				(p) => mode_map[p.mode_of_payment] && flt(p.amount) > 0
			);
			$wrap.toggle(has_amount);
		});
	}

	function open_pesepay_dialog(frm) {
		if (state.active_dialog) return; // already paying
		if (frm.doc.docstatus !== 0) return;

		fetch_mode_map(frm.doc.company).then((mode_map) => {
			let row = get_pesepay_row(frm, mode_map);
			if (!row) {
				// No amount entered on the PesePay row yet — fill the remaining
				// amount automatically, then open the dialog for it.
				const remaining = flt(frm.doc.grand_total) - flt(frm.doc.paid_amount);
				const any_row = (frm.doc.payments || []).find((p) => mode_map[p.mode_of_payment]);
				if (!any_row || remaining <= 0) {
					frappe.show_alert({
						message: __("Enter a Pesepay payment amount first."),
						indicator: "orange",
					});
					return;
				}
				frappe.model
					.set_value(any_row.doctype, any_row.name, "amount", remaining)
					.then(() => {
						open_pesepay_dialog(frm);
					});
				return;
			}

			get_state(frm)
				.then((st) => {
					if (state.active_dialog) return;

					// The server doc may not have the just-entered payment row yet;
					// trust the live client amount for display + initiation.
					st.amount = flt(row.amount);

					// The client already resolved the gateway for this mode; prefer it
					// over server state, which can be empty before the doc is saved.
					st.gateway = mode_map[row.mode_of_payment] || st.gateway;

					// Already confirmed -> let the normal submit happen, no dialog.
					if (st.confirmed_ir) return;

					if (st.pending_ir) {
						open_dialog(frm, st, { merchant_reference: st.pending_ir });
					} else {
						open_dialog(frm, st, {});
					}
				})
				.catch(() => {
					// Invoice not saved yet (no server state); drive from the live
					// client values so the cashier can still pay.
					open_dialog(
						frm,
						{
							amount: flt(row.amount),
							currency: frm.doc.currency,
							gateway: mode_map[row.mode_of_payment],
						},
						{}
					);
				});
		});
	}

	// ---------------------------------------------------------------------
	// Dialog
	// ---------------------------------------------------------------------

	function open_dialog(frm, st, resume) {
		const method = guess_method(frm, st);
		const dlg = new frappe.ui.Dialog({
			title: __("PesePay Mobile Money"),
			size: "small",
			fields: [
				{ fieldtype: "HTML", fieldname: "amount_html" },
				{
					fieldname: "payment_method",
					label: __("Payment Method"),
					fieldtype: "HTML",
				},
				{
					fieldname: "phone_number",
					label: __("Phone Number"),
					fieldtype: "Data",
					reqd: 1,
					onchange: () => update_pay_button(dlg),
				},
				{ fieldtype: "HTML", fieldname: "status_html" },
			],
			primary_action_label: resume.merchant_reference ? __("Continue") : __("Pay Now"),
			primary_action(values) {
				if (resume.merchant_reference) {
					resume_polling(frm, st, dlg, resume);
				} else {
					values.payment_method = dlg.pesepay_selected_method;
					pay_now(frm, st, dlg, values);
				}
			},
		});

		dlg.pesepay_resume = !!resume.merchant_reference;
		dlg.pesepay_selected_method = method;
		dlg.pesepay_amount = flt(st.amount);
		state.active_dialog = dlg;
		dlg.onhide = () => {
			state.active_dialog = null;
		};

		dlg.fields_dict.amount_html.$wrapper.html(
			`<div class="mb-2"><strong>${__("Amount")}:</strong> ${escape_html(
				format_currency(st.amount, st.currency)
			)}</div>`
		);

		render_method_buttons(dlg, method, (m) => {
			dlg.pesepay_selected_method = m;
			update_pay_button(dlg);
		});

		dlg.show();
		update_pay_button(dlg);
		return dlg;
	}

	function render_method_buttons(dlg, selected_method, on_select) {
		const $wrapper = dlg.fields_dict.payment_method.$wrapper;
		$wrapper.html(
			`<div class="mb-2"><label class="control-label">${__("Payment Method")}</label>
				<div class="pesepay-method-buttons d-flex">
					${MOBILE_METHODS.map(
						(m) =>
							`<button type="button" class="btn btn-sm flex-fill pesepay-method-btn ${
								m === selected_method ? "btn-primary" : "btn-default"
							}" data-method="${m}">${__(m)}</button>`
					).join("")}
				</div>
			</div>`
		);

		$wrapper.on("click", ".pesepay-method-btn", function () {
			const $btn = $(this);
			$wrapper
				.find(".pesepay-method-btn")
				.removeClass("btn-primary")
				.addClass("btn-default");
			$btn.removeClass("btn-default").addClass("btn-primary");
			on_select($btn.attr("data-method"));
		});
	}

	function update_pay_button(dlg) {
		const btn = dlg.get_primary_btn();
		if (!btn) return;
		if (dlg.pesepay_busy) return;
		if (dlg.pesepay_resume) {
			btn.prop("disabled", false);
			return;
		}
		const phone = (dlg.get_value("phone_number") || "").trim();
		const method = dlg.pesepay_selected_method;
		const minimum = METHOD_MINIMUMS[method] || 0;
		const below_minimum = dlg.pesepay_amount < minimum;
		if (below_minimum) {
			set_status(
				dlg,
				`<span class="text-danger">${escape_html(
					__("{0} payments start at {1}.", [method, format_currency(minimum, "USD")])
				)}</span>`
			);
		} else if (dlg.pesepay_min_warning) {
			set_status(dlg, "");
		}
		dlg.pesepay_min_warning = below_minimum;
		btn.prop("disabled", !(method && phone) || below_minimum);
	}

	function guess_method(frm, st) {
		const mode = [
			st.pay_method_name,
			...(frm.doc.payments || []).map((p) => p.mode_of_payment),
		]
			.filter(Boolean)
			.join(" ")
			.toLowerCase();
		for (const key in METHOD_BY_MODE_NAME) {
			if (mode.includes(key)) return METHOD_BY_MODE_NAME[key];
		}
		return MOBILE_METHODS[0];
	}

	function escape_html(value) {
		// `== null` is deliberate: covers both null and undefined in one check.
		return String(value == null ? "" : value).replace(
			/[&<>"']/g,
			(ch) =>
				({
					"&": "&amp;",
					"<": "&lt;",
					">": "&gt;",
					'"': "&quot;",
					"'": "&#39;",
				}[ch])
		);
	}

	function set_status(dlg, html) {
		dlg.fields_dict.status_html.$wrapper.html(
			`<div class="small text-muted mt-2">${html}</div>`
		);
	}

	function set_busy(dlg, busy, label) {
		const btn = dlg.get_primary_btn();
		if (!btn) return;
		dlg.pesepay_busy = busy;
		btn.html(label || (busy ? __("Processing...") : __("Pay Now")));
		btn.prop("disabled", busy);
		if (!busy) update_pay_button(dlg);
	}

	// ---------------------------------------------------------------------
	// Payment
	// ---------------------------------------------------------------------

	function pay_now(frm, st, dlg, values) {
		set_busy(dlg, true);
		set_status(dlg, __("Initiating payment..."));

		frm.dirty();
		frm.save()
			.then(() =>
				frappe.call({
					method: "pesepay.templates.pages.pesepay_checkout.make_seamless_payment",
					args: {
						gateway_name: st.gateway,
						amount: String(st.amount),
						currency: st.currency,
						email: "",
						phone_number: values.phone_number,
						customer_name: frm.doc.customer_name || "",
						payment_method: values.payment_method,
						reference_doctype: frm.doc.doctype,
						reference_docname: frm.doc.name,
						title: __("Payment for {0}", [frm.doc.name]),
					},
				})
			)
			.then((r) => {
				const msg = r.message || {};
				if (msg.success === false) {
					set_busy(dlg, false);
					set_status(
						dlg,
						`<span class="text-danger">${escape_html(
							msg.error || __("Payment could not be initiated.")
						)}</span>`
					);
					return;
				}
				if (msg.is_paid) {
					confirm_and_submit(frm, dlg, msg.merchant_reference);
					return;
				}
				if (msg.next_step === "otp") {
					ask_for_omari_code(frm, st, dlg, msg);
					return;
				}
				if (msg.next_step === "innbucks_code") {
					poll_payment(
						frm,
						st,
						dlg,
						msg,
						innbucks_instructions(msg.innbucks_code, msg.innbucks_qr)
					);
					return;
				}
				poll_payment(frm, st, dlg, msg);
			})
			.catch(() => {
				set_busy(dlg, false);
				set_status(
					dlg,
					`<span class="text-danger">${__(
						"Payment request failed. Please try again."
					)}</span>`
				);
			});
	}

	// ---------------------------------------------------------------------
	// Methods without a phone prompt
	// ---------------------------------------------------------------------

	function innbucks_instructions(code, qr) {
		if (!code) {
			return __(
				"Ask the customer to open InnBucks (app or *569#) and approve the pending payment."
			);
		}
		// qr is a base64 PNG from Pesepay (validated server-side as base64).
		const qr_html = qr
			? `<img src="data:image/png;base64,${qr}" alt="${__(
					"InnBucks QR code"
			  )}" style="width: 180px; height: 180px; margin: 4px auto; display: block;">
				<div>${__("or dial *569#, choose Pay, and enter:")}</div>`
			: `<div>${__("Dial *569# (or open the InnBucks app), choose Pay, and enter:")}</div>`;
		return `<div class="text-center">
				${qr ? `<div>${__("Ask the customer to scan this with the InnBucks app")}</div>` : ""}
				${qr_html}
				<div class="pesepay-innbucks-code" style="font-size: 2rem; font-weight: 700; letter-spacing: 0.15em; margin: 8px 0;">${escape_html(
					code
				)}</div>
			</div>`;
	}

	function ask_for_omari_code(frm, st, dlg, msg) {
		// Omari has no approval prompt: it texts the customer a 6-digit code,
		// and the money only moves once that code is submitted.
		set_busy(dlg, false, __("Submit Code"));
		set_status(
			dlg,
			`<div>${__(
				"Omari has sent a 6-digit code by SMS to the customer's phone. Enter it here:"
			)}${
				msg.otp_reference
					? ` <span class="text-muted">(${escape_html(
							__("SMS reference {0}", [msg.otp_reference])
					  )})</span>`
					: ""
			}</div>
			<input type="text" inputmode="numeric" maxlength="6" autocomplete="one-time-code"
				class="form-control mt-2 pesepay-omari-otp" placeholder="123456">
			<div class="text-muted mt-1">${__(
				"A wrong code cancels the payment, and you'll need to start again."
			)}</div>`
		);
		const $otp = dlg.fields_dict.status_html.$wrapper.find(".pesepay-omari-otp");
		$otp.trigger("focus");
		dlg.set_primary_action(__("Submit Code"), () => {
			const otp = String($otp.val() || "").trim();
			if (!/^\d{6}$/.test(otp)) {
				frappe.show_alert({ message: __("Enter the 6-digit code."), indicator: "orange" });
				return;
			}
			set_busy(dlg, true, __("Submitting..."));
			frappe
				.call({
					method: "pesepay.templates.pages.pesepay_checkout.submit_omari_otp",
					args: { merchant_reference: msg.merchant_reference, otp: otp },
				})
				.then((r) => {
					const res = r.message || {};
					if (res.status === "SUCCESS") {
						confirm_and_submit(frm, dlg, msg.merchant_reference);
					} else if (TERMINAL_NOT_PAID_STATUSES.includes(res.status)) {
						end_dead_payment(frm, st, dlg, msg.merchant_reference, res.message);
					} else if (res.retry) {
						set_busy(dlg, false, __("Submit Code"));
						frappe.show_alert({ message: res.message, indicator: "orange" });
					} else {
						poll_payment(frm, st, dlg, msg, escape_html(res.message || ""));
					}
				})
				.catch(() => poll_payment(frm, st, dlg, msg));
		});
	}

	function end_dead_payment(frm, st, dlg, ir_name, description) {
		// The customer cancelled/declined/timed out etc. Release the dead
		// request so the next attempt starts a fresh payment instead of
		// resuming one that will never complete.
		frappe
			.call({
				method: "pesepay.overrides.invoice.abandon_pesepay_payment",
				args: { ir_name: ir_name },
			})
			.catch(() =>
				frappe.show_alert({
					message: __("Could not reset the pending payment."),
					indicator: "orange",
				})
			);
		set_busy(dlg, false);
		reset_to_pay_now(frm, st, dlg);
		set_status(
			dlg,
			`<span class="text-danger">${escape_html(
				description || __("Payment was cancelled or declined. Press Pay Now to try again.")
			)}</span>`
		);
	}

	function resume_polling(frm, st, dlg, resume) {
		set_busy(dlg, true);
		poll_payment(frm, st, dlg, resume);
	}

	function reset_to_pay_now(frm, st, dlg) {
		// After a terminal 'not paid' result the dialog goes back to a fresh
		// payment: the primary button starts a new transaction instead of
		// resuming the dead one.
		dlg.pesepay_resume = false;
		dlg.set_primary_action(__("Pay Now"), (values) => {
			values.payment_method = dlg.pesepay_selected_method;
			pay_now(frm, st, dlg, values);
		});
		update_pay_button(dlg);
	}

	// ---------------------------------------------------------------------
	// Polling + finalize through ERPNext's own submit
	// ---------------------------------------------------------------------

	function poll_payment(frm, st, dlg, msg, waiting_html) {
		const ir_name = msg.merchant_reference || st.pending_ir || null;
		const poll_url = msg.poll_url || st.poll_url;
		const reference_number =
			msg.reference_number || (st.reference_number && !poll_url ? st.reference_number : "");
		const gateway = st.gateway;

		const max_attempts = 60;
		let attempts = 0;

		set_busy(dlg, true);
		set_status(
			dlg,
			waiting_html || __("Waiting for the customer to approve the payment on their phone...")
		);

		function tick() {
			attempts += 1;
			const has_poll_url = !!poll_url;
			const args = has_poll_url
				? { poll_url: poll_url, gateway_name: gateway }
				: { reference_number: reference_number, gateway_name: gateway };
			const method = has_poll_url
				? "pesepay.pesepay.doctype.pesepay_settings.pesepay_settings.poll_payment_status"
				: "pesepay.pesepay.doctype.pesepay_settings.pesepay_settings.poll_payment_reference";

			frappe
				.call({ method: method, args: args })
				.then((r) => {
					const res = r.message || {};
					const status = res.transactionStatus || "";
					if (status === "SUCCESS") {
						confirm_and_submit(frm, dlg, ir_name);
					} else if (TERMINAL_NOT_PAID_STATUSES.includes(status)) {
						end_dead_payment(frm, st, dlg, ir_name, res.transactionStatusDescription);
					} else if (attempts < max_attempts) {
						setTimeout(tick, 3000);
					} else {
						set_busy(dlg, false, __("Continue"));
						set_status(
							dlg,
							__(
								"Payment is taking longer than expected. Close this popup; it will finalize when PesePay confirms."
							)
						);
					}
				})
				.catch(() => {
					// A transient poll failure (network, session, server restart)
					// must not stop the polling loop; keep retrying until the
					// attempt budget is exhausted.
					if (attempts < max_attempts) {
						setTimeout(tick, 5000);
					} else {
						set_busy(dlg, false, __("Continue"));
						set_status(
							dlg,
							`<span class="text-danger">${__(
								"Payment status could not be checked. Please contact support if you were charged."
							)}</span>`
						);
					}
				});
		}

		setTimeout(tick, 3000);
	}

	function confirm_and_submit(frm, dlg, ir_name) {
		set_busy(dlg, true, __("Confirming..."));
		set_status(dlg, __("Confirming payment and submitting order..."));

		frappe
			.call({
				method: "pesepay.overrides.invoice.mark_pesepay_payment_confirmed",
				args: { ir_name: ir_name },
			})
			.then((r) => {
				const ok = r.message && r.message.ok;
				if (!ok) throw new Error(__("Payment confirmation failed."));

				// Hand the submit back to ERPNext's own POS flow.
				cur_pos.payment.events.submit_invoice();
				if (dlg) dlg.hide();
			})
			.catch(() => {
				set_busy(dlg, false);
				set_status(
					dlg,
					`<span class="text-danger">${__(
						"Payment confirmed but the order could not be submitted. Please submit it manually."
					)}</span>`
				);
			});
	}

	// ---------------------------------------------------------------------
	// Event wiring
	// ---------------------------------------------------------------------

	["Sales Invoice", "POS Invoice"].forEach((doctype) => {
		frappe.ui.form.on(doctype, "after_payment_render", (frm) => mount_pay_button(frm));
	});

	frappe.ui.form.on("Sales Invoice Payment", "amount", (frm) => toggle_pesepay_button(frm));
})();
