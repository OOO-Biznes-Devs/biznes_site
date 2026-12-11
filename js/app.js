/* ===== Налаштування магазину ===== */
const CONFIG = {
  currency: '₴',
  freeDeliveryFrom: 2000,
  // Оптові знижки: від N шт у кошику — знижка
  tiers: [{ qty: 4, off: 0.05 }, { qty: 8, off: 0.10 }],
  // Серверна функція, що пересилає замовлення в Telegram (api/order.js).
  // Порожньо — замовлення лише зберігається в браузері (для перегляду без сервера).
  orderEndpoint: '/api/order',
};

/* ===== Утиліти ===== */
const $ = (s, el = document) => el.querySelector(s);
const $$ = (s, el = document) => [...el.querySelectorAll(s)];
const fmt = n => `${Math.round(n).toLocaleString('uk-UA')} ${CONFIG.currency}`;
const byId = Object.fromEntries(PRODUCTS.map(p => [p.id, p]));
const plural = (n, a, b, c) => { const m10 = n % 10, m100 = n % 100; return m10 === 1 && m100 !== 11 ? a : m10 >= 2 && m10 <= 4 && (m100 < 10 || m100 >= 20) ? b : c; };
const spools = n => `${n} ${plural(n, 'котушка', 'котушки', 'котушок')}`;

let gid = 0;
function spoolSVG(color) {
  const id = `g${++gid}`;
  let fill, defs = '';
  if (color === 'rainbow') {
    defs = `<linearGradient id="${id}" x1="0" y1="0" x2="1" y2="1">${['#ff3b3b', '#ffb020', '#f5e050', '#30c060', '#2a8bf0', '#8b4fd6']
      .map((c, i, a) => `<stop offset="${i / (a.length - 1)}" stop-color="${c}"/>`).join('')}</linearGradient>`;
    fill = `url(#${id})`;
  } else if (Array.isArray(color)) {
    defs = `<linearGradient id="${id}" x1="0" y1="0" x2="1" y2="1">${color
      .map((c, i, a) => `<stop offset="${i / (a.length - 1)}" stop-color="${c}"/>`).join('')}</linearGradient>`;
    fill = `url(#${id})`;
  } else fill = color;
  return `<svg viewBox="0 0 120 120" aria-hidden="true">
    <defs>${defs}<radialGradient id="${id}s" cx=".35" cy=".3" r=".8"><stop offset="0" stop-color="#fff" stop-opacity=".45"/><stop offset=".6" stop-color="#fff" stop-opacity="0"/></radialGradient></defs>
    <circle cx="60" cy="60" r="56" fill="#2b2f36"/>
    <circle cx="60" cy="60" r="52" fill="${fill}"/>
    ${[46, 40, 34].map(r => `<circle cx="60" cy="60" r="${r}" fill="none" stroke="#000" stroke-opacity=".12" stroke-width="1"/>`).join('')}
    <circle cx="60" cy="60" r="52" fill="url(#${id}s)"/>
    <circle cx="60" cy="60" r="26" fill="#2b2f36"/>
    <circle cx="60" cy="60" r="22" fill="#e8ebef"/>
    ${[0, 72, 144, 216, 288].map(a => `<circle cx="${60 + 15 * Math.cos(a * Math.PI / 180)}" cy="${60 + 15 * Math.sin(a * Math.PI / 180)}" r="3.2" fill="#2b2f36"/>`).join('')}
    <circle cx="60" cy="60" r="7" fill="#2b2f36"/>
  </svg>`;
}

/* ===== Кошик ===== */
const Cart = {
  items: JSON.parse(localStorage.getItem('cart') || '{}'),
  save() { localStorage.setItem('cart', JSON.stringify(this.items)); renderCartUI(); },
  qty(id) { return this.items[id] || 0; },
  add(id, n = 1) { this.items[id] = this.qty(id) + n; if (this.items[id] <= 0) delete this.items[id]; this.save(); },
  set(id, n) { if (n <= 0) delete this.items[id]; else this.items[id] = n; this.save(); },
  clear() { this.items = {}; this.save(); },
  get count() { return Object.values(this.items).reduce((a, b) => a + b, 0); },
  get subtotal() { return Object.entries(this.items).reduce((s, [id, q]) => s + (byId[id]?.price || 0) * q, 0); },
  get tier() { return [...CONFIG.tiers].reverse().find(t => this.count >= t.qty) || null; },
  get discount() { return this.tier ? this.subtotal * this.tier.off : 0; },
  get total() { return this.subtotal - this.discount; },
};
// прибрати з кошика товари, яких більше немає в каталозі
Object.keys(Cart.items).forEach(id => { if (!byId[id]) delete Cart.items[id]; });

/* ===== Каталог ===== */
const state = { cat: 'all', q: '', sort: 'popular', sale: false };

function filtered() {
  const q = state.q.trim().toLowerCase();
  let list = PRODUCTS.filter(p =>
    (state.cat === 'all' || (state.cat === 'sale' ? p.oldPrice : p.cat === state.cat)) &&
    (!state.sale || p.oldPrice) &&
    (!q || `${p.title} ${p.colorName} ${p.series}`.toLowerCase().includes(q)));
  const sorters = {
    popular: (a, b) => a.rank - b.rank,
    'price-asc': (a, b) => a.price - b.price,
    'price-desc': (a, b) => b.price - a.price,
    name: (a, b) => a.title.localeCompare(b.title),
  };
  return list.sort(sorters[state.sort]);
}

function renderCategories() {
  const items = [{ id: 'all', name: 'Всі', n: PRODUCTS.length }, { id: 'sale', name: '🔥 Розпродаж', n: PRODUCTS.filter(p => p.oldPrice).length },
    ...CATEGORIES.map(c => ({ ...c, n: PRODUCTS.filter(p => p.cat === c.id).length }))];
  $('#catList').innerHTML = items.map(c =>
    `<li><button data-cat="${c.id}" class="${state.cat === c.id ? 'active' : ''}">${c.name}<span class="count">${c.n}</span></button></li>`).join('');
  $('#footerCats').innerHTML = CATEGORIES.slice(0, 6).map(c => `<li><a href="#catalog" data-cat-link="${c.id}">${c.name}</a></li>`).join('');
}

function cardFoot(p) {
  const q = Cart.qty(p.id);
  return `<div class="price">${p.oldPrice ? `<s>${fmt(p.oldPrice)}</s>` : ''}<b>${fmt(p.price)}</b></div>
    ${q ? `<div class="qty"><button data-dec="${p.id}" aria-label="Менше">−</button><span>${q}</span><button data-inc="${p.id}" aria-label="Більше">+</button></div>`
        : `<button class="btn btn--accent btn--sm" data-add="${p.id}">Купити</button>`}`;
}

function cardHTML(p) {
  const off = p.oldPrice ? Math.round((1 - p.price / p.oldPrice) * 100) : 0;
  return `<article class="card ${Cart.qty(p.id) ? 'in-cart' : ''}" data-card="${p.id}">
    <div class="card__img" data-add="${p.id}" title="Додати в кошик">
      <div class="badges">
        <span class="badge ${p.hit ? 'badge--hot' : ''}">${p.hit ? '★ Хіт' : p.series}</span>
        ${off ? `<span class="badge badge--accent">−${off}%</span>` : `<span class="badge">${p.weight}</span>`}
      </div>
      ${spoolSVG(p.color)}
    </div>
    <div class="card__body">
      <div class="specs"><span>${p.diameter}</span><span>${p.weight}</span><span>${p.temp}</span></div>
      <h4 class="card__title">${p.title} <small>(${p.colorName})</small></h4>
      <p class="card__desc">${p.desc}</p>
      <div class="tiers">
        <div class="tier">1–3 шт<b>${fmt(p.price)}</b></div>
        ${CONFIG.tiers.map(t => `<div class="tier">від ${t.qty} <i>−${t.off * 100}%</i><b>${fmt(p.price * (1 - t.off))}</b></div>`).join('')}
      </div>
      <div class="card__foot" data-foot="${p.id}">${cardFoot(p)}</div>
      <div class="card__stock ${p.stock}">${p.stock === 'few' ? 'Закінчується' : 'В наявності'} · відправка сьогодні</div>
    </div>
  </article>`;
}

function renderProducts() {
  const list = filtered();
  $('#foundCount').textContent = list.length;
  $('#emptyState').hidden = list.length > 0;
  const groups = state.sort === 'popular' && state.cat === 'all' && !state.q && !state.sale
    ? CATEGORIES.map(c => ({ title: c.name, items: list.filter(p => p.cat === c.id) })).filter(g => g.items.length)
    : [{ title: state.cat === 'all' ? 'Результати' : state.cat === 'sale' ? 'Розпродаж' : CATEGORIES.find(c => c.id === state.cat).name, items: list }];
  $('#productGroups').innerHTML = list.length ? groups.map(g => `
    <div class="group">
      <div class="group__head"><h3>${g.title}</h3><span class="count">${g.items.length} ${plural(g.items.length, 'позиція', 'позиції', 'позицій')}</span></div>
      <div class="grid">${g.items.map(cardHTML).join('')}</div>
    </div>`).join('') : '';
}

function miniHTML(p, compact) {
  return `<div class="mini">
    <div class="mini__img">${spoolSVG(p.color)}</div>
    <div class="mini__title">${p.series} <span class="muted">${p.colorName}</span></div>
    ${compact
      ? `<div class="mini__row"><span class="mini__price">${fmt(p.price)}</span><button class="mini__add" data-add="${p.id}" aria-label="Додати">+</button></div>`
      : `<div class="mini__price">${fmt(p.price)}${p.oldPrice ? `<s>${fmt(p.oldPrice)}</s>` : ''}</div>
         <button class="btn btn--accent btn--sm" data-add="${p.id}">Купити</button>`}
  </div>`;
}

function renderHits() {
  $('#hitsTrack').innerHTML = PRODUCTS.filter(p => p.hit || p.oldPrice).map(p => miniHTML(p)).join('');
  updateThumb();
}

function updateThumb() {
  const t = $('#hitsTrack'), th = $('#hitsThumb');
  const ratio = t.clientWidth / t.scrollWidth;
  th.style.width = `${Math.min(100, ratio * 100)}%`;
  th.style.left = `${(t.scrollLeft / t.scrollWidth) * 100}%`;
}

/* ===== UI кошика ===== */
function renderCartUI() {
  const count = Cart.count;
  $$('[data-cart-count]').forEach(el => el.textContent = count);
  $$('[data-cart-total]').forEach(el => el.textContent = fmt(Cart.total));
  const next = CONFIG.tiers.find(t => count < t.qty);
  $$('[data-cart-hint]').forEach(el => el.textContent = next ? `ще ${spools(next.qty - count)} до −${next.off * 100}%` : `знижка −${Cart.tier.off * 100}% активна`);
  $('.float-cart').hidden = count === 0;

  // картки в каталозі
  $$('[data-foot]').forEach(el => {
    const p = byId[el.dataset.foot];
    el.innerHTML = cardFoot(p);
    el.closest('.card').classList.toggle('in-cart', !!Cart.qty(p.id));
  });

  // прогрес знижок
  const max = CONFIG.tiers.at(-1).qty;
  $('#progress').innerHTML = `
    <div class="progress__row"><span class="small">${count ? `У кошику ${spools(count)}` : 'Знижка за кількість'}</span><span class="small">−${CONFIG.tiers.at(-1).off * 100}% від ${max} шт</span></div>
    <div class="progress__bar">
      <div class="progress__fill" style="width:${Math.min(100, count / max * 100)}%"></div>
      ${CONFIG.tiers.map(t => `<span class="progress__mark ${count >= t.qty ? 'done' : ''}" style="left:${t.qty / max * 100}%"></span>`).join('')}
    </div>
    <div class="progress__row">
      <div>${next ? `Ще <b>${next.qty - count}</b> шт<br><span class="small">до знижки −${next.off * 100}%</span>` : '<b>Максимальна</b><br><span class="small">знижка активна</span>'}</div>
      <div class="saving"><b>${Cart.discount ? `−${fmt(Cart.discount)}` : '0 ₴'}</b><br><span class="small">ваша економія</span></div>
    </div>`;

  // позиції
  const entries = Object.entries(Cart.items);
  $('#cartItems').innerHTML = entries.length ? entries.map(([id, q]) => {
    const p = byId[id];
    return `<div class="citem">
      <div class="citem__img">${spoolSVG(p.color)}</div>
      <div>
        <div class="citem__title">${p.title} <small>(${p.colorName})</small></div>
        <div class="citem__meta">${p.diameter} · ${p.weight} · ${fmt(p.price)}/шт</div>
        <div class="qty"><button data-dec="${id}">−</button><span>${q}</span><button data-inc="${id}">+</button></div>
      </div>
      <div class="citem__right"><button class="citem__del" data-del="${id}" aria-label="Видалити">✕</button><b>${fmt(p.price * q)}</b></div>
    </div>`;
  }).join('') : '<div class="cart-empty"><div>🧺</div>Кошик порожній.<br>Додайте філамент з каталогу.</div>';

  // апсел
  const sugg = PRODUCTS.find(p => p.hit && !Cart.qty(p.id));
  $('#cartUpsell').innerHTML = count && next && sugg ? `<div class="upsell">
      <div class="upsell__img">${spoolSVG(sugg.color)}</div>
      <div class="upsell__text"><b>Додай ще ${spools(next.qty - count)}!</b>і отримай знижку −${next.off * 100}% на все замовлення</div>
      <button class="btn btn--accent btn--sm" data-add="${sugg.id}">Додати</button>
    </div>` : '';

  $('#recsTrack').innerHTML = PRODUCTS.filter(p => p.hit && !Cart.qty(p.id)).slice(0, 8).map(p => miniHTML(p, true)).join('');

  $('#cartOld').textContent = Cart.discount ? fmt(Cart.subtotal) : '';
  $('#cartTotal').textContent = fmt(Cart.total);
  const left = CONFIG.freeDeliveryFrom - Cart.total;
  $('#cartNote').textContent = !count ? 'Доставка за тарифами перевізника' : left > 0
    ? `До безкоштовної доставки залишилось ${fmt(left)}` : '✓ Безкоштовна доставка Новою Поштою';
  $('#checkoutBtn').disabled = !count;
  $('#checkoutBtn').style.opacity = count ? 1 : .5;
}

const openCart = () => { $('#cartDrawer').classList.add('open'); $('#overlay').classList.add('show'); document.body.style.overflow = 'hidden'; };
const closeCart = () => { $('#cartDrawer').classList.remove('open'); $('#overlay').classList.remove('show'); document.body.style.overflow = ''; };

let toastTimer;
function toast(msg) {
  const t = $('#toast'); t.textContent = msg; t.classList.add('show');
  clearTimeout(toastTimer); toastTimer = setTimeout(() => t.classList.remove('show'), 1800);
}

/* ===== Оформлення ===== */
function openCheckout() {
  closeCart();
  const rows = Object.entries(Cart.items).map(([id, q]) => `<div><span>${byId[id].title} (${byId[id].colorName}) × ${q}</span><span>${fmt(byId[id].price * q)}</span></div>`).join('');
  $('#checkoutSummary').innerHTML = rows +
    (Cart.discount ? `<div><span>Знижка −${Cart.tier.off * 100}%</span><span>−${fmt(Cart.discount)}</span></div>` : '') +
    `<div><span>Доставка</span><span>${Cart.total >= CONFIG.freeDeliveryFrom ? 'безкоштовно' : 'за тарифом НП'}</span></div>` +
    `<div class="total"><span>До сплати</span><span>${fmt(Cart.total)}</span></div>`;
  $('#checkoutForm').hidden = false; $('#checkoutSuccess').hidden = true;
  $('#checkoutModal').hidden = false; document.body.style.overflow = 'hidden';
}
const closeModal = () => { $('#checkoutModal').hidden = true; document.body.style.overflow = ''; };

$('#checkoutForm').addEventListener('submit', async e => {
  e.preventDefault();
  const form = e.target;
  let ok = true;
  $$('[required]', form).forEach(i => {
    const bad = !i.value.trim() || (i.name === 'phone' && i.value.replace(/\D/g, '').length < 10);
    i.classList.toggle('invalid', bad); if (bad) ok = false;
  });
  if (!ok) return toast('Заповніть обовʼязкові поля');

  const order = {
    number: `FX-${Date.now().toString().slice(-6)}`,
    date: new Date().toISOString(),
    customer: Object.fromEntries(new FormData(form)),
    items: Object.entries(Cart.items).map(([id, qty]) => ({ id, title: `${byId[id].title} (${byId[id].colorName})`, qty, price: byId[id].price })),
    subtotal: Cart.subtotal, discount: Math.round(Cart.discount), total: Math.round(Cart.total),
  };
  if (CONFIG.orderEndpoint) {
    const btn = $('button[type=submit]', form);
    btn.disabled = true; btn.textContent = 'Надсилаємо...';
    try {
      const r = await fetch(CONFIG.orderEndpoint, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(order) });
      const data = await r.json().catch(() => ({}));
      if (!r.ok) throw new Error(data.error || r.status);
      if (data.number) order.number = data.number;
    } catch (err) {
      return toast(typeof err.message === 'string' && /[а-яі]/i.test(err.message) ? err.message : 'Не вдалося надіслати. Спробуйте ще раз або зателефонуйте нам');
    } finally { btn.disabled = false; btn.textContent = 'Підтвердити замовлення'; }
  }
  const orders = JSON.parse(localStorage.getItem('orders') || '[]');
  orders.push(order); localStorage.setItem('orders', JSON.stringify(orders));
  $('#orderNumber').textContent = order.number;
  form.reset(); form.hidden = true; $('#checkoutSuccess').hidden = false;
  Cart.clear();
});

/* ===== Події ===== */
document.addEventListener('click', e => {
  const t = e.target.closest('[data-add],[data-inc],[data-dec],[data-del],[data-cat],[data-cat-link],[data-open-cart],[data-close-cart],[data-close-modal],[data-scroll]');
  if (!t) return;
  const d = t.dataset;
  if (d.add) { Cart.add(d.add); toast(`✓ ${byId[d.add].title} додано в кошик`); }
  else if (d.inc) Cart.add(d.inc, 1);
  else if (d.dec) Cart.add(d.dec, -1);
  else if (d.del) Cart.set(d.del, 0);
  else if (d.cat || d.catLink) { state.cat = d.cat || d.catLink; renderCategories(); renderProducts(); }
  else if ('openCart' in d) openCart();
  else if ('closeCart' in d) closeCart();
  else if ('closeModal' in d) closeModal();
  else if (d.scroll) { const tr = $(`#${d.scroll}`); tr.scrollBy({ left: d.dir * tr.clientWidth * 0.8 }); }
});
$('#overlay').addEventListener('click', closeCart);
$('#checkoutModal').addEventListener('click', e => { if (e.target.id === 'checkoutModal') closeModal(); });
document.addEventListener('keydown', e => { if (e.key === 'Escape') { closeCart(); closeModal(); } });
$('#checkoutBtn').addEventListener('click', () => Cart.count && openCheckout());
$('#hitsTrack').addEventListener('scroll', updateThumb);
window.addEventListener('resize', updateThumb);

const onSearch = v => { state.q = v; $('#catalogSearch').value = v; $('#headerSearch').value = v; renderProducts(); };
$('#catalogSearch').addEventListener('input', e => onSearch(e.target.value));
$('#headerSearch').addEventListener('input', e => onSearch(e.target.value));
$('#headerSearch').addEventListener('keydown', e => { if (e.key === 'Enter') $('#catalog').scrollIntoView(); });
$('#sortSelect').addEventListener('change', e => { state.sort = e.target.value; renderProducts(); });
$('#onlySale').addEventListener('change', e => { state.sale = e.target.checked; renderProducts(); });
$('#resetFilters').addEventListener('click', () => {
  Object.assign(state, { cat: 'all', q: '', sort: 'popular', sale: false });
  $('#sortSelect').value = 'popular'; $('#onlySale').checked = false; onSearch(''); renderCategories();
});
$('#burger').addEventListener('click', () => $('.header__nav').classList.toggle('open'));
$$('.header__nav a').forEach(a => a.addEventListener('click', () => $('.header__nav').classList.remove('open')));

if (!localStorage.getItem('cookie')) $('#cookie').hidden = false;
$('#cookieOk').addEventListener('click', () => { localStorage.setItem('cookie', '1'); $('#cookie').hidden = true; });
$('#cookieNo').addEventListener('click', () => { localStorage.setItem('cookie', '0'); $('#cookie').hidden = true; });

/* ===== Старт ===== */
$$('[data-total-products]').forEach(el => el.textContent = PRODUCTS.length);
$('#year').textContent = new Date().getFullYear();
renderCategories();
renderProducts();
renderHits();
renderCartUI();
