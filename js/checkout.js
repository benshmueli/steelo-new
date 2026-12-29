/* ============================================================
   Checkout Flow  (2 steps: Details → Order Summary → Tranzila)
   ============================================================ */

function generateOrderId() {
  const now  = new Date();
  const date = now.toISOString().slice(0, 10).replace(/-/g, '');
  const time = String(now.getHours()).padStart(2, '0') + String(now.getMinutes()).padStart(2, '0');
  const rand = String(Math.floor(Math.random() * 900) + 100);
  return `STL-${date}-${time}${rand}`;
}

/* ── Delivery method + fee ───────────────────────────────────────────────────
   The live prices arrive as window.STEELO_DELIVERY_FEES, appended to data.js by
   the server from the same map price_order charges from. The literal below is
   only the fallback for a data.js served straight off disk. */
const DELIVERY_FEE = {
  'dining table': 300, 'coffee table': 100, 'living room table': 100,
  'side table': 70, 'nesting tables': 70, 'stool': 50,
};
function deliveryFees() {
  const live = window.STEELO_DELIVERY_FEES;
  return (live && typeof live === 'object') ? live : DELIVERY_FEE;
}
/* A product's own amount wins over its category's. 0 is free delivery for that
   product, so the test is for a number, not for truthiness. */
function itemDeliveryFee(item) {
  const own = item && item.delivery_fee;
  if (own !== undefined && own !== null && own !== '' && !isNaN(own)) return Number(own);
  return deliveryFees()[((item && item.category) || '').toLowerCase()] || 0;
}
function getDeliveryMethod() {
  const el = document.getElementById('co-delivery-method');
  return el && el.value ? el.value : 'ship';
}
/* What home delivery costs for this cart, whichever method is picked — quoted
   on the delivery button and in the cart drawer, ahead of the summary. */
function shippingFee() {
  return cart.reduce((s, i) => s + itemDeliveryFee(i) * i.quantity, 0);
}
function deliveryFee() {
  if (getDeliveryMethod() === 'pickup') return 0;
  return shippingFee();
}
/* The price on the delivery button itself, so it is known while the address is
   being typed instead of first appearing on the summary. */
function renderShipFee() {
  const el = document.getElementById('cdt-ship-fee');
  if (!el) return;
  const fee = shippingFee();
  el.textContent = ' · ' + (fee ? fmtPlain(fee) : 'חינם');
}
function selectDelivery(method) {
  const hidden = document.getElementById('co-delivery-method');
  if (hidden) hidden.value = method;
  document.querySelectorAll('.cdt-btn').forEach(b => b.classList.toggle('active', b.dataset.method === method));
  const isPickup = method === 'pickup';
  const ship   = document.getElementById('checkout-ship-fields');
  const pickup = document.getElementById('checkout-pickup-card');
  if (ship)   ship.style.display   = isPickup ? 'none' : '';
  if (pickup) pickup.style.display = isPickup ? '' : 'none';
  // Postal code is optional: couriers deliver on street and city, and a field
  // most people have to look up is one more reason to stop.
  ['co-city', 'co-street', 'co-house'].forEach(id => {
    const inp = document.getElementById(id);
    if (inp) isPickup ? inp.removeAttribute('required') : inp.setAttribute('required', '');
  });
}

/* Browsers autofill the street field with the whole line ("הרצל 12"), and
   people used to a single field type it that way too. When the house number
   is still empty, move a trailing number out of the street into it. */
(function splitStreetNumber() {
  const street = document.getElementById('co-street');
  const house  = document.getElementById('co-house');
  if (!street || !house) return;
  const split = () => {
    if (house.value.trim()) return;
    const m = street.value.trim().match(/^(.*\D)\s+(\d+\s*[א-ת]?)$/);
    if (!m) return;
    street.value = m[1].replace(/[\s,]+$/, '');
    house.value  = m[2].replace(/\s+/g, '');
  };
  street.addEventListener('blur', split);
  street.addEventListener('change', split);
})();

/* ── Coupon ───────────────────────────────────────────────────
   One coupon per order: `appliedCoupon` is a single object, so a second code
   replaces the first rather than adding to it. Everything here is display only
   — /payment/init re-validates the code and recomputes the total from scratch,
   and its answer is the one that gets charged. */
let appliedCoupon = null;   // { code, discount, free_shipping }

const COUPON_PENDING_KEY = 'steelo_coupon';

/* A code can arrive as ?coupon=CODE — how a personal coupon gets handed out:
   send someone a link and they never have to type anything. Stashed rather than
   applied on the spot, because there is nothing to discount until checkout. */
(function captureCouponFromUrl() {
  try {
    const code = new URLSearchParams(location.search).get('coupon');
    if (code) sessionStorage.setItem(COUPON_PENDING_KEY, code.trim().toUpperCase());
  } catch (e) {}
})();

/* A coupon the owner set to apply without a code — STEELO_AUTO_COUPON, from
   data.js. Taking it off in the summary keeps it off for the rest of the visit,
   instead of it coming back every time the summary is rebuilt. */
let autoCouponRemoved = false;
function autoCoupon() {
  const a = window.STEELO_AUTO_COUPON;
  return (a && a.code && !autoCouponRemoved) ? a : null;
}

/* What the summary is going to apply, for the cart drawer to announce: a code
   already on the order, else one from a ?coupon= link, else the automatic one. */
function upcomingCoupon() {
  let code = appliedCoupon ? appliedCoupon.code : '';
  if (!code) { try { code = sessionStorage.getItem(COUPON_PENDING_KEY) || ''; } catch (e) {} }
  const auto = autoCoupon();
  if (!code) return auto;
  return (auto && auto.code === code) ? auto : { code, label: '' };
}

function couponPayload(code) {
  return {
    coupon_code:     code,
    delivery_method: getDeliveryMethod(),
    email:           (document.getElementById('co-email') || {}).value || '',
    phone:           (document.getElementById('co-phone') || {}).value || '',
    items:           cart.map(i => ({ id: i.id, qty: i.quantity })),
  };
}

function showCouponError(msg) {
  const el = document.getElementById('coupon-error');
  if (!el) return;
  el.textContent = msg || '';
  el.style.display = msg ? 'block' : 'none';
}

function renderCoupon() {
  const form = document.getElementById('coupon-form');
  const chip = document.getElementById('coupon-chip');
  const toggle = document.getElementById('coupon-toggle');
  if (!form || !chip || !toggle) return;
  if (appliedCoupon) {
    form.style.display   = 'none';
    toggle.style.display = 'none';
    chip.style.display   = 'flex';
    document.getElementById('coupon-chip-code').textContent = '✓ ' + appliedCoupon.code;
    // displayDiscount, so the chip and the summary row never disagree — for a
    // sale-replacing coupon the two figures differ.
    document.getElementById('coupon-chip-amount').innerHTML =
      appliedCoupon.free_shipping ? 'משלוח חינם' : '−' + fmt(appliedCoupon.displayDiscount - appliedCoupon.pairDiscount);
  } else {
    chip.style.display   = 'none';
    toggle.style.display = '';
  }
}

async function applyCoupon(code, opts) {
  code = (code || '').trim().toUpperCase();
  if (!code) return false;
  const btn = document.getElementById('coupon-apply');
  if (btn) { btn.disabled = true; btn.textContent = '…'; }
  showCouponError('');
  try {
    const res  = await fetch('/coupon/validate', {
      method:  'POST',
      headers: { 'Content-Type': 'application/json' },
      body:    JSON.stringify(couponPayload(code)),
    });
    const data = await res.json();
    if (!data.ok) {
      // If the code that just failed is the one already on the order, it has to
      // come off — a coupon that stopped being valid must not keep discounting
      // the summary.
      if (appliedCoupon && appliedCoupon.code === code) {
        appliedCoupon = null;
        renderCoupon();
        buildOrderSummary();
      }
      // A code that arrived in a URL and turned out to be dead should not greet
      // the customer with an error they can do nothing about.
      if (!(opts && opts.silent)) showCouponError(data.error || 'קוד קופון לא קיים');
      return false;
    }
    appliedCoupon = {
      code:          data.code,
      discount:      data.discount,
      free_shipping: data.free_shipping,
      // The share of `discount` that is the pair deal. Non-zero only for a coupon
      // that combines with it, and then the summary shows the two on two rows.
      pairDiscount:  data.pair_discount || 0,
      // What the summary renders. Differs from `discount` only for a coupon
      // that replaces a sale rather than stacking with it: the rows in
      // listPriceIds are then priced at the ticket price, so a 25% code shows
      // a 25% reduction instead of a smaller number off an already-cut price.
      displaySubtotal: data.display_subtotal,
      displayDiscount: data.display_discount,
      listPriceIds:    data.list_price_ids || [],
      // Set only for a coupon limited to certain products or a category. Shown
      // under the discount row so a partly-eligible cart doesn't look like the
      // coupon shortchanged them.
      scopeNote:       data.scope_note || '',
    };
    renderCoupon();
    buildOrderSummary();
    return true;
  } catch (e) {
    if (!(opts && opts.silent)) showCouponError('לא הצלחנו לבדוק את הקוד. נסו שוב.');
    return false;
  } finally {
    if (btn) { btn.disabled = false; btn.textContent = 'החל'; }
  }
}

function removeCoupon() {
  const auto = autoCoupon();
  if (auto && appliedCoupon && appliedCoupon.code === auto.code) autoCouponRemoved = true;
  appliedCoupon = null;
  try { sessionStorage.removeItem(COUPON_PENDING_KEY); } catch (e) {}
  const input = document.getElementById('coupon-input');
  if (input) input.value = '';
  showCouponError('');
  renderCoupon();
  buildOrderSummary();
}

/* ── Open / Close ─────────────────────────────────────────── */
/* Event IDs for the two Meta checkout events. Each is minted here and shared
   with its CAPI twin so Meta collapses the pair into one event.

   They deliberately fire at different moments, and their twins are sent from
   different places. InitiateCheckout goes out the instant the modal opens, its
   twin from the /meta/event beacon — that pairing is what keeps the counts 1:1
   even when the customer abandons. AddPaymentInfo fires on the click through to
   payment, its twin from /payment/init, where a real order exists and the
   customer's details can be hashed into it. */
let metaCheckoutEventId = '';
let metaPaymentEventId  = '';

function openCheckout() {
  if (!cart || cart.length === 0) return;
  showCouponError('');
  renderCoupon();
  renderShipFee();
  showCheckoutStep(1);
  document.getElementById('checkout-modal').style.display = 'flex';
  document.body.style.overflow = 'hidden';
  if (typeof stlTrackInitiateCheckout === 'function') {
    metaCheckoutEventId = stlEventId('ic');
    stlTrackInitiateCheckout(cart, deliveryFee(), metaCheckoutEventId);
  }
  if (typeof stlTrack === 'function') stlTrack('details');
}

function closeCheckout() {
  document.getElementById('checkout-modal').style.display = 'none';
  document.body.style.overflow = '';
  document.getElementById('checkout-step1').style.display = 'block';
  document.getElementById('checkout-step2').style.display = 'none';
  document.getElementById('checkout-step3').style.display = 'none';
  document.getElementById('checkout-confirmation').style.display = 'none';
  document.getElementById('checkout-form').reset();
  const err = document.getElementById('checkout-error');
  if (err) err.style.display = 'none';
}

/* ── Step indicator ───────────────────────────────────────── */
function showCheckoutStep(n) {
  [1, 2, 3].forEach(i => {
    const el = document.getElementById(`checkout-step${i}`);
    if (el) el.style.display = i === n ? 'block' : 'none';
  });
  document.getElementById('checkout-confirmation').style.display = 'none';
  document.querySelectorAll('.checkout-step-dot').forEach((dot, i) => {
    dot.classList.toggle('active', i + 1 <= n);
  });
  document.getElementById('checkout-modal-body').scrollTop = 0;
}

/* ── What comes off the items ─────────────────────────────────
   The applied coupon's figures from the server, or — with no coupon — the pair
   deal, which cart.js prices the same way the server does. `pair` is the part of
   `discount` the deal accounts for: all of it without a coupon, some of it with
   a coupon that combines, none with one that took the deal's place. `subtotal`
   and `discount` are what the summary shows; `charge` pairs with the cart's sale
   prices for the total sent to /payment/init. */
function orderDiscount() {
  const items = cart.reduce((s, i) => s + i.price * i.quantity, 0);
  if (appliedCoupon && appliedCoupon.free_shipping) {
    return { subtotal: items, discount: 0, pair: 0, charge: 0, label: '' };
  }
  if (appliedCoupon) {
    return { subtotal: appliedCoupon.displaySubtotal, discount: appliedCoupon.displayDiscount,
             pair: appliedCoupon.pairDiscount, charge: appliedCoupon.discount, label: `הנחה (${appliedCoupon.code})` };
  }
  const pair = pairDiscount(cart);
  return { subtotal: items, discount: pair, pair, charge: pair, label: '' };
}

/* ── Order summary (step 2) ───────────────────────────────── */
function buildOrderSummary() {
  const el = document.getElementById('checkout-order-items');
  el.innerHTML = '';

  // A non-stacking coupon replaces the sale, so the rows it covers are priced
  // at the ticket price. cart.js already keeps `originalPrice` on every item.
  const listIds  = (appliedCoupon && appliedCoupon.listPriceIds) || [];
  const rowPrice = item => (listIds.includes(item.id) ? item.originalPrice : item.price);
  const replacesSale = listIds.length > 0;

  cart.forEach(item => {
    const row = document.createElement('div');
    row.style.cssText = 'display:flex;justify-content:space-between;align-items:baseline;padding:0.6rem 0;border-bottom:1px solid var(--sand-300);gap:1rem;';
    row.innerHTML = `
      <div>
        <span style="font-family:Cormorant,Georgia,serif;font-weight:300;font-size:1.15rem;color:var(--ink);">${item.name}</span>
        <span style="font-family:Montserrat;font-size:0.7rem;letter-spacing:0.15em;text-transform:uppercase;color:var(--ink-400);margin-left:0.5rem;">×${item.quantity}</span>
      </div>
      <span style="font-family:Cormorant,Georgia,serif;font-weight:300;font-size:1.1rem;color:var(--ink);white-space:nowrap;">${fmt(rowPrice(item) * item.quantity)}</span>`;
    el.appendChild(row);
  });

  const isPickup = getDeliveryMethod() === 'pickup';
  const freeShip = !!(appliedCoupon && appliedCoupon.free_shipping);
  const fee      = freeShip ? 0 : deliveryFee();
  // The server's figures win whenever a coupon is applied — it is the only side
  // that knows the stacking rule, and the total shown has to be the total
  // charged. Falls back to the cart's own arithmetic when there is no coupon.
  const { subtotal: itemsTotal, discount, pair, label } = orderDiscount();

  const sumRow = (label, value, cls) => {
    const row = document.createElement('div');
    row.className = 'checkout-sum-row' + (cls ? ' ' + cls : '');
    row.innerHTML = `<span>${label}</span><span>${value}</span>`;
    el.appendChild(row);
  };

  // A subtotal line only earns its place once there is something between it and
  // the total; without a discount the item rows already add up to the total.
  const notes = [];
  if (discount) {
    sumRow('ביניים', fmt(itemsTotal));
    if (pair)            sumRow('מבצע זוג', '−' + fmt(pair), 'is-discount');
    if (discount > pair) sumRow(label, '−' + fmt(discount - pair), 'is-discount');
    if (pair) {
      // Without this a shopper expecting 20% off both tables reads the smaller
      // figure as a mistake — the same reason the second_item coupon says it.
      notes.push(`${pairDeal().percent}% הנחה על כל פריט שני (הזול מבין כל זוג)`);
    }
    if (appliedCoupon) {
      // Explains why these rows are dearer than the sale prices on the product
      // page — the coupon took the sale's place rather than adding to it.
      if (appliedCoupon.scopeNote) notes.push(appliedCoupon.scopeNote);
      if (replacesSale)            notes.push('ללא כפל מבצעים');
    }
  }
  // The drawer showed the pair saving; a coupon that beat it has taken its place,
  // and saying so stops the saving looking like it went missing.
  if (appliedCoupon && !pair && pairDiscount(cart) > 0) notes.push('הקופון מחליף את מבצע הזוג (ללא כפל מבצעים)');
  notes.forEach(text => {
    const note = document.createElement('p');
    note.className = 'coupon-stack-note';
    note.textContent = text;
    el.appendChild(note);
  });
  if (isPickup)      sumRow('איסוף עצמי', 'חינם');
  else if (freeShip) sumRow('משלוח', 'חינם', 'is-discount');
  else               sumRow('משלוח', fmt(fee));

  document.getElementById('checkout-order-total').innerHTML =
    fmt(Math.max(itemsTotal - discount, 0) + fee);
}

/* ── Abandoned-cart lead ──────────────────────────────────────
   Sent the moment the details step is completed. That is the only point where
   we know who this shopper is *and* still have their cart: /payment/init fires
   too late, so until now anyone who left on the summary step was recorded
   nowhere and could never be won back.

   Fire-and-forget in every sense — it must not delay the summary screen, and a
   failure here must never surface in checkout. */
function sendLead() {
  try {
    // Respects the analytics opt-out, so the owner's own test runs stay out of
    // the leads sheet just as they stay out of the funnel numbers.
    if (typeof stlLeadAllowed === 'function' && !stlLeadAllowed()) return;

    const f       = document.getElementById('checkout-form');
    const val     = id => (f[id] ? f[id].value.trim() : '');
    const checked = id => { const el = document.getElementById(id); return !!(el && el.checked); };

    let src = { source: '', campaign: '' };
    try {
      if (typeof stlSource === 'function') src = stlSource() || src;
      else src = JSON.parse(sessionStorage.getItem('steelo_src')) || src;
    } catch (e) {}

    fetch('/lead', {
      method:    'POST',
      keepalive: true,
      headers:   { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        name:        val('co-name'),
        email:       val('co-email'),
        phone:       val('co-phone'),
        city:        val('co-city'),
        optin_email: checked('co-optin-email'),
        optin_wa:    checked('co-optin-wa'),
        website:     val('co-website'),          // honeypot, must stay empty
        coupon_code: appliedCoupon ? appliedCoupon.code : '',
        source:      src.source   || '',
        campaign:    src.campaign || '',
        items: cart.map(i => ({ id: i.id, name: i.name, qty: i.quantity, price: i.price })),
      }),
    }).catch(() => {});
  } catch (e) { /* a lead is never worth breaking checkout for */ }
}

/* ── Step 1 → Step 2 (details → summary) ─────────────────── */
document.getElementById('checkout-next-btn').addEventListener('click', () => {
  const step1Fields = document.querySelectorAll('#checkout-step1 [required]');
  let valid = true;
  step1Fields.forEach(f => {
    f.style.borderColor = '';
    if (!f.value.trim()) { f.style.borderColor = '#c0392b'; valid = false; }
  });
  if (!valid) return;
  buildOrderSummary();
  showCheckoutStep(2);
  if (typeof stlTrack === 'function') stlTrack('summary');
  sendLead();

  // A coupon's discount is an absolute figure computed for one particular cart,
  // so it has to be re-checked every time this summary is built — the customer
  // may have changed the cart or the delivery method since applying it. This is
  // also where a code from ?coupon=… first applies itself, now that there is a
  // cart and a customer for the server to validate against — or, with none
  // pending, the coupon the owner set to apply automatically.
  let pending = appliedCoupon ? appliedCoupon.code : '';
  if (!pending) {
    try { pending = sessionStorage.getItem(COUPON_PENDING_KEY) || ''; } catch (e) {}
  }
  const auto = autoCoupon();
  if (pending) {
    // A pending code that no longer holds falls back to the automatic one, so
    // the shopper still gets the sale everyone else is seeing.
    applyCoupon(pending, { silent: true }).then(ok => {
      if (!ok && auto && auto.code !== pending) applyCoupon(auto.code, { silent: true });
    });
  } else if (auto) {
    applyCoupon(auto.code, { silent: true });
  }
});

/* ── Coupon controls ──────────────────────────────────────── */
document.getElementById('coupon-toggle').addEventListener('click', () => {
  const form  = document.getElementById('coupon-form');
  const open  = form.style.display !== 'none';
  form.style.display = open ? 'none' : 'flex';
  if (!open) document.getElementById('coupon-input').focus();
});
document.getElementById('coupon-apply').addEventListener('click', () => {
  applyCoupon(document.getElementById('coupon-input').value);
});
document.getElementById('coupon-input').addEventListener('keydown', e => {
  // Enter inside a form would submit it; this field is a lookup, not a submit.
  if (e.key === 'Enter') { e.preventDefault(); applyCoupon(e.target.value); }
});
document.getElementById('coupon-remove').addEventListener('click', removeCoupon);

/* ── Step 2 back → Step 1 ─────────────────────────────────── */
document.getElementById('checkout-back-btn').addEventListener('click', () => {
  showCheckoutStep(1);
});

/* ── Step 2 → Tranzila (proceed to payment) ──────────────── */
document.getElementById('checkout-to-payment-btn').addEventListener('click', async () => {
  showCheckoutStep(3); // show spinner

  const errEl = document.getElementById('checkout-error');
  const backBtn = document.getElementById('checkout-payment-back-btn');
  if (errEl) errEl.style.display = 'none';
  if (backBtn) backBtn.style.display = 'none';

  const f       = document.getElementById('checkout-form');
  const orderId = generateOrderId();
  const now     = new Date();
  const dateStr = now.toLocaleString('he-IL', { timeZone: 'Asia/Jerusalem', hour12: false });
  const method    = getDeliveryMethod();
  const freeShip  = !!(appliedCoupon && appliedCoupon.free_shipping);
  const fee       = freeShip ? 0 : deliveryFee();
  // `charge`, not `discount`: this pairs with the cart's sale prices, where the
  // summary pairs the displayed discount with the displayed subtotal. Both land
  // on the same total, and the server recomputes it regardless.
  const discount  = orderDiscount().charge;
  const itemsTotal = cart.reduce((s, i) => s + i.price * i.quantity, 0);
  const total     = Math.max(itemsTotal - discount, 0) + fee;
  const val = id => (f[id] ? f[id].value.trim() : '');
  const checked = id => { const el = document.getElementById(id); return !!(el && el.checked); };

  // Fired here, before the request, so its id can ride along and the CAPI twin
  // sent from /payment/init carries the same one.
  if (typeof stlTrackAddPaymentInfo === 'function') {
    metaPaymentEventId = stlEventId('api');
    stlTrackAddPaymentInfo(cart, total, metaPaymentEventId);
  }

  const payload = {
    order_id:    orderId,
    date:        dateStr,
    name:        f['co-name'].value.trim(),
    email:       f['co-email'].value.trim(),
    phone:       f['co-phone'].value.trim(),
    delivery_method: method,
    delivery_fee:    fee,
    // One "street number" string, as the Address column and the courier expect.
    address:     [val('co-street'), val('co-house')].filter(Boolean).join(' '),
    floor:       val('co-floor'),
    apartment:   val('co-apartment'),
    city:        val('co-city'),
    postal_code: val('co-postal'),
    country:     val('co-country'),
    notes:       f['co-notes'].value.trim(),
    optin_email: checked('co-optin-email'),
    optin_wa:    checked('co-optin-wa'),
    website:     f['co-website'].value.trim(),
    items:       cart.map(i => ({ id: i.id, name: i.name, category: i.category, qty: i.quantity, price: i.price })),
    coupon_code: appliedCoupon ? appliedCoupon.code : '',
    total,
  };

  // Meta match signals. The server cannot read these cookies itself — they are
  // first-party to this page — and without them its Purchase event has only
  // hashed PII to match on.
  if (typeof stlFbCookies === 'function') {
    const fb = stlFbCookies();
    payload.meta_fbp = fb.fbp;
    payload.meta_fbc = fb.fbc;
    payload.meta_event_id = metaCheckoutEventId;
    payload.meta_api_event_id = metaPaymentEventId;
  }

  // Lets the server record the last two funnel stages against the same person
  // who did the browsing. Those two are recorded server-side so they survive ad
  // blockers — but only the browser knows which visitor this is.
  if (typeof stlVisitorId === 'function') {
    payload.visitor_id = stlVisitorId();
    try {
      payload.visitor_source = JSON.parse(sessionStorage.getItem('steelo_src')).source;
    } catch (e) {}
  }

  try {
    const res  = await fetch('/payment/init', {
      method:  'POST',
      headers: { 'Content-Type': 'application/json' },
      body:    JSON.stringify(payload),
    });
    const data = await res.json();

    // The coupon passed in the summary but not on the server — paused since, or
    // someone else just took the last use of a limited run. Drop it and send the
    // customer back to a summary showing the real total, rather than charging a
    // number they never agreed to.
    if (data.coupon_removed) {
      appliedCoupon = null;
      try { sessionStorage.removeItem(COUPON_PENDING_KEY); } catch (e) {}
      renderCoupon();
      buildOrderSummary();
      showCheckoutStep(2);
      showCouponError(data.error || 'הקופון אינו תקף עוד');
      return;
    }
    if (!data.ok) throw new Error(data.error || t('pay_init_fail'));

    // Stash what the Purchase event will need, using the server's total rather
    // than the cart's — only the server knows the delivery fee. Read back and
    // deleted after Tranzila redirects to /?payment=success, which is what
    // stops a refresh of that page counting a second purchase.
    if (typeof stlSavePendingPurchase === 'function') {
      stlSavePendingPurchase({
        order_id: orderId,
        value:    data.total,
        currency: 'ILS',
        contents: cart.map(i => ({ id: i.id, quantity: i.quantity, item_price: i.price })),
      });
    }

    // Embed Tranzila's payment form in-page (enables Apple Pay / Google Pay).
    // The cart is in-memory only, so it clears naturally when Tranzila redirects
    // the top window back to /?payment=… on completion; leaving via the Back
    // button keeps the cart intact.
    const wrap    = document.getElementById('checkout-iframe-wrap');
    const spinner = document.getElementById('checkout-spinner');
    wrap.innerHTML = '';
    const iframe = document.createElement('iframe');
    iframe.name  = 'stl-tranzila-frame';
    iframe.title = 'תשלום מאובטח';
    iframe.setAttribute('allow', 'payment');
    iframe.setAttribute('allowpaymentrequest', 'true'); // legacy Safari fallback
    iframe.style.cssText = 'width:100%;min-height:640px;border:0;display:block;background:var(--sand-100);';
    wrap.appendChild(iframe);

    // POST the fields in rather than putting them in the iframe URL: Tranzila
    // require POST for json_purchase_data (the itemized-invoice product list),
    // because a browser can re-decode a query string and change the encoding on
    // the way — which is what left תיאור מוצר blank on every invoice.
    // The iframe has to be in the DOM with its name set before we submit.
    if (data.iframe_fields) {
      const form = document.createElement('form');
      form.method = 'POST';
      form.action = data.iframe_action;
      form.target = iframe.name;
      form.acceptCharset = 'UTF-8';
      form.style.display = 'none';
      Object.entries(data.iframe_fields).forEach(([k, v]) => {
        const input = document.createElement('input');
        input.type  = 'hidden';
        input.name  = k;
        input.value = v;
        form.appendChild(input);
      });
      document.body.appendChild(form);
      form.submit();
      form.remove();
    } else {
      iframe.src = data.iframe_url; // older server response
    }
    if (spinner) spinner.style.display = 'none';
    wrap.style.display = 'block';
    if (backBtn) backBtn.style.display = '';
  } catch (err) {
    showCheckoutStep(2);
    const errEl2 = document.getElementById('checkout-pay-error');
    if (errEl2) {
      errEl2.textContent = err.message || t('pay_conn_fail');
      errEl2.style.display = 'block';
    }
  }
});

/* ── Step 3 back ──────────────────────────────────────────── */
document.getElementById('checkout-payment-back-btn').addEventListener('click', () => {
  showCheckoutStep(2);
});

/* ── Close / overlay ──────────────────────────────────────── */
document.getElementById('checkout-close').addEventListener('click', closeCheckout);
document.getElementById('checkout-modal').addEventListener('click', e => {
  if (e.target === document.getElementById('checkout-modal')) closeCheckout();
});
document.getElementById('checkout-done-btn').addEventListener('click', closeCheckout);

/* ── Delivery method toggle (Ship / Pickup) ───────────────── */
document.querySelectorAll('.cdt-btn').forEach(b =>
  b.addEventListener('click', () => selectDelivery(b.dataset.method))
);
