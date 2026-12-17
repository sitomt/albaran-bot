// Cloudflare Worker: expone /menu.json con caché de 5 min y, si Glop falla, sirve la última carta buena.
import { fetchCatalog, diff } from './core.js';
const FRESH = 300, STALE = 7 * 86400;

export default {
  async fetch(req, env = {}, ctx) {
    const cors = { 'Access-Control-Allow-Origin': env.ALLOWED_ORIGIN || '*', 'Content-Type': 'application/json; charset=utf-8' };
    if (new URL(req.url).pathname !== '/menu.json') return new Response('Not found', { status: 404 });
    const cache = caches.default, kFresh = new Request('https://cache.local/fresh'), kLast = new Request('https://cache.local/last');
    const hit = await cache.match(kFresh);
    if (hit) return new Response(hit.body, { headers: { ...cors, 'X-Source': 'cache' } });
    try {
      const items = await fetchCatalog();
      const prevRes = await cache.match(kLast);
      const prev = prevRes ? (await prevRes.json()).items : null;
      const body = JSON.stringify({ updated_at: new Date().toISOString(), stale: false, items, changes: prev ? diff(prev, items) : null });
      const put = (k, ttl) => cache.put(k, new Response(body, { headers: { 'Cache-Control': `max-age=${ttl}` } }));
      await Promise.all([put(kFresh, FRESH), put(kLast, STALE)]);
      return new Response(body, { headers: { ...cors, 'X-Source': 'glop' } });
    } catch (e) {
      const last = await cache.match(kLast);
      if (!last) return new Response(JSON.stringify({ error: 'Glop no disponible' }), { status: 502, headers: cors });
      const j = await last.json(); j.stale = true;
      return new Response(JSON.stringify(j), { headers: { ...cors, 'X-Source': 'stale' } });
    }
  },
};
