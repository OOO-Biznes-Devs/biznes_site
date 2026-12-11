/* Каталог товарів. Щоб додати товар — додайте колір у потрібну серію або нову серію в SERIES. */

const CATEGORIES = [
  { id: 'pla', name: 'PLA' },
  { id: 'pla-plus', name: 'PLA+' },
  { id: 'petg', name: 'PETG' },
  { id: 'silk', name: 'Silk PLA' },
  { id: 'dual', name: 'Dual / Triple Silk' },
  { id: 'matte', name: 'Matte PLA' },
  { id: 'abs', name: 'ABS / ASA' },
  { id: 'tpu', name: 'TPU' },
  { id: 'special', name: 'Wood / Carbon' },
];

const SERIES = [
  {
    cat: 'pla', name: 'PLA Classic', price: 559, weight: '1 кг', diameter: '1.75 мм', temp: '190–220 °C',
    desc: 'Класичний PLA — простий у друці, без запаху, точне намотування. Ідеальний для прототипів та декору.',
    colors: [['White', 'Білий', '#f2f2f2'], ['Black', 'Чорний', '#1c1c1c'], ['Red', 'Червоний', '#e23b3b'], ['Purple', 'Фіолетовий', '#7b4fd6'],
             ['Grey', 'Сірий', '#8a8f98'], ['Beige', 'Бежевий', '#e8cfae'], ['Olive Green', 'Оливковий', '#6f7d3c'], ['Blue', 'Синій', '#2a64d6'],
             ['Sky Blue', 'Блакитний', '#7cc4ee'], ['Mint', 'Мʼятний', '#5fd3b0']],
  },
  {
    cat: 'pla-plus', name: 'PLA+', price: 609, weight: '1 кг', diameter: '1.75 мм', temp: '205–230 °C',
    desc: 'Модифікований PLA з підвищеною ударостійкістю. Міцніші деталі та краще спікання шарів.',
    colors: [['Black', 'Чорний', '#1a1a1a'], ['White', 'Білий', '#f5f5f5'], ['Orange', 'Помаранчевий', '#ff6a1f'], ['Yellow', 'Жовтий', '#f5c518'],
             ['Green', 'Зелений', '#28a745'], ['Grey', 'Сірий', '#8b8b8b']],
  },
  {
    cat: 'petg', name: 'PETG', price: 649, weight: '1 кг', diameter: '1.75 мм', temp: '230–250 °C',
    desc: 'Міцний та термостійкий пластик для функціональних деталей. Хімічна стійкість, низька усадка.',
    colors: [['Transparent', 'Прозорий', '#cfe9f5'], ['Black', 'Чорний', '#151515'], ['White', 'Білий', '#efefef'], ['Blue', 'Синій', '#1f5fbf'],
             ['Red', 'Червоний', '#c62828']],
  },
  {
    cat: 'silk', name: 'Silk PLA', price: 689, weight: '1 кг', diameter: '1.75 мм', temp: '200–230 °C',
    desc: 'Шовковистий PLA з глянцевим металевим блиском. Для фігурок, ваз та подарунків.',
    colors: [['Gold', 'Золото', '#d4a537'], ['Silver', 'Срібло', '#c0c4c9'], ['Copper', 'Мідь', '#c06b3e'], ['Rainbow', 'Веселка', 'rainbow']],
  },
  {
    cat: 'dual', name: 'Dual Silk PLA', price: 749, weight: '1 кг', diameter: '1.75 мм', temp: '200–230 °C',
    desc: 'Двоколірний шовковистий PLA — колір змінюється залежно від кута огляду.',
    colors: [['Red-Blue', 'Червоний / Синій', ['#d62828', '#2a5fd6']], ['Gold-Silver', 'Золото / Срібло', ['#d4a537', '#c0c4c9']],
             ['Black-Purple', 'Чорний / Фіолетовий', ['#1a1a1a', '#8b3fd6']]],
  },
  {
    cat: 'dual', name: 'Triple Silk PLA', price: 799, weight: '1 кг', diameter: '1.75 мм', temp: '200–230 °C',
    desc: 'Трикольоровий шовковистий PLA для ефектних моделей без фарбування.',
    colors: [['Red-Gold-Purple', 'Червоний / Золото / Фіолетовий', ['#d62828', '#d4a537', '#7b4fd6']],
             ['Green-Blue-Purple', 'Зелений / Синій / Фіолетовий', ['#28a745', '#2a64d6', '#7b4fd6']]],
  },
  {
    cat: 'matte', name: 'Matte PLA', price: 629, weight: '1 кг', diameter: '1.75 мм', temp: '200–220 °C',
    desc: 'Матова поверхня приховує шари друку. Виглядає як пластик після обробки.',
    colors: [['Matte Black', 'Чорний матовий', '#2a2a2a'], ['Matte White', 'Білий матовий', '#e6e6e6'], ['Terracotta', 'Теракота', '#c4623d']],
  },
  {
    cat: 'abs', name: 'ABS', price: 579, weight: '1 кг', diameter: '1.75 мм', temp: '230–260 °C',
    desc: 'Термостійкий ABS для технічних деталей. Рекомендовано друк у закритій камері.',
    colors: [['Black', 'Чорний', '#121212'], ['White', 'Білий', '#f0f0f0']],
  },
  {
    cat: 'abs', name: 'ASA', price: 729, weight: '1 кг', diameter: '1.75 мм', temp: '240–260 °C',
    desc: 'UV-стійкий пластик для деталей, що експлуатуються на вулиці.',
    colors: [['Grey', 'Сірий', '#7d7d7d'], ['Black', 'Чорний', '#161616']],
  },
  {
    cat: 'tpu', name: 'TPU 95A', price: 899, weight: '1 кг', diameter: '1.75 мм', temp: '210–230 °C',
    desc: 'Гнучкий еластичний пластик для чохлів, прокладок та амортизаторів.',
    colors: [['Black', 'Чорний', '#1b1b1b'], ['Transparent', 'Прозорий', '#d8eef7'], ['Red', 'Червоний', '#d32f2f']],
  },
  {
    cat: 'special', name: 'Wood PLA', price: 769, weight: '1 кг', diameter: '1.75 мм', temp: '190–220 °C',
    desc: 'PLA з деревними волокнами — виглядає й пахне як дерево, піддається шліфуванню.',
    colors: [['Wood', 'Натуральне дерево', '#a8774a']],
  },
  {
    cat: 'special', name: 'PLA-CF Carbon', price: 989, weight: '1 кг', diameter: '1.75 мм', temp: '210–240 °C',
    desc: 'PLA з вуглецевим волокном: жорсткість, матова фактура. Потрібне загартоване сопло.',
    colors: [['Carbon Black', 'Чорний карбон', '#2b2b2b']],
  },
];

/* Хіти та знижки (за id товару) */
const HITS = ['pla-classic-white', 'pla-classic-black', 'pla-plus-black', 'petg-transparent', 'silk-pla-gold',
              'dual-silk-pla-red-blue', 'triple-silk-pla-red-gold-purple', 'matte-pla-matte-black', 'tpu-95a-black'];
const SALE = { 'pla-classic-white': 0.08, 'pla-classic-black': 0.08, 'silk-pla-rainbow': 0.12, 'petg-white': 0.1, 'abs-black': 0.1 };

const slug = s => s.toLowerCase().replace(/\+/g, '-plus').replace(/[^a-z0-9]+/g, '-').replace(/^-|-$/g, '');

const PRODUCTS = SERIES.flatMap((s, si) => s.colors.map(([en, ua, color], ci) => {
  const id = `${slug(s.name)}-${slug(en)}`;
  const discount = SALE[id] || 0;
  return {
    id, cat: s.cat, series: s.name,
    title: `${s.name} ${en}`, colorName: ua, color,
    weight: s.weight, diameter: s.diameter, temp: s.temp, desc: s.desc,
    oldPrice: discount ? s.price : null,
    price: discount ? Math.round(s.price * (1 - discount)) : s.price,
    hit: HITS.includes(id),
    stock: (si * 7 + ci * 3) % 11 === 0 ? 'few' : 'in',
    rank: (HITS.includes(id) ? 0 : 100) + si * 10 + ci,
  };
}));

/* Доступ до каталогу з серверної функції (api/order.js) */
if (typeof module !== 'undefined') module.exports = { PRODUCTS };
