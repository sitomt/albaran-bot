// Lectura de la carta de Glop (API pública WooCommerce, solo lectura) y detección de cambios.
export const BASE = 'https://cd.glop.es/maiko/wp-json';

async function pages(f, url) {
  const out = [];
  for (let p = 1; p <= 10; p++) {
    const r = await f(`${url}${url.includes('?') ? '&' : '?'}per_page=100&page=${p}`);
    if (!r.ok) throw new Error(`Glop ${r.status} en ${url}`);
    const j = await r.json();
    out.push(...j);
    if (j.length < 100) break;
  }
  return out;
}

export function normalize(p, modified) {
  const pr = p.prices || {}, m = 10 ** (pr.currency_minor_unit ?? 2);
  const rng = pr.price_range;
  const clean = s => String(s || '').replace(/<[^>]+>/g, '').trim();
  return {
    id: p.id, sku: p.sku, name: clean(p.name),
    description: clean(p.short_description) || clean(p.description),
    category: (p.categories?.[0]?.name) || '',
    price_min: (rng ? +rng.min_amount : +pr.price) / m,
    price_max: rng ? +rng.max_amount / m : null,
    allergens: (p.tags || []).map(t => t.slug).sort(),
    in_stock: p.is_in_stock !== false,
    modified: modified ?? null,
  };
}

export async function fetchCatalog(f = fetch) {
  const [prods, mods] = await Promise.all([
    pages(f, `${BASE}/wc/store/v1/products`),
    pages(f, `${BASE}/wp/v2/product?orderby=modified&order=desc&_fields=id,modified`),
  ]);
  const mm = new Map(mods.map(x => [x.id, x.modified]));
  const items = prods.map(p => normalize(p, mm.get(p.id)));
  if (items.length < 20 || items.some(i => !(i.price_min >= 0))) throw new Error('Catálogo de Glop inválido');
  return items;
}

const FIELDS = ['name', 'description', 'category', 'price_min', 'price_max', 'in_stock'];
export function diff(prev, next) {
  const a = new Map(prev.map(i => [i.id, i])), b = new Map(next.map(i => [i.id, i]));
  const added = next.filter(i => !a.has(i.id)).map(i => i.name);
  const removed = prev.filter(i => !b.has(i.id)).map(i => i.name);
  const changed = [];
  for (const [id, n] of b) {
    const o = a.get(id); if (!o) continue;
    const f = FIELDS.filter(k => o[k] !== n[k]);
    if (JSON.stringify(o.allergens) !== JSON.stringify(n.allergens)) f.push('allergens');
    if (f.length) changed.push({ name: n.name, fields: f, from: Object.fromEntries(f.map(k => [k, o[k]])), to: Object.fromEntries(f.map(k => [k, n[k]])) });
  }
  return { added, removed, changed };
}
