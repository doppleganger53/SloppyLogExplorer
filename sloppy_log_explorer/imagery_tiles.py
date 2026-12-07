"""MapLibre request handling for the two imagery layers in our local map pages."""

IMAGERY_TILE_JAVASCRIPT = r"""
    let cancelImageryRevalidations = () => {};

    function installImageryTileLoader(options) {
      const cfg = Object.assign({
        maxCacheBytes: 256 * 1024 * 1024,
        recheckIntervalMs: 5 * 60 * 1000,
        fetchTimeoutMs: 15000,
        maxConcurrentRevalidations: 3,
        errorBackoffMs: 30000,
        rateLimitBackoffMs: 30000,
        dbName: "sloppy-imagery-v1",
      }, globalThis.__sloppyImageryOptions || {}, options || {});

      // Keep OSM on its normal HTTP path. Only request imagery for tiles the
      // map actually needs, retaining the exact provider URL as its cache key
      // while carrying sourceId and canonical {z}/{x}/{y} for in-place refresh.
      const prefix = "sle-imagery://";
      const imagerySources = ["usgs-naip-raster-source", "nasa-gibs-raster-source"];
      if (typeof basemapConfig !== "undefined" && basemapConfig && basemapConfig.sources) {
        for (const id of imagerySources) {
          const source = basemapConfig.sources[id];
          if (!source || !Array.isArray(source.tiles)) continue;
          source.tiles = source.tiles.map(url =>
            String(url).startsWith(prefix) ? url : `${prefix}${encodeURIComponent(id)}/{z}/{x}/{y}/${url}`
          );
        }
      }

      const maxCacheBytes = Math.max(0, Number(cfg.maxCacheBytes) || 0);
      const recheckIntervalMs = Math.max(0, Number(cfg.recheckIntervalMs) || 0);
      const fetchTimeoutMs = Math.max(100, Number(cfg.fetchTimeoutMs) || 15000);
      const maxConcurrentRevalidations = Math.max(1, Number(cfg.maxConcurrentRevalidations) || 3);
      const errorBackoffMs = Math.max(100, Number(cfg.errorBackoffMs) || 30000);
      const rateLimitBackoffMs = Math.max(100, Number(cfg.rateLimitBackoffMs) || 30000);
      const dbName = String(cfg.dbName || "sloppy-imagery-v1");

      let opening = null;
      let disposed = false;
      let activeForegroundFetches = 0;
      let activeRevalidations = 0;

      const revalidationQueue = [];
      const queuedUrls = new Set();
      const inFlightRevalidations = new Map();
      const visibleTargets = new Map();
      const pendingRefreshes = new Map();
      const urlBackoff = new Map();
      const originBackoffUntil = new Map();
      const noCorsValidators = new Set();
      const pendingWrites = new Set();
      const pendingTouchUrls = new Set();
      let touchFlushTimer = null;
      const boundMaps = new WeakSet();
      const deferredRefreshes = new Map();

      let channel = null;
      try {
        if (typeof BroadcastChannel === "function") {
          channel = new BroadcastChannel(dbName);
          channel.onmessage = event => {
            if (disposed) return;
            const msg = event && event.data;
            if (msg && msg.type === "tile-changed" && typeof msg.url === "string") {
              refreshVisibleTargets(msg.url, msg.kind || "updated");
            }
          };
        }
      } catch {
        channel = null;
      }

      function currentMap() {
        try {
          return typeof map !== "undefined" ? map : null;
        } catch {
          return null;
        }
      }

      function isImageryActive() {
        try {
          if (typeof activeBasemap !== "undefined") return activeBasemap === "imagery";
        } catch {
          // Standalone protocol harness without basemap runtime.
        }
        return true;
      }

      function parseProtocolUrl(rawUrl) {
        const rest = String(rawUrl || "").startsWith(prefix) ? String(rawUrl).slice(prefix.length) : String(rawUrl || "");
        if (/^(?:https?:|data:|blob:)/i.test(rest)) {
          return {sourceId: null, tileId: null, url: rest};
        }
        const match = rest.match(/^([^/]+)\/(\d+)\/(\d+)\/(\d+)\/([\s\S]+)$/);
        if (!match) {
          return {sourceId: null, tileId: null, url: rest};
        }
        let sourceId = match[1];
        try {
          sourceId = decodeURIComponent(match[1]);
        } catch {
          // Keep raw segment if malformed.
        }
        return {
          sourceId,
          tileId: {z: Number(match[2]), x: Number(match[3]), y: Number(match[4])},
          url: match[5],
        };
      }

      function makeTargetKey(sourceId, tileId, url) {
        if (sourceId && tileId) {
          return `${sourceId}:${tileId.z}/${tileId.x}/${tileId.y}`;
        }
        return url;
      }

      function originOf(url) {
        try {
          return new URL(url).origin;
        } catch {
          return "";
        }
      }

      function trackWrite(promise) {
        pendingWrites.add(promise);
        promise.finally(() => pendingWrites.delete(promise));
        return promise;
      }

      function database() {
        if (!opening) {
          opening = new Promise(resolve => {
            try {
              if (typeof indexedDB === "undefined" || !indexedDB) {
                resolve(null);
                return;
              }
              const request = indexedDB.open(dbName, 3);
              request.onupgradeneeded = event => {
                const db = request.result;
                const tx = request.transaction;
                let tiles;
                if (!db.objectStoreNames.contains("tiles")) {
                  tiles = db.createObjectStore("tiles", {keyPath: "url"});
                } else {
                  tiles = tx.objectStore("tiles");
                }
                if (!tiles.indexNames.contains("saved")) tiles.createIndex("saved", "saved");
                if (!tiles.indexNames.contains("lastUsed")) tiles.createIndex("lastUsed", "lastUsed");

                let meta;
                if (!db.objectStoreNames.contains("meta")) {
                  meta = db.createObjectStore("meta", {keyPath: "key"});
                } else {
                  meta = tx.objectStore("meta");
                }

                if (event.oldVersion === 1) {
                  // Version 1 could treat an age-hidden CDN response as fresh.
                  tiles.clear();
                  meta.put({key: "stats", totalBytes: 0, entryCount: 0, lastUsed: 0});
                } else if (event.oldVersion === 2) {
                  let totalBytes = 0;
                  let entryCount = 0;
                  let maxLastUsed = 0;
                  const cursorReq = tiles.openCursor();
                  cursorReq.onsuccess = () => {
                    const cursor = cursorReq.result;
                    if (!cursor) {
                      meta.put({key: "stats", totalBytes, entryCount, lastUsed: maxLastUsed});
                      return;
                    }
                    const record = cursor.value || {};
                    const size = record.blob && Number.isFinite(record.blob.size) ? record.blob.size : 0;
                    const saved = Number.isFinite(record.saved) ? record.saved : 0;
                    record.size = size;
                    record.lastUsed = Number.isFinite(record.lastUsed) ? record.lastUsed : saved;
                    record.revalidatedAt = Number.isFinite(record.revalidatedAt) ? record.revalidatedAt : saved;
                    if (record.legacy === undefined) record.legacy = true;
                    totalBytes += size;
                    entryCount += 1;
                    if (record.lastUsed > maxLastUsed) maxLastUsed = record.lastUsed;
                    cursor.update(record);
                    cursor.continue();
                  };
                } else if (event.oldVersion === 0) {
                  meta.put({key: "stats", totalBytes: 0, entryCount: 0, lastUsed: 0});
                }
              };
              request.onsuccess = () => {
                const db = request.result;
                db.onversionchange = () => {
                  try { db.close(); } catch {}
                  if (opening) opening = null;
                };
                db.onclose = () => {
                  if (opening) opening = null;
                };
                resolve(db);
              };
              request.onerror = request.onblocked = () => resolve(null);
            } catch {
              resolve(null);
            }
          });
        }
        return opening;
      }

      function recordByteSize(record) {
        if (!record) return 0;
        if (record.blob && Number.isFinite(record.blob.size)) return record.blob.size;
        return Number.isFinite(record.size) ? Math.max(0, record.size) : 0;
      }

      function loadVerifiedStats(tiles, meta, callback) {
        const statsReq = meta.get("stats");
        const countReq = tiles.count();
        let statsDone = false;
        let countDone = false;
        let statsVal;
        let countVal = 0;

        function maybeFinish() {
          if (!statsDone || !countDone) return;
          if (
            statsVal &&
            Number.isFinite(statsVal.totalBytes) &&
            statsVal.totalBytes >= 0 &&
            statsVal.entryCount === countVal
          ) {
            callback({
              key: "stats",
              totalBytes: statsVal.totalBytes,
              entryCount: statsVal.entryCount,
              lastUsed: Number.isFinite(statsVal.lastUsed) ? statsVal.lastUsed : 0,
            });
            return;
          }
          // Reconcile stats from the tiles store when uninitialized or after
          // external seeding in tests.
          let totalBytes = 0;
          let entryCount = 0;
          let maxLastUsed = 0;
          const cursorReq = tiles.openCursor();
          cursorReq.onsuccess = () => {
            const cursor = cursorReq.result;
            if (!cursor) {
              const healed = {key: "stats", totalBytes, entryCount, lastUsed: maxLastUsed};
              meta.put(healed);
              callback(healed);
              return;
            }
            const rec = cursor.value || {};
            const size = recordByteSize(rec);
            let changed = false;
            if (!Number.isFinite(rec.size)) {
              rec.size = size;
              changed = true;
            }
            if (!Number.isFinite(rec.lastUsed)) {
              rec.lastUsed = Number.isFinite(rec.saved) ? rec.saved : 0;
              changed = true;
            }
            if (changed) cursor.update(rec);
            totalBytes += size;
            entryCount += 1;
            if (rec.lastUsed > maxLastUsed) maxLastUsed = rec.lastUsed;
            cursor.continue();
          };
        }

        statsReq.onsuccess = () => { statsVal = statsReq.result; statsDone = true; maybeFinish(); };
        statsReq.onerror = () => { statsVal = null; statsDone = true; maybeFinish(); };
        countReq.onsuccess = () => { countVal = countReq.result || 0; countDone = true; maybeFinish(); };
        countReq.onerror = () => { countVal = 0; countDone = true; maybeFinish(); };
      }

      async function lookup(url) {
        const db = await database();
        if (!db) return null;
        return new Promise(resolve => {
          try {
            const req = db.transaction("tiles", "readonly").objectStore("tiles").get(url);
            req.onsuccess = () => resolve(req.result || null);
            req.onerror = () => resolve(null);
          } catch {
            resolve(null);
          }
        });
      }

      function flushPendingTouches() {
        if (touchFlushTimer !== null) {
          clearTimeout(touchFlushTimer);
          touchFlushTimer = null;
        }
        if (pendingTouchUrls.size === 0) return Promise.resolve();
        const urls = Array.from(pendingTouchUrls);
        pendingTouchUrls.clear();
        return trackWrite((async () => {
          const db = await database();
          if (!db) return;
          await new Promise(resolve => {
            try {
              const tx = db.transaction(["tiles", "meta"], "readwrite");
              const tiles = tx.objectStore("tiles");
              const meta = tx.objectStore("meta");
              tx.oncomplete = () => resolve();
              tx.onerror = tx.onabort = () => resolve();
              loadVerifiedStats(tiles, meta, stats => {
                let stamp = Math.max(Date.now(), (stats.lastUsed || 0) + 1);
                let pendingGets = urls.length;
                let updated = false;
                for (const url of urls) {
                  const req = tiles.get(url);
                  req.onsuccess = () => {
                    const existing = req.result;
                    if (existing) {
                      existing.lastUsed = stamp;
                      stats.lastUsed = Math.max(stats.lastUsed || 0, stamp);
                      stamp += 1;
                      tiles.put(existing);
                      updated = true;
                    }
                    pendingGets -= 1;
                    if (pendingGets === 0 && updated) meta.put(stats);
                  };
                  req.onerror = () => {
                    pendingGets -= 1;
                    if (pendingGets === 0 && updated) meta.put(stats);
                  };
                }
              });
            } catch {
              resolve();
            }
          });
        })());
      }

      function touchTile(url) {
        pendingTouchUrls.delete(url);
        pendingTouchUrls.add(url);
        if (touchFlushTimer === null) {
          touchFlushTimer = setTimeout(() => {
            touchFlushTimer = null;
            flushPendingTouches();
          }, 80);
        }
      }

      function storeTile(url, entry) {
        flushPendingTouches();
        return trackWrite((async () => {
          const db = await database();
          if (!db) return false;
          return new Promise(resolve => {
            try {
              const tx = db.transaction(["tiles", "meta"], "readwrite");
              const tiles = tx.objectStore("tiles");
              const meta = tx.objectStore("meta");
              let stored = false;
              tx.oncomplete = () => resolve(stored);
              tx.onerror = tx.onabort = () => resolve(false);

              loadVerifiedStats(tiles, meta, stats => {
                const existingReq = tiles.get(url);
                existingReq.onsuccess = () => {
                  const existing = existingReq.result || null;
                  const existingSize = recordByteSize(existing);

                  if (!entry || !entry.blob) {
                    if (existing) {
                      tiles.delete(url);
                      stats.totalBytes = Math.max(0, stats.totalBytes - existingSize);
                      stats.entryCount = Math.max(0, stats.entryCount - 1);
                      meta.put(stats);
                    }
                    stored = false;
                    return;
                  }

                  const newSize = Number.isFinite(entry.blob.size) ? entry.blob.size : 0;
                  if (newSize > maxCacheBytes) {
                    if (existing) {
                      tiles.delete(url);
                      stats.totalBytes = Math.max(0, stats.totalBytes - existingSize);
                      stats.entryCount = Math.max(0, stats.entryCount - 1);
                      meta.put(stats);
                    }
                    stored = false;
                    return;
                  }

                  const stamp = Math.max(Date.now(), (stats.lastUsed || 0) + 1);
                  const preserveLastUsed = Boolean(entry.preserveLastUsed);
                  const record = Object.assign({}, entry, {
                    url,
                    size: newSize,
                    lastUsed: (preserveLastUsed && existing && Number.isFinite(existing.lastUsed))
                      ? existing.lastUsed
                      : stamp,
                  });
                  delete record.preserveLastUsed;

                  tiles.put(record);
                  stats.totalBytes = Math.max(0, stats.totalBytes - existingSize + newSize);
                  stats.entryCount = stats.entryCount + (existing ? 0 : 1);
                  stats.lastUsed = Math.max(stats.lastUsed || 0, record.lastUsed);
                  stored = true;

                  if (stats.totalBytes <= maxCacheBytes) {
                    meta.put(stats);
                    return;
                  }

                  const evictReq = tiles.index("lastUsed").openCursor();
                  evictReq.onsuccess = () => {
                    const cursor = evictReq.result;
                    if (!cursor || stats.totalBytes <= maxCacheBytes) {
                      meta.put(stats);
                      return;
                    }
                    if (cursor.primaryKey === url) {
                      cursor.continue();
                      return;
                    }
                    const victimSize = recordByteSize(cursor.value);
                    cursor.delete();
                    stats.totalBytes = Math.max(0, stats.totalBytes - victimSize);
                    stats.entryCount = Math.max(0, stats.entryCount - 1);
                    if (stats.totalBytes > maxCacheBytes) {
                      cursor.continue();
                    } else {
                      meta.put(stats);
                    }
                  };
                };
              });
            } catch {
              resolve(false);
            }
          });
        })());
      }

      async function getCacheStats() {
        await flushPendingTouches();
        const db = await database();
        if (!db) return {totalBytes: 0, entryCount: 0, maxCacheBytes};
        return new Promise(resolve => {
          try {
            const tx = db.transaction(["tiles", "meta"], "readwrite");
            loadVerifiedStats(tx.objectStore("tiles"), tx.objectStore("meta"), stats => {
              resolve({
                totalBytes: stats.totalBytes,
                entryCount: stats.entryCount,
                lastUsed: stats.lastUsed,
                maxCacheBytes,
              });
            });
          } catch {
            resolve({totalBytes: 0, entryCount: 0, maxCacheBytes});
          }
        });
      }

      function parseCacheControl(headerValue) {
        const map = new Map();
        const raw = String(headerValue || "");
        let token = "";
        let inQuotes = false;
        const parts = [];
        for (let i = 0; i < raw.length; i++) {
          const ch = raw[i];
          if (ch === '"') inQuotes = !inQuotes;
          if (ch === "," && !inQuotes) {
            parts.push(token);
            token = "";
          } else {
            token += ch;
          }
        }
        if (token) parts.push(token);
        for (const part of parts) {
          const trimmed = part.trim();
          if (!trimmed) continue;
          const eq = trimmed.indexOf("=");
          if (eq < 0) {
            map.set(trimmed.toLowerCase(), true);
          } else {
            const name = trimmed.slice(0, eq).trim().toLowerCase();
            let val = trimmed.slice(eq + 1).trim();
            if (val.startsWith('"') && val.endsWith('"') && val.length >= 2) {
              val = val.slice(1, -1);
            }
            map.set(name, val);
          }
        }
        return map;
      }

      function parseNonNegativeSeconds(value) {
        if (typeof value !== "string" || !/^\d+$/.test(value)) return null;
        return Number(value);
      }

      function parseCaptureDateValue(raw) {
        if (typeof raw !== "string") return null;
        const text = raw.trim();
        if (!text || text.toLowerCase() === "default") return null;

        let match = text.match(/^(\d{4})$/);
        if (match) {
          const year = Number(match[1]);
          if (year < 1900 || year > 2999) return null;
          return {
            start: Date.UTC(year, 0, 1, 0, 0, 0, 0),
            end: Date.UTC(year + 1, 0, 1, 0, 0, 0, 0) - 1,
            raw: text,
          };
        }

        match = text.match(/^(\d{4})-(\d{2})$/);
        if (match) {
          const year = Number(match[1]);
          const month = Number(match[2]);
          if (year < 1900 || year > 2999 || month < 1 || month > 12) return null;
          return {
            start: Date.UTC(year, month - 1, 1, 0, 0, 0, 0),
            end: Date.UTC(year, month, 1, 0, 0, 0, 0) - 1,
            raw: text,
          };
        }

        match = text.match(/^(\d{4})-(\d{2})-(\d{2})$/);
        if (match) {
          const year = Number(match[1]);
          const month = Number(match[2]);
          const day = Number(match[3]);
          const check = new Date(Date.UTC(year, month - 1, day));
          if (
            check.getUTCFullYear() !== year ||
            check.getUTCMonth() !== month - 1 ||
            check.getUTCDate() !== day
          ) {
            return null;
          }
          return {
            start: Date.UTC(year, month - 1, day, 0, 0, 0, 0),
            end: Date.UTC(year, month - 1, day + 1, 0, 0, 0, 0) - 1,
            raw: text,
          };
        }

        match = text.match(/^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2}):(\d{2})(?:\.\d+)?(Z|[+-]\d{2}:?\d{2})$/i);
        if (match) {
          const year = Number(match[1]);
          const month = Number(match[2]);
          const day = Number(match[3]);
          const hour = Number(match[4]);
          const minute = Number(match[5]);
          const second = Number(match[6]);
          const check = new Date(Date.UTC(year, month - 1, day));
          if (
            check.getUTCFullYear() !== year ||
            check.getUTCMonth() !== month - 1 ||
            check.getUTCDate() !== day ||
            hour > 23 || minute > 59 || second > 59
          ) {
            return null;
          }
          const ts = Date.parse(text);
          if (!Number.isFinite(ts)) return null;
          return {start: ts, end: ts, raw: text};
        }

        return null;
      }

      function parseCaptureDate(headers) {
        if (!headers) return null;
        const headerNames = [
          "x-imagery-acquisition-date",
          "x-acquisition-date",
          "x-capture-date",
          "x-imagery-capture-date",
          "layer-time-actual",
        ];
        for (const name of headerNames) {
          const parsed = parseCaptureDateValue(headers.get(name));
          if (parsed) return parsed;
        }
        return null;
      }

      function compareCaptureDates(incoming, cached) {
        if (!incoming || !cached) return null;
        if (
          !Number.isFinite(incoming.start) || !Number.isFinite(incoming.end) ||
          !Number.isFinite(cached.start) || !Number.isFinite(cached.end)
        ) {
          return null;
        }
        if (incoming.start > cached.end) return 1;
        if (incoming.end < cached.start) return -1;
        return 0;
      }

      function varyContainsStar(varyValue) {
        if (!varyValue) return false;
        return String(varyValue).split(",").some(part => part.trim() === "*");
      }

      function cacheEntry(url, blob, response, requestedAt, existing = null, options = {}) {
        const headers = response.headers;
        const storedPolicy = options.notModified ? existing?.policyHeaders : null;
        const policyHeaders = {
          control: headers.get("cache-control") ?? storedPolicy?.control ?? null,
          expires: headers.get("expires") ?? storedPolicy?.expires ?? null,
          pragma: headers.get("pragma") ?? storedPolicy?.pragma ?? null,
        };
        const cc = parseCacheControl(policyHeaders.control);
        const pragma = (policyHeaders.pragma || "").toLowerCase();
        if (cc.has("no-store") || varyContainsStar(headers.get("vary")) || !blob || blob.size > maxCacheBytes) {
          return null;
        }
        const now = Date.now();
        const noCache = cc.has("no-cache") || (!policyHeaders.control && pragma.includes("no-cache"));
        const mustRevalidate = cc.has("must-revalidate");

        const maxAgeSeconds = parseNonNegativeSeconds(cc.get("max-age"));
        let expires = Date.parse(policyHeaders.expires);
        if (maxAgeSeconds !== null) {
          // Date and Age can both be hidden by CORS, even for a near-expired
          // CDN or HTTP-cache hit. Let Chromium decide freshness in that case.
          const originDate = Date.parse(headers.get("date"));
          const ageHeader = headers.get("age");
          const ageVisible = ageHeader !== null || response.type !== "cors";
          const ageSeconds = Number(ageHeader);
          const lifetime = maxAgeSeconds * 1000;
          expires = ageVisible && Number.isFinite(originDate) && Number.isFinite(ageSeconds)
            ? Math.min(originDate + lifetime, requestedAt + lifetime - ageSeconds * 1000)
            : (ageVisible && response.type !== "cors" ? requestedAt + lifetime : NaN);
        }

        const freshUntil = noCache ? 0 : (Number.isFinite(expires) ? expires : 0);

        const swrSeconds = parseNonNegativeSeconds(cc.get("stale-while-revalidate"));
        const sieSeconds = parseNonNegativeSeconds(cc.get("stale-if-error"));

        let staleWhileRevalidateLimit = null;
        if (noCache || mustRevalidate) {
          staleWhileRevalidateLimit = 0;
        } else if (swrSeconds !== null) {
          staleWhileRevalidateLimit = Number.isFinite(expires) ? expires + swrSeconds * 1000 : 0;
        } else if (sieSeconds !== null) {
          // stale-if-error alone restricts stale reuse to error fallback, not normal display.
          staleWhileRevalidateLimit = 0;
        }

        let staleIfErrorLimit = null;
        if (noCache || mustRevalidate) {
          staleIfErrorLimit = 0;
        } else if (sieSeconds !== null) {
          staleIfErrorLimit = Number.isFinite(expires) ? expires + sieSeconds * 1000 : 0;
        } else if (swrSeconds !== null) {
          staleIfErrorLimit = staleWhileRevalidateLimit;
        }

        const keepSaved = Boolean(options.keepSaved && existing && Number.isFinite(existing.saved));
        const etag = headers.get("etag") || (options.notModified ? existing?.etag || null : null);
        const lastModified = headers.get("last-modified")
          || (options.notModified ? existing?.lastModified || null : null);
        const captureDate = parseCaptureDate(headers)
          || (options.notModified || options.inheritCaptureDate ? existing?.captureDate || null : null);

        return {
          url,
          blob,
          size: blob.size,
          saved: keepSaved ? existing.saved : now,
          revalidatedAt: now,
          freshUntil,
          staleWhileRevalidateLimit,
          staleIfErrorLimit,
          noCache,
          mustRevalidate,
          policyHeaders,
          etag,
          lastModified,
          captureDate,
          legacy: false,
          preserveLastUsed: Boolean(options.preserveLastUsed),
        };
      }

      function mergeNotModifiedEntry(url, existing, response, requestedAt) {
        const headers = response.headers;
        const rawControl = headers.get("cache-control");
        const cc = parseCacheControl(rawControl);
        if (cc.has("no-store") || varyContainsStar(headers.get("vary"))) {
          return null;
        }
        // Old records lack the raw directives. A partial 304 must leave their
        // parsed policy intact until the server supplies Cache-Control again.
        const hasPartialPolicy = headers.has("expires") || headers.has("pragma");
        if (headers.has("cache-control") || (existing.policyHeaders && hasPartialPolicy)) {
          return cacheEntry(url, existing.blob, response, requestedAt, existing, {
            keepSaved: true,
            preserveLastUsed: true,
            notModified: true,
          });
        }
        return Object.assign({}, existing, {
          url,
          revalidatedAt: Date.now(),
          noCache: existing.noCache || (headers.get("pragma") || "").toLowerCase().includes("no-cache"),
          etag: headers.get("etag") || existing.etag || null,
          lastModified: headers.get("last-modified") || existing.lastModified || null,
          captureDate: parseCaptureDate(headers) || existing.captureDate || null,
          preserveLastUsed: true,
        });
      }

      function isFresh(entry, now = Date.now()) {
        return Boolean(entry && entry.blob && !entry.noCache && Number.isFinite(entry.freshUntil) && entry.freshUntil > now);
      }

      function tileResult(image, entry = null, now = Date.now()) {
        let reloadAt = 0;
        if (isFresh(entry, now)) {
          reloadAt = entry.freshUntil;
        } else if (canServeStale(entry, now)) {
          const checkAt = (entry.revalidatedAt || entry.saved || 0) + recheckIntervalMs;
          const nextCheck = checkAt > now ? checkAt : now + Math.max(recheckIntervalMs, errorBackoffMs);
          const staleLimit = entry.legacy ? entry.staleUntil : entry.staleWhileRevalidateLimit;
          reloadAt = Math.min(nextCheck, staleLimit ?? Infinity);
        }
        // MapLibre keeps a tile's previous expiry if the protocol omits it.
        // An epoch timestamp clears the timer; a future timestamp replaces it.
        const expiry = reloadAt ? Math.max(reloadAt, now + 1000) : 0;
        return {data: image, expires: new Date(expiry).toUTCString()};
      }

      function canServeStale(entry, now = Date.now()) {
        if (!entry || !entry.blob || entry.noCache || entry.mustRevalidate) return false;
        if (entry.legacy) {
          return Number.isFinite(entry.staleUntil) && entry.staleUntil > now;
        }
        if (entry.staleWhileRevalidateLimit !== null && entry.staleWhileRevalidateLimit !== undefined) {
          return Number.isFinite(entry.staleWhileRevalidateLimit) && entry.staleWhileRevalidateLimit > now;
        }
        return true;
      }

      function canUseStaleOnError(entry, now = Date.now()) {
        if (!entry || !entry.blob || entry.noCache || entry.mustRevalidate) return false;
        if (entry.legacy) {
          return Number.isFinite(entry.staleUntil) && entry.staleUntil > now;
        }
        if (entry.staleIfErrorLimit !== null && entry.staleIfErrorLimit !== undefined) {
          return Number.isFinite(entry.staleIfErrorLimit) && entry.staleIfErrorLimit > now;
        }
        return true;
      }

      function parseRetryAfterMs(response) {
        const after = response?.headers.get("retry-after");
        if (!after) return null;
        const delay = /^\d+$/.test(after.trim())
          ? Number(after.trim()) * 1000
          : Date.parse(after) - Date.now();
        return Number.isFinite(delay) ? Math.max(0, delay) : null;
      }

      function recordRateLimitBackoff(url, response) {
        const origin = originOf(url);
        const parsed = parseRetryAfterMs(response);
        const backoff = parsed !== null
          ? Math.min(300000, Math.max(1000, parsed))
          : rateLimitBackoffMs;
        if (origin) originBackoffUntil.set(origin, Date.now() + backoff);
      }

      function recordUrlErrorBackoff(url) {
        const prev = urlBackoff.get(url);
        const count = prev ? prev.count + 1 : 0;
        const wait = Math.min(300000, errorBackoffMs * (2 ** Math.min(count, 4)));
        urlBackoff.set(url, {count, until: Date.now() + wait});
      }

      function clearBackoff(url) {
        urlBackoff.delete(url);
      }

      function isBackedOff(url, now = Date.now()) {
        const origin = originOf(url);
        if (origin && (originBackoffUntil.get(origin) || 0) > now) return true;
        const entry = urlBackoff.get(url);
        return Boolean(entry && entry.until > now);
      }

      function retryDelay(response, attempt, error) {
        if (!response && error && error.name === "TimeoutError") return null;
        if (response && ![408, 429, 500, 502, 503, 504].includes(response.status)) return null;
        const delay = parseRetryAfterMs(response);
        if (delay !== null) {
          return delay <= 3000 ? delay : null;
        }
        // CORS may hide the provider's Retry-After. Don't turn a rate limit
        // into a burst of retries unless the provider permits a short wait.
        if (response?.status === 429) return null;
        return attempt === 0 ? 300 : 900;
      }

      async function waitForRetry(delay, signal) {
        await new Promise((resolve, reject) => {
          const abort = () => { clearTimeout(timer); reject(signal.reason); };
          const timer = setTimeout(() => {
            signal.removeEventListener("abort", abort);
            resolve();
          }, delay);
          signal.addEventListener("abort", abort, {once: true});
          if (signal.aborted) abort();
        });
      }

      async function blobsEqual(a, b) {
        if (!a || !b) return false;
        if (a.size !== b.size) return false;
        const [bufA, bufB] = await Promise.all([a.arrayBuffer(), b.arrayBuffer()]);
        const bytesA = new Uint8Array(bufA);
        const bytesB = new Uint8Array(bufB);
        for (let i = 0; i < bytesA.length; i++) {
          if (bytesA[i] !== bytesB[i]) return false;
        }
        return true;
      }

      function tileLonLatBounds(tileId) {
        const n = 2 ** tileId.z;
        const west = (tileId.x / n) * 360 - 180;
        const east = ((tileId.x + 1) / n) * 360 - 180;
        const latRadN = Math.atan(Math.sinh(Math.PI * (1 - (2 * tileId.y) / n)));
        const latRadS = Math.atan(Math.sinh(Math.PI * (1 - (2 * (tileId.y + 1)) / n)));
        return {
          west,
          east,
          north: (latRadN * 180) / Math.PI,
          south: (latRadS * 180) / Math.PI,
        };
      }

      function countMatchingInViewTiles(mapRef, sourceId, tileId) {
        const manager = mapRef?.style?.tileManagers?.[sourceId];
        const inView = manager?._inViewTiles;
        if (!inView || typeof inView.getAllIds !== "function") return null;
        let matches = 0;
        for (const id of inView.getAllIds()) {
          const tile = inView.getTileById(id);
          const canon = tile?.tileID?.canonical;
          if (canon && canon.z === tileId.z && canon.x === tileId.x && canon.y === tileId.y) {
            matches += 1;
          }
        }
        return matches;
      }

      function isTileInViewport(mapRef, sourceId, tileId) {
        if (!mapRef || mapRef._removed) return false;
        if (typeof mapRef.getSource === "function" && !mapRef.getSource(sourceId)) return false;
        const inViewCount = countMatchingInViewTiles(mapRef, sourceId, tileId);
        if (inViewCount !== null) return inViewCount > 0;
        if (typeof mapRef.getBounds === "function") {
          const bounds = mapRef.getBounds();
          const tileBounds = tileLonLatBounds(tileId);
          return !(
            tileBounds.east < bounds.getWest() ||
            tileBounds.west > bounds.getEast() ||
            tileBounds.north < bounds.getSouth() ||
            tileBounds.south > bounds.getNorth()
          );
        }
        return true;
      }

      function ensureMapListeners(mapRef) {
        if (!mapRef || boundMaps.has(mapRef) || typeof mapRef.on !== "function") return;
        boundMaps.add(mapRef);
        const onViewStart = () => {
          pruneRevalidations();
        };
        const onViewEnd = () => {
          pruneRevalidations();
          flushDeferredRefreshes();
          queueMicrotask(drainRevalidationQueue);
        };
        mapRef.on("movestart", onViewStart);
        mapRef.on("zoomstart", onViewStart);
        mapRef.on("moveend", onViewEnd);
        mapRef.on("zoomend", onViewEnd);
      }

      function recordVisibleTarget(url, sourceId, tileId) {
        if (!sourceId || !tileId) return;
        const mapRef = currentMap();
        if (!mapRef) return;
        ensureMapListeners(mapRef);
        let targets = visibleTargets.get(url);
        if (!targets) {
          targets = new Map();
          visibleTargets.set(url, targets);
        }
        const key = makeTargetKey(sourceId, tileId, url);
        targets.set(key, {sourceId, tileId, mapRef});
      }

      function pruneVisibleTargets(url) {
        const targets = visibleTargets.get(url);
        if (!targets) return [];
        const activeMap = currentMap();
        const valid = [];
        for (const [key, target] of targets.entries()) {
          if (
            disposed ||
            !isImageryActive() ||
            !activeMap ||
            target.mapRef !== activeMap ||
            !isTileInViewport(activeMap, target.sourceId, target.tileId)
          ) {
            targets.delete(key);
          } else {
            valid.push([key, target]);
          }
        }
        if (targets.size === 0) visibleTargets.delete(url);
        return valid;
      }

      function isUrlStillNeeded(url) {
        if (disposed || !isImageryActive()) return false;
        const targets = visibleTargets.get(url);
        if (!targets || targets.size === 0) {
          // Direct protocol callers without a MapLibre instance do not register map targets.
          return !currentMap();
        }
        return pruneVisibleTargets(url).length > 0;
      }

      function broadcastTileChange(url, kind) {
        if (!channel || disposed) return;
        try {
          channel.postMessage({type: "tile-changed", url, kind});
        } catch {
          // Ignore closed channel errors.
        }
      }

      function refreshVisibleTargets(url, kind, transientBlob = null) {
        if (disposed || !isImageryActive()) return;
        const activeMap = currentMap();
        if (!activeMap || activeMap._removed || typeof activeMap.refreshTiles !== "function") return;
        if (activeMap.isMoving?.() || activeMap.isZooming?.()) {
          deferredRefreshes.set(url, {kind, blob: transientBlob});
          return;
        }
        const validTargets = pruneVisibleTargets(url);
        for (const [targetKey, target] of validTargets) {
          const remaining = Math.max(1, countMatchingInViewTiles(activeMap, target.sourceId, target.tileId) || 1);
          pendingRefreshes.set(targetKey, {
            kind,
            url,
            blob: transientBlob,
            remaining,
            createdAt: Date.now(),
          });
          try {
            activeMap.refreshTiles(target.sourceId, [target.tileId]);
            if (typeof activeMap.triggerRepaint === "function") activeMap.triggerRepaint();
          } catch {
            pendingRefreshes.delete(targetKey);
          }
        }
      }

      function flushDeferredRefreshes() {
        if (disposed || !isImageryActive() || deferredRefreshes.size === 0) return;
        const activeMap = currentMap();
        if (activeMap && (activeMap.isMoving?.() || activeMap.isZooming?.())) return;
        const pending = Array.from(deferredRefreshes.entries());
        deferredRefreshes.clear();
        for (const [url, item] of pending) {
          refreshVisibleTargets(url, item.kind, item.blob);
        }
      }

      function pruneRevalidations() {
        for (let i = revalidationQueue.length - 1; i >= 0; i -= 1) {
          const item = revalidationQueue[i];
          if (!isUrlStillNeeded(item.url)) {
            revalidationQueue.splice(i, 1);
            queuedUrls.delete(item.url);
          }
        }
        for (const entry of inFlightRevalidations.values()) {
          if (!entry.aborted && !isUrlStillNeeded(entry.url)) {
            entry.aborted = true;
            try { entry.controller.abort(); } catch {}
          }
        }
      }

      async function fetchWithOptionalValidators(url, baseHeaders, cached, cacheMode, signal) {
        const origin = originOf(url);
        const canTryValidators = Boolean(
          cached &&
          (cached.etag || cached.lastModified) &&
          (!origin || !noCorsValidators.has(origin))
        );
        const buildHeaders = includeValidators => {
          const headers = new Headers(baseHeaders || undefined);
          if (includeValidators && cached) {
            if (cached.etag) headers.set("If-None-Match", cached.etag);
            if (cached.lastModified) headers.set("If-Modified-Since", cached.lastModified);
          }
          return headers;
        };

        if (canTryValidators) {
          try {
            return await fetch(url, {
              signal,
              credentials: "omit",
              headers: buildHeaders(true),
              cache: cacheMode,
            });
          } catch (error) {
            if (signal && signal.aborted) throw error;
            // Cross-origin servers that reject If-None-Match / If-Modified-Since
            // during CORS preflight cause fetch() to throw TypeError.
            if (origin) noCorsValidators.add(origin);
          }
        }

        return fetch(url, {
          signal,
          credentials: "omit",
          headers: buildHeaders(false),
          cache: cacheMode,
        });
      }

      async function withCrossPageLock(url, work) {
        try {
          if (typeof navigator !== "undefined" && navigator.locks && typeof navigator.locks.request === "function") {
            return await navigator.locks.request(
              `sle-revalidate:${dbName}:${url}`,
              {ifAvailable: true},
              async lock => {
                if (!lock) return {deduplicated: true};
                return await work();
              }
            );
          }
        } catch {
          // Fall back to in-page deduplication if Web Locks is unavailable.
        }
        return await work();
      }

      async function performBackgroundRevalidation(url, initialCached, controller) {
        const signal = controller.signal;
        const timeout = AbortSignal.timeout(fetchTimeoutMs);
        const combinedSignal = AbortSignal.any([signal, timeout]);
        try {
          if (signal.aborted || !isUrlStillNeeded(url)) return;
          const latest = (await lookup(url)) || initialCached;
          if (!latest || !latest.blob || signal.aborted || !isUrlStillNeeded(url)) return;
          const now = Date.now();
          if (isFresh(latest, now)) return;
          if ((latest.revalidatedAt || latest.saved || 0) + recheckIntervalMs > now) return;
          if (isBackedOff(url, now)) return;

          await withCrossPageLock(url, async () => {
            if (signal.aborted || !isUrlStillNeeded(url)) return;
            const current = (await lookup(url)) || latest;
            const checkNow = Date.now();
            if (!current || !current.blob || isFresh(current, checkNow)) return;
            if ((current.revalidatedAt || current.saved || 0) + recheckIntervalMs > checkNow) return;

            const cacheMode = current.freshUntil > 0 && current.freshUntil <= checkNow ? "no-cache" : "default";
            const requestedAt = Date.now();
            let response;
            try {
              response = await fetchWithOptionalValidators(url, null, current, cacheMode, combinedSignal);
            } catch (err) {
              if (!signal.aborted) recordUrlErrorBackoff(url);
              return;
            }
            if (signal.aborted) return;

            if (response.status === 304) {
              clearBackoff(url);
              const merged = mergeNotModifiedEntry(url, current, response, requestedAt);
              await storeTile(url, merged);
              return;
            }

            if (response.status === 404 || response.status === 410) {
              clearBackoff(url);
              await storeTile(url, null);
              broadcastTileChange(url, "removed");
              refreshVisibleTargets(url, "removed");
              return;
            }

            if (response.status === 429) {
              recordRateLimitBackoff(url, response);
              return;
            }

            if (!response.ok) {
              recordUrlErrorBackoff(url);
              return;
            }

            let newBlob;
            try {
              newBlob = await response.blob();
            } catch {
              if (!signal.aborted) recordUrlErrorBackoff(url);
              return;
            }
            if (signal.aborted) return;

            let same = false;
            try {
              same = await blobsEqual(newBlob, current.blob);
            } catch {
              same = false;
            }
            if (signal.aborted) return;

            if (same) {
              clearBackoff(url);
              const updatedMeta = cacheEntry(url, current.blob, response, requestedAt, current, {
                keepSaved: true,
                preserveLastUsed: true,
                inheritCaptureDate: true,
              });
              await storeTile(url, updatedMeta);
              return;
            }

            let decoded;
            try {
              decoded = await createImageBitmap(newBlob);
            } catch {
              recordUrlErrorBackoff(url);
              return;
            } finally {
              if (decoded && typeof decoded.close === "function") {
                try { decoded.close(); } catch {}
              }
            }
            if (signal.aborted) return;

            const incomingCapture = parseCaptureDate(response.headers);
            const dateCmp = compareCaptureDates(incomingCapture, current.captureDate);
            if (dateCmp === -1) {
              clearBackoff(url);
              const kept = Object.assign({}, current, {
                revalidatedAt: Date.now(),
                legacy: false,
                preserveLastUsed: true,
              });
              await storeTile(url, kept);
              return;
            }

            clearBackoff(url);
            const nextEntry = cacheEntry(url, newBlob, response, requestedAt);
            const stored = await storeTile(url, nextEntry);
            if (signal.aborted) return;
            if (stored) {
              broadcastTileChange(url, "updated");
            } else if (!nextEntry) {
              broadcastTileChange(url, "refetch");
            }
            // A response requiring validation can be drawn by the page that
            // just fetched it. Peers must follow the normal cache policy.
            const reusable = stored && (isFresh(nextEntry) || canServeStale(nextEntry));
            refreshVisibleTargets(url, "updated", reusable ? null : newBlob);
          });
        } catch {
          if (!signal.aborted) recordUrlErrorBackoff(url);
        }
      }

      function drainRevalidationQueue() {
        const activeMap = currentMap();
        if (activeMap && (activeMap.isMoving?.() || activeMap.isZooming?.())) return;
        while (
          !disposed &&
          activeForegroundFetches === 0 &&
          activeRevalidations < maxConcurrentRevalidations &&
          revalidationQueue.length > 0
        ) {
          const item = revalidationQueue.shift();
          queuedUrls.delete(item.url);
          const existing = inFlightRevalidations.get(item.url);
          if (existing && !existing.aborted) continue;
          if (!isUrlStillNeeded(item.url)) continue;

          const controller = new AbortController();
          activeRevalidations += 1;
          const run = performBackgroundRevalidation(item.url, item.cached, controller).finally(() => {
            if (inFlightRevalidations.get(item.url)?.controller === controller) {
              inFlightRevalidations.delete(item.url);
            }
            activeRevalidations = Math.max(0, activeRevalidations - 1);
            drainRevalidationQueue();
          });
          inFlightRevalidations.set(item.url, {url: item.url, promise: run, controller, aborted: false});
        }
      }

      function scheduleBackgroundRevalidation(url, cached) {
        if (disposed || !isImageryActive()) return;
        const now = Date.now();
        if (isBackedOff(url, now)) return;
        const lastChecked = Number.isFinite(cached.revalidatedAt) ? cached.revalidatedAt : (cached.saved || 0);
        if (lastChecked + recheckIntervalMs > now) return;
        const existing = inFlightRevalidations.get(url);
        if ((existing && !existing.aborted) || queuedUrls.has(url)) return;
        queuedUrls.add(url);
        revalidationQueue.push({url, cached});
        queueMicrotask(drainRevalidationQueue);
      }

      function resetTransientState() {
        revalidationQueue.length = 0;
        queuedUrls.clear();
        for (const entry of inFlightRevalidations.values()) {
          entry.aborted = true;
          try { entry.controller.abort(); } catch {}
        }
        inFlightRevalidations.clear();
        visibleTargets.clear();
        pendingRefreshes.clear();
        deferredRefreshes.clear();
      }

      cancelImageryRevalidations = () => {
        resetTransientState();
      };

      const onUnload = () => {
        flushPendingTouches();
        disposed = true;
        resetTransientState();
        if (channel) {
          try { channel.close(); } catch {}
          channel = null;
        }
      };
      if (typeof window !== "undefined" && typeof window.addEventListener === "function") {
        window.addEventListener("pagehide", onUnload);
        window.addEventListener("beforeunload", onUnload);
      }

      function consumePendingRefresh(targetKey) {
        const token = pendingRefreshes.get(targetKey);
        if (!token) return null;
        if (Date.now() - token.createdAt > 30000) {
          pendingRefreshes.delete(targetKey);
          return null;
        }
        token.remaining -= 1;
        if (token.remaining <= 0) pendingRefreshes.delete(targetKey);
        return token;
      }

      async function decodeCachedBitmap(blob, signal) {
        signal.throwIfAborted();
        let image;
        try {
          image = await createImageBitmap(blob);
        } catch (error) {
          if (signal.aborted || error?.name === "AbortError") throw error;
          return null;
        }
        if (signal.aborted) {
          if (typeof image.close === "function") {
            try { image.close(); } catch {}
          }
          signal.throwIfAborted();
        }
        return image;
      }

      if (typeof window !== "undefined") {
        window.__sloppyImageryLoader = {
          stats: getCacheStats,
          inFlightCount: () =>
            Array.from(inFlightRevalidations.values()).filter(x => !x.aborted).length + revalidationQueue.length,
          async whenIdle() {
            await flushPendingTouches();
            while (true) {
              const inflight = Array.from(inFlightRevalidations.values(), x => x.promise);
              const writes = Array.from(pendingWrites);
              if (!inflight.length && !writes.length && revalidationQueue.length === 0 && pendingTouchUrls.size === 0) break;
              await flushPendingTouches();
              await Promise.allSettled([...inflight, ...writes]);
              await new Promise(r => setTimeout(r, 0));
              if (
                inFlightRevalidations.size === 0 &&
                pendingWrites.size === 0 &&
                revalidationQueue.length === 0 &&
                pendingTouchUrls.size === 0
              ) {
                break;
              }
            }
          },
          cancelRevalidations: () => cancelImageryRevalidations(),
        };
      }

      maplibregl.addProtocol("sle-imagery", async (request, controller) => {
        const {sourceId, tileId, url} = parseProtocolUrl(request.url);
        const targetKey = makeTargetKey(sourceId, tileId, url);
        const signal = controller.signal;
        signal.throwIfAborted();

        const refreshToken = consumePendingRefresh(targetKey);
        if (refreshToken) {
          if (refreshToken.kind === "removed") {
            const err = new Error("Imagery HTTP 404");
            err.status = 404;
            throw err;
          }
          if (refreshToken.kind === "updated") {
            if (refreshToken.blob) {
              const image = await decodeCachedBitmap(refreshToken.blob, signal);
              if (image) {
                recordVisibleTarget(url, sourceId, tileId);
                return tileResult(image);
              }
            }
            const refreshed = await lookup(url);
            signal.throwIfAborted();
            if (isFresh(refreshed) || canServeStale(refreshed)) {
              const image = await decodeCachedBitmap(refreshed.blob, signal);
              if (image) {
                touchTile(url);
                recordVisibleTarget(url, sourceId, tileId);
                return tileResult(image, refreshed);
              }
              storeTile(url, null);
            }
          }
        }

        const refetch = refreshToken?.kind === "refetch";
        let cached = refetch ? null : await lookup(url);
        signal.throwIfAborted();
        const now = Date.now();

        if (cached && (isFresh(cached, now) || canServeStale(cached, now))) {
          const image = await decodeCachedBitmap(cached.blob, signal);
          if (image) {
            touchTile(url);
            recordVisibleTarget(url, sourceId, tileId);
            if (!isFresh(cached, now)) scheduleBackgroundRevalidation(url, cached);
            return tileResult(image, cached, now);
          }
          cached = null;
          storeTile(url, null);
        }

        if (activeForegroundFetches === 0) pruneRevalidations();
        activeForegroundFetches += 1;
        try {
          for (let attempt = 0; ; attempt++) {
            let response;
            try {
              const timeout = AbortSignal.timeout(fetchTimeoutMs);
              const combined = AbortSignal.any([signal, timeout]);
              const requestedAt = Date.now();
              const cacheMode = refetch || attempt > 0
                ? "reload"
                : (cached && cached.freshUntil > 0 && cached.freshUntil <= requestedAt ? "no-cache" : "default");
              response = await fetchWithOptionalValidators(
                url,
                request.headers,
                attempt === 0 ? cached : null,
                cacheMode,
                combined
              );
              if (response.status === 304 && cached && cached.blob) {
                const image = await decodeCachedBitmap(cached.blob, signal);
                if (!image) {
                  cached = null;
                  storeTile(url, null);
                  // The server validated its copy, but we need a new body.
                  continue;
                }
                const merged = mergeNotModifiedEntry(url, cached, response, requestedAt);
                storeTile(url, merged);
                recordVisibleTarget(url, sourceId, tileId);
                return tileResult(image, merged);
              }
              if (response.status === 429) {
                recordRateLimitBackoff(url, response);
              }
              if (!response.ok) {
                const httpError = new Error("Imagery HTTP " + response.status);
                httpError.status = response.status === 410 ? 404 : response.status;
                throw httpError;
              }
              const blob = await response.blob();
              // ArcGIS can return a JSON error document with HTTP 200. Decode
              // before persisting and pass the decoded (possibly transparent)
              // bitmap straight to MapLibre.
              const image = await createImageBitmap(blob);
              if (signal.aborted) {
                if (typeof image.close === "function") {
                  try { image.close(); } catch {}
                }
                signal.throwIfAborted();
              }
              if (cached && cached.blob && cached.captureDate) {
                const incomingCapture = parseCaptureDate(response.headers);
                if (compareCaptureDates(incomingCapture, cached.captureDate) === -1) {
                  const keptImage = await decodeCachedBitmap(cached.blob, signal).catch(error => {
                    image.close();
                    throw error;
                  });
                  if (keptImage) {
                    image.close();
                    const kept = Object.assign({}, cached, {
                      revalidatedAt: Date.now(),
                      legacy: false,
                      preserveLastUsed: false,
                    });
                    storeTile(url, kept);
                    recordVisibleTarget(url, sourceId, tileId);
                    return tileResult(keptImage, kept);
                  }
                }
              }
              const entry = cacheEntry(url, blob, response, requestedAt, cached);
              storeTile(url, entry);
              recordVisibleTarget(url, sourceId, tileId);
              return tileResult(image, entry);
            } catch (error) {
              signal.throwIfAborted();
              const delay = retryDelay(response?.ok ? null : response, attempt, error);
              if (response && [404, 410].includes(response.status)) {
                storeTile(url, null);
                broadcastTileChange(url, "removed");
              }
              if (
                (!response || response.ok || [408, 429, 500, 502, 503, 504].includes(response.status)) &&
                cached &&
                canUseStaleOnError(cached, Date.now())
              ) {
                const image = await decodeCachedBitmap(cached.blob, signal);
                if (image) {
                  touchTile(url);
                  recordVisibleTarget(url, sourceId, tileId);
                  return tileResult(image, cached);
                }
                cached = null;
                storeTile(url, null);
              }
              if (attempt >= 2 || delay === null) throw error;
              await waitForRetry(delay, signal);
            }
          }
        } finally {
          activeForegroundFetches = Math.max(0, activeForegroundFetches - 1);
          if (activeForegroundFetches === 0) queueMicrotask(drainRevalidationQueue);
        }
      });
    }
"""
