// Prueba contra la API real de Glop (usa curl como transporte por el proxy del entorno).
import { execFileSync } from 'node:child_process';
import assert from 'node:assert/strict';
import { fetchCatalog, diff } from './core.js';

const curlFetch = async url => {
  const body = execFileSync('curl', ['-sS', '-m', '40', url], { maxBuffer: 1 << 28 }).toString();
  return { ok: true, status: 200, json: async () => JSON.parse(body) };
};
const t0 = Date.now();
const items = await fetchCatalog(curlFetch);
console.log(`1. Lectura real: ${items.length} productos en ${Date.now() - t0} ms`);
assert.equal(items.length, 131);
assert.ok(items.every(i => i.name && i.category && i.price_min > 0 && i.modified));
console.log('2. Todos tienen nombre, categoría, precio > 0 y fecha de modificación');
const cats = [...new Set(items.map(i => i.category))];
assert.equal(cats.length, 12); console.log('3. Categorías:', cats.length);

const same = diff(items, items);
assert.deepEqual([same.added.length, same.removed.length, same.changed.length], [0, 0, 0]);
console.log('4. Sin cambios entre dos lecturas iguales: 0 cambios');

const next = structuredClone(items);
next[5].price_min += 2; next[9].in_stock = false; next.pop(); next.push({ ...items[0], id: 999999, name: 'Plato nuevo' });
next[12].allergens = [...next[12].allergens, 'gluten'];
const d = diff(items, next);
assert.equal(d.changed.length, 3); assert.equal(d.added.length, 1); assert.equal(d.removed.length, 1);
console.log('5. Cambios simulados detectados:', JSON.stringify({ precio: d.changed[0].fields, agotado: d.changed[1].fields, alergenos: d.changed[2].fields, nuevos: d.added, retirados: d.removed.length }));

// Worker: caché y "última carta buena" si Glop cae
const store = new Map();
globalThis.caches = { default: {
  match: async r => { const e = store.get(r.url); return e && e.exp > Date.now() ? new Response(e.body) : undefined; },
  put: async (r, res) => { const ttl = +(/max-age=(\d+)/.exec(res.headers.get('Cache-Control'))[1]); store.set(r.url, { body: await res.text(), exp: Date.now() + ttl * 1000 }); } } };
globalThis.fetch = async u => curlFetch(String(u));
const { default: worker } = await import('./worker.js');
const call = () => worker.fetch(new Request('https://x.test/menu.json'), {}, {});
let r = await call(); const j1 = await r.json();
console.log('6. Worker 1ª llamada:', r.headers.get('X-Source'), '·', j1.items.length, 'platos');
r = await call(); console.log('7. Worker 2ª llamada:', r.headers.get('X-Source'), '(sin volver a pedir a Glop)');
store.get('https://cache.local/fresh').exp = 0;      // caduca la caché fresca
globalThis.fetch = async () => { throw new Error('Glop caído'); };   // simula caída de Glop
r = await call(); const j3 = await r.json();
console.log('8. Glop caído →', r.headers.get('X-Source'), '· stale:', j3.stale, '·', j3.items.length, 'platos servidos');
assert.equal(r.headers.get('X-Source'), 'stale'); assert.equal(j3.stale, true);
console.log('\nTODAS LAS PRUEBAS OK');
