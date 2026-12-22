// InFlight / Flugkarte iPhone v4.3.0 — Offline PWA Service Worker
const CORE_CACHE = "flugkarte-core-v430";
const TILE_CACHE = "flugkarte-tiles-v430";
const MAX_TILES = 1500;

const PRECACHE_URLS = [
  "./",
  "./index.html",
  "./manifest.json",
  "./bazl-seile.json",
  "./dabs-today.json",
  "./landeplaetze-ch.json",
  "https://cdn.jsdelivr.net/npm/leaflet@1.9.4/dist/leaflet.css",
  "https://cdn.jsdelivr.net/npm/leaflet@1.9.4/dist/leaflet.min.js",
  "https://unpkg.com/leaflet-rotate@0.2.8/dist/leaflet-rotate-src.js"
];

// Switzerland z8 overview tiles (4x3 = 12 tiny JPEGs) for instant never-black Satellit & Topo underlay
const CH_OVERVIEW_TILES = [];
for (let x = 132; x <= 135; x++) {
  for (let y = 89; y <= 91; y++) {
    CH_OVERVIEW_TILES.push("https://wmts.geo.admin.ch/1.0.0/ch.swisstopo.swissimage/default/current/3857/8/" + x + "/" + y + ".jpeg");
    CH_OVERVIEW_TILES.push("https://wmts.geo.admin.ch/1.0.0/ch.swisstopo.pixelkarte-farbe/default/current/3857/8/" + x + "/" + y + ".jpeg");
  }
}

const TILE_HOSTS = [
  "wmts.geo.admin.ch",
  "wmts10.geo.admin.ch",
  "wmts20.geo.admin.ch",
  "server.arcgisonline.com",
  "tile.opentopomap.org",
  "a.tile.opentopomap.org",
  "b.tile.opentopomap.org",
  "c.tile.opentopomap.org",
  "thermal.kk7.ch"
];

const STATIC_CDN_HOSTS = [
  "cdn.jsdelivr.net",
  "unpkg.com"
];

self.addEventListener("install", (event) => {
  event.waitUntil((async () => {
    const cache = await caches.open(CORE_CACHE);
    await Promise.allSettled(
      PRECACHE_URLS.map(async (url) => {
        try {
          const isCross = /^https?:\/\//.test(url);
          const req = new Request(url, isCross ? { mode: "cors" } : { cache: "reload" });
          const res = await fetch(req);
          if (res && (res.ok || res.type === "opaque")) {
            await cache.put(url, res.clone());
          }
        } catch (err) {
          // Non-fatal
        }
      })
    );
    // Warm-cache Switzerland z8 overview tiles in background (non-blocking)
    caches.open(TILE_CACHE).then((tCache) => {
      Promise.allSettled(
        CH_OVERVIEW_TILES.map(async (u) => {
          try {
            const hit = await tCache.match(u);
            if (hit) return;
            const res = await fetch(new Request(u, { mode: "no-cors" }));
            if (res && (res.ok || res.type === "opaque")) await tCache.put(u, res.clone());
          } catch {}
        })
      );
    }).catch(() => {});
    await self.skipWaiting();
  })());
});

self.addEventListener("activate", (event) => {
  event.waitUntil((async () => {
    const keys = await caches.keys();
    await Promise.all(
      keys
        .filter((k) => (k.startsWith("flugkarte-core-") || k.startsWith("flugkarte-tiles-")) && k !== CORE_CACHE && k !== TILE_CACHE)
        .map((k) => caches.delete(k))
    );
    await self.clients.claim();
  })());
});

let trimRunning = false;
async function trimTileCache() {
  if (trimRunning) return;
  trimRunning = true;
  try {
    const cache = await caches.open(TILE_CACHE);
    const keys = await cache.keys();
    if (keys.length > MAX_TILES) {
      const excess = keys.length - MAX_TILES;
      let removed = 0;
      for (let i = 0; i < keys.length && removed < excess; i++) {
        // Never evict Switzerland z8-z10 overview underlay tiles
        if (/\/3857\/(8|9|10)\//.test(keys[i].url)) continue;
        await cache.delete(keys[i]);
        removed++;
      }
    }
  } catch {}
  trimRunning = false;
}

function isTileHost(host) {
  return TILE_HOSTS.some((h) => host === h || host.endsWith("." + h));
}

function isStaticCdnHost(host) {
  return STATIC_CDN_HOSTS.some((h) => host === h || host.endsWith("." + h));
}

async function networkFirstWithCache(request, cacheName, fallbackKeys = []) {
  const cache = await caches.open(cacheName);
  try {
    const controller = new AbortController();
    const tid = setTimeout(() => controller.abort(), 5000);
    const res = await fetch(request, { signal: controller.signal });
    clearTimeout(tid);
    if (res && (res.ok || res.type === "opaque")) {
      cache.put(request, res.clone()).catch(() => {});
      return res;
    }
  } catch {}
  const cached = await cache.match(request, { ignoreSearch: true });
  if (cached) return cached;
  for (const fk of fallbackKeys) {
    const fb = await cache.match(fk, { ignoreSearch: true });
    if (fb) return fb;
  }
  return new Response("Offline", { status: 503, statusText: "Offline" });
}

async function cacheFirstWithNetwork(request, cacheName, isTile) {
  const cache = await caches.open(cacheName);
  const cached = await cache.match(request, { ignoreSearch: !isTile });
  if (cached) return cached;
  try {
    const res = await fetch(request);
    if (res && (res.ok || res.type === "opaque")) {
      cache.put(request, res.clone()).catch(() => {});
      if (isTile) trimTileCache();
    }
    return res;
  } catch {
    return new Response("", { status: 504, statusText: "Offline" });
  }
}

self.addEventListener("fetch", (event) => {
  const req = event.request;
  if (req.method !== "GET") return;

  let url;
  try { url = new URL(req.url); } catch { return; }

  const isSameOrigin = url.origin === self.location.origin;

  // 1. Navigation / HTML shell & DABS JSON -> Network-first with offline cache fallback
  if (
    req.mode === "navigate" ||
    (isSameOrigin && (url.pathname.endsWith("/") || url.pathname.endsWith("/index.html") || url.pathname.endsWith("/Flugkarte-iPhone.html")))
  ) {
    event.respondWith(networkFirstWithCache(req, CORE_CACHE, ["./index.html", "./"]));
    return;
  }
  if (isSameOrigin && url.pathname.endsWith("/dabs-today.json")) {
    event.respondWith(networkFirstWithCache(req, CORE_CACHE, ["./dabs-today.json"]));
    return;
  }

  // 2. Static same-origin data & CDN libraries -> Cache-first
  if (
    (isSameOrigin && (
      url.pathname.endsWith("/bazl-seile.json") ||
      url.pathname.endsWith("/landeplaetze-ch.json") ||
      url.pathname.endsWith("/manifest.json")
    )) ||
    isStaticCdnHost(url.hostname)
  ) {
    event.respondWith(cacheFirstWithNetwork(req, CORE_CACHE, false));
    return;
  }

  // 3. Map tiles (Swisstopo, Esri, OpenTopoMap, kk7) -> Cache-first (< 5ms) with 1500-tile cap
  if (isTileHost(url.hostname)) {
    event.respondWith(cacheFirstWithNetwork(req, TILE_CACHE, true));
    return;
  }
});
