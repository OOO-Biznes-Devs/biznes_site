/*
 * Приймає замовлення з сайту і надсилає його в Telegram.
 * Змінні середовища (Vercel → Settings → Environment Variables):
 *   TELEGRAM_BOT_TOKEN — токен від @BotFather
 *   TELEGRAM_CHAT_ID   — id чату/групи, куди приходять замовлення
 * Ціни та знижки перераховуються тут за каталогом, а не беруться з браузера.
 */
const { PRODUCTS } = require('../js/products.js');

const TIERS = [{ qty: 8, off: 0.10 }, { qty: 4, off: 0.05 }];
const FREE_DELIVERY_FROM = 2000;
const byId = Object.fromEntries(PRODUCTS.map(p => [p.id, p]));
const esc = s => String(s ?? '').replace(/[&<>]/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;' }[c])).slice(0, 500);
const fmt = n => `${Math.round(n).toLocaleString('uk-UA')} ₴`;

function buildOrder(body) {
  const c = body.customer || {};
  const phoneDigits = String(c.phone || '').replace(/\D/g, '');
  if (!String(c.name || '').trim() || phoneDigits.length < 10 || !String(c.city || '').trim() || !String(c.branch || '').trim())
    return { error: 'Заповніть обовʼязкові поля' };

  const items = (Array.isArray(body.items) ? body.items : [])
    .map(i => ({ p: byId[i.id], qty: Math.floor(Number(i.qty)) }))
    .filter(i => i.p && i.qty > 0 && i.qty <= 999);
  if (!items.length) return { error: 'Кошик порожній' };

  const count = items.reduce((s, i) => s + i.qty, 0);
  const subtotal = items.reduce((s, i) => s + i.p.price * i.qty, 0);
  const tier = TIERS.find(t => count >= t.qty);
  const discount = tier ? subtotal * tier.off : 0;
  const total = subtotal - discount;
  return { c, items, count, subtotal, tier, discount, total };
}

function message(number, o) {
  const { c } = o;
  return [
    `🛒 <b>Нове замовлення ${esc(number)}</b>`,
    '',
    `👤 ${esc(c.name)}`,
    `📞 ${esc(c.phone)}`,
    `📍 ${esc(c.city)}, НП ${esc(c.branch)}`,
    c.payment ? `💳 ${esc(c.payment)}` : null,
    c.comment ? `💬 ${esc(c.comment)}` : null,
    '',
    ...o.items.map(i => `• ${esc(i.p.title)} (${esc(i.p.colorName)}) × ${i.qty} = ${fmt(i.p.price * i.qty)}`),
    '',
    `Котушок: ${o.count}`,
    o.tier ? `Знижка −${o.tier.off * 100}%: −${fmt(o.discount)}` : null,
    `Доставка: ${o.total >= FREE_DELIVERY_FROM ? 'безкоштовно' : 'за тарифом НП'}`,
    `<b>До сплати: ${fmt(o.total)}</b>`,
  ].filter(l => l !== null).join('\n');
}

module.exports = async function handler(req, res) {
  if (req.method !== 'POST') return res.status(405).json({ error: 'Method not allowed' });
  const { TELEGRAM_BOT_TOKEN: token, TELEGRAM_CHAT_ID: chatId } = process.env;
  if (!token || !chatId) return res.status(500).json({ error: 'Telegram не налаштовано' });

  let body = req.body;
  if (typeof body === 'string') { try { body = JSON.parse(body); } catch { body = null; } }
  if (!body || typeof body !== 'object') return res.status(400).json({ error: 'Некоректні дані' });
  if (body.customer?.website) return res.status(200).json({ ok: true }); // пастка для ботів

  const order = buildOrder(body);
  if (order.error) return res.status(400).json({ error: order.error });

  const number = `FX-${Date.now().toString().slice(-6)}`;
  const tg = await fetch(`https://api.telegram.org/bot${token}/sendMessage`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ chat_id: chatId, text: message(number, order), parse_mode: 'HTML' }),
  });
  if (!tg.ok) {
    console.error('Telegram error', tg.status, await tg.text());
    return res.status(502).json({ error: 'Не вдалося надіслати замовлення' });
  }
  return res.status(200).json({ ok: true, number, total: Math.round(order.total) });
};

module.exports.buildOrder = buildOrder;
module.exports.message = message;
