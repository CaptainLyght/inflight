// InFlight v5.0.5 — Offline PWA Service Worker (MapLibre GL WebGL)
const CORE_CACHE = "flugkarte-core-v534";
const TILE_CACHE = "flugkarte-tiles-v1"; // stable across app updates: offline tiles are never wiped
const MAX_TILES = 1600;

const PRECACHE_URLS = [
  "./",
  "./index.html",
  "./manifest.json",
  "./bazl-seile.json",
  "./dabs-today.json",
  "./landeplaetze-ch.json",
  "https://unpkg.com/maplibre-gl@4.7.1/dist/maplibre-gl.css",
  "https://unpkg.com/maplibre-gl@4.7.1/dist/maplibre-gl.js",
  "https://tiles.openfreemap.org/fonts/Noto%20Sans%20Bold/0-255.pbf",
  "https://tiles.openfreemap.org/fonts/Noto%20Sans%20Regular/0-255.pbf"
];

// Switzerland z8 overview tiles (4x3 = 12 tiny JPEGs) for instant offline overview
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
  "thermal.kk7.ch",
  "s3.amazonaws.com"
];

const STATIC_CDN_HOSTS = [
  "cdn.jsdelivr.net",
  "unpkg.com",
  "tiles.openfreemap.org"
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
        } catch (err) {}
      })
    );
    caches.open(TILE_CACHE).then((tCache) => {
      Promise.allSettled(
        CH_OVERVIEW_TILES.map(async (u) => {
          try {
            const hit = await tCache.match(u);
            if (hit) return;
            const res = await fetch(new Request(u, { mode: "cors" }));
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
    // One-time migration: keep already downloaded offline tiles when moving to the stable tile cache name
    const oldTileKeys = keys.filter((k) => k.startsWith("flugkarte-tiles-") && k !== TILE_CACHE);
    if (oldTileKeys.length) {
      const dst = await caches.open(TILE_CACHE);
      for (const k of oldTileKeys) {
        try {
          const src = await caches.open(k);
          for (const req of await src.keys()) {
            if (await dst.match(req)) continue;
            const res = await src.match(req);
            if (res) await dst.put(req, res);
          }
        } catch (e) {}
      }
    }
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
    // Weak mountain signal: never hang 30-60 s -> fall back to cache after 2.5 s
    let netRes;
    if (typeof AbortController !== "undefined") {
      const ac = new AbortController();
      const tid = setTimeout(() => ac.abort(), 2500);
      try { netRes = await fetch(request, { signal: ac.signal }); } finally { clearTimeout(tid); }
    } else {
      netRes = await fetch(request);
    }
    if (netRes && (netRes.ok || netRes.type === "opaque")) {
      cache.put(request, netRes.clone()).catch(() => {});
    }
    return netRes;
  } catch (err) {
    const hit = await cache.match(request, { ignoreSearch: true });
    if (hit) return hit;
    for (const k of fallbackKeys) {
      const fb = await cache.match(k, { ignoreSearch: true });
      if (fb) return fb;
    }
    throw err;
  }
}

async function cacheFirstTile(request) {
  const cache = await caches.open(TILE_CACHE);
  const hit = await cache.match(request);
  if (hit) return hit;
  try {
    let netRes = await fetch(request);
    // INF-37: one retry for Terrarium DEM so a transient mobile failure does not drop terrain to 0 m
    if ((!netRes || !netRes.ok) && request.url.indexOf("elevation-tiles-prod") !== -1) {
      try { netRes = await fetch(request); } catch (_) {}
    }
    if (netRes && (netRes.ok || netRes.type === "opaque")) {
      cache.put(request, netRes.clone()).then(() => trimTileCache()).catch(() => {});
    }
    return netRes;
  } catch (err) {
    if (request.url.indexOf("elevation-tiles-prod") !== -1) {
      try {
        const retry = await fetch(request);
        if (retry && retry.ok) {
          cache.put(request, retry.clone()).then(() => trimTileCache()).catch(() => {});
          return retry;
        }
      } catch (_) {}
    }
    return new Response("", { status: 504, statusText: "Offline Tile Miss" });
  }
}

async function cacheFirstCore(request) {
  const cache = await caches.open(CORE_CACHE);
  const hit = await cache.match(request, { ignoreSearch: true });
  if (hit) return hit;
  const netRes = await fetch(request);
  if (netRes && (netRes.ok || netRes.type === "opaque")) {
    cache.put(request, netRes.clone()).catch(() => {});
  }
  return netRes;
}

self.addEventListener("fetch", (event) => {
  const req = event.request;
  if (req.method !== "GET") return;
  let url;
  try { url = new URL(req.url); } catch { return; }

  if (req.mode === "navigate") {
    event.respondWith(networkFirstWithCache(req, CORE_CACHE, ["./index.html", "./"]));
    return;
  }
  if (url.hostname === "tiles.openfreemap.org" && url.pathname.startsWith("/planet")) {
    if (url.pathname.endsWith(".pbf")) {
      event.respondWith(cacheFirstTile(req));
    } else {
      event.respondWith(networkFirstWithCache(req, TILE_CACHE));
    }
    return;
  }
  if (isTileHost(url.hostname)) {
    event.respondWith(cacheFirstTile(req));
    return;
  }
  if (isStaticCdnHost(url.hostname)) {
    event.respondWith(cacheFirstCore(req));
    return;
  }
  if (url.origin === self.location.origin) {
    const p = url.pathname;
    if (p.endsWith(".json") || p.endsWith(".html") || p.endsWith("/")) {
      event.respondWith(networkFirstWithCache(req, CORE_CACHE, ["./index.html"]));
      return;
    }
    event.respondWith(cacheFirstCore(req));
  }
});

self.addEventListener("message", (event) => {
  if (event.data && event.data.type === "SKIP_WAITING") {
    self.skipWaiting();
  }
});
