"""The browser features MangaFire's request script needs, for a bare V8 isolate.

V8 on its own is only the language: no URLs, text encoding or Web Crypto. This
fills in just what the script uses. Nothing here reaches the network, files or
clock beyond ``Date``. Only the two crypto operations the script performs
(HMAC-SHA256 and AES-GCM decryption) exist, and they protect nothing of ours:
the keys are in the page every visitor receives.
"""

BROWSER_SHIM = r"""
globalThis.window = globalThis.self = globalThis;
globalThis.document = {addEventListener: function () {}, querySelector: function () { return null; }};
globalThis.navigator = {appCodeName: 'Mozilla'};
globalThis.localStorage = globalThis.sessionStorage = {
  getItem: function () { return null; }, setItem: function () {}, removeItem: function () {}};
globalThis.setTimeout = globalThis.setInterval = function () { return 0; };
globalThis.clearTimeout = globalThis.clearInterval = function () {};
globalThis.queueMicrotask = function (run) { Promise.resolve().then(run); };
// Looked up while the script loads, but never called for signing or decoding.
['FormData', 'File', 'FileList', 'XMLHttpRequest', 'Request', 'Headers', 'ReadableStream',
 'AbortController'].forEach(function (name) { globalThis[name] = function () {}; });
globalThis.fetch = function () { throw new Error('no network access'); };
function TextEncoder() {}
TextEncoder.prototype.encode = function (str) {
  var u = unescape(encodeURIComponent(String(str === undefined ? '' : str)));
  var out = new Uint8Array(u.length);
  for (var i = 0; i < u.length; i++) out[i] = u.charCodeAt(i);
  return out;
};
function TextDecoder() {}
TextDecoder.prototype.decode = function (buf) {
  if (!buf) return '';
  var b = buf instanceof Uint8Array ? buf : new Uint8Array(buf.buffer || buf), s = '';
  for (var i = 0; i < b.length; i++) s += String.fromCharCode(b[i]);
  return decodeURIComponent(escape(s));
};
var _B64 = 'ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/';
function btoa(s) {
  s = String(s);
  var out = '', i = 0;
  while (i < s.length) {
    var a = s.charCodeAt(i++), b = s.charCodeAt(i++), c = s.charCodeAt(i++);
    var n = (a << 16) | ((b || 0) << 8) | (c || 0);
    out += _B64[(n >> 18) & 63] + _B64[(n >> 12) & 63] +
      (isNaN(b) ? '=' : _B64[(n >> 6) & 63]) + (isNaN(c) ? '=' : _B64[n & 63]);
  }
  return out;
}
function atob(s) {
  s = String(s).replace(/[^A-Za-z0-9+/]/g, '');
  var out = '', bits = 0, value = 0;
  for (var i = 0; i < s.length; i++) {
    value = (value << 6) | _B64.indexOf(s[i]);
    bits += 6;
    if (bits >= 8) { bits -= 8; out += String.fromCharCode((value >> bits) & 255); }
  }
  return out;
}

globalThis.URLSearchParams = function (init) {
  var pairs = this.pairs = [];
  if (init && init.pairs) init.pairs.forEach(function (p) { pairs.push(p.slice()); });
  else if (init && typeof init === 'object') {
    (Array.isArray(init) ? init : Object.entries(init)).forEach(function (p) {
      pairs.push([String(p[0]), String(p[1])]);
    });
  } else if (init) String(init).replace(/^\?/, '').split('&').forEach(function (part) {
    if (!part) return;
    var at = part.indexOf('=');
    pairs.push((at < 0 ? [part, ''] : [part.slice(0, at), part.slice(at + 1)]).map(function (t) {
      return decodeURIComponent(t.replace(/\+/g, ' '));
    }));
  });
};
URLSearchParams.prototype = {
  append: function (k, v) { this.pairs.push([String(k), String(v)]); },
  delete: function (k) { this.pairs = this.pairs.filter(function (p) { return p[0] !== k; }); },
  set: function (k, v) { this.delete(k); this.append(k, v); },
  getAll: function (k) {
    return this.pairs.filter(function (p) { return p[0] === k; }).map(function (p) { return p[1]; });
  },
  get: function (k) { var all = this.getAll(k); return all.length ? all[0] : null; },
  has: function (k) { return this.getAll(k).length > 0; },
  forEach: function (run) { this.pairs.forEach(function (p) { run(p[1], p[0]); }); },
  sort: function () {
    this.pairs.sort(function (a, b) { return a[0] < b[0] ? -1 : a[0] > b[0] ? 1 : 0; });
  },
  keys: function () { return this.pairs.map(function (p) { return p[0]; }).values(); },
  values: function () { return this.pairs.map(function (p) { return p[1]; }).values(); },
  entries: function () { return this.pairs.values(); },
  toString: function () {
    return this.pairs.map(function (p) {
      return p.map(function (t) {
        return encodeURIComponent(t).replace(/%20/g, '+').replace(/[!'()~]/g, function (c) {
          return '%' + c.charCodeAt(0).toString(16).toUpperCase();
        });
      }).join('=');
    }).join('&');
  }
};
URLSearchParams.prototype[Symbol.iterator] = URLSearchParams.prototype.entries;
globalThis.URL = function (url, base) {
  var m = /^([a-z][a-z0-9+.-]*:)\/\/([^\/?#]*)([^?#]*)(\?[^#]*)?(#.*)?$/i.exec(url);
  if (!m) {
    if (base === undefined) throw new TypeError('Invalid URL');
    var from = new URL(String(base)), path = String(url);
    return new URL(from.origin + (path[0] === '/' ? path : from.pathname.replace(/[^\/]*$/, '') + path));
  }
  this.protocol = m[1]; this.host = m[2];
  this.hostname = m[2].split(':')[0]; this.port = m[2].split(':')[1] || '';
  this.pathname = m[3] || '/'; this.search = m[4] && m[4] !== '?' ? m[4] : ''; this.hash = m[5] || '';
  this.origin = m[1] + '//' + m[2];
  this.href = this.origin + this.pathname + this.search + this.hash;
  this.searchParams = new URLSearchParams(this.search);
};
URL.prototype.toString = function () { return this.href; };
// Headers as the script's HTTP library would hand them over.
globalThis.makeHeaders = function (values) {
  var headers = Object.create({
    get: function (k) { return this[String(k).toLowerCase()]; },
    has: function (k) { return this.get(k) !== undefined; },
    set: function (k, v) { this[String(k).toLowerCase()] = v; return this; }
  });
  Object.keys(values).forEach(function (k) { headers.set(k, values[k]); });
  return headers;
};
// Decompression runs in Python: text() waits in `inflating` for its result.
globalThis.inflating = null;
globalThis.DecompressionStream = function (format) { this.format = format; };
globalThis.Blob = function (parts) {
  var part = parts[0];
  this.bytes = part instanceof ArrayBuffer ? new Uint8Array(part)
    : new Uint8Array(part.buffer, part.byteOffset, part.byteLength);
};
Blob.prototype.stream = function () {
  var bytes = this.bytes;
  return {pipeThrough: function (stream) { return {format: stream.format, bytes: bytes}; }};
};
globalThis.Response = function (stream) { this.stream = stream; };
Response.prototype.text = function () {
  var stream = this.stream;
  return new Promise(function (resolve) {
    var binary = '';
    stream.bytes.forEach(function (b) { binary += String.fromCharCode(b); });
    inflating = {format: stream.format, data: btoa(binary), resolve: resolve};
  });
};
Response.prototype.json = function () { return this.text().then(JSON.parse); };
Response.prototype.arrayBuffer = function () {
  return this.text().then(function (text) { return new TextEncoder().encode(text).buffer; });
};
(function () {
  function bytes(x) {
    if (x instanceof ArrayBuffer) return new Uint8Array(x);
    if (ArrayBuffer.isView(x)) return new Uint8Array(x.buffer, x.byteOffset, x.byteLength);
    throw new TypeError('expected bytes');
  }
  function concat() {
    var n = 0, i, at = 0;
    for (i = 0; i < arguments.length; i++) n += arguments[i].length;
    var out = new Uint8Array(n);
    for (i = 0; i < arguments.length; i++) { out.set(arguments[i], at); at += arguments[i].length; }
    return out;
  }
  // SHA-256 constants: fractional parts of the roots of the first primes
  var K = [], H0 = [];
  for (var n = 2; K.length < 64; n++) {
    var prime = true;
    for (var d = 2; d * d <= n; d++) if (n % d === 0) { prime = false; break; }
    if (!prime) continue;
    var root = Math.sqrt(n), cube = Math.cbrt(n);
    if (H0.length < 8) H0.push(((root - Math.floor(root)) * 4294967296) | 0);
    K.push(((cube - Math.floor(cube)) * 4294967296) | 0);
  }
  function sha256(m) {
    var len = m.length, padded = new Uint8Array(((len + 72) >> 6) << 6), v = new DataView(padded.buffer);
    padded.set(m); padded[len] = 128;
    v.setUint32(padded.length - 8, Math.floor(len / 536870912)); v.setUint32(padded.length - 4, len << 3);
    var h = H0.slice(), w = new Int32Array(64);
    for (var o = 0; o < padded.length; o += 64) {
      var i, s = h.slice();
      for (i = 0; i < 16; i++) w[i] = v.getInt32(o + i * 4);
      for (; i < 64; i++) {
        var x = w[i - 15], y = w[i - 2];
        w[i] = (w[i - 16] + w[i - 7] + ((x >>> 7 | x << 25) ^ (x >>> 18 | x << 14) ^ x >>> 3)
          + ((y >>> 17 | y << 15) ^ (y >>> 19 | y << 13) ^ y >>> 10)) | 0;
      }
      for (i = 0; i < 64; i++) {
        var e = s[4], a = s[0];
        var t1 = (s[7] + ((e >>> 6 | e << 26) ^ (e >>> 11 | e << 21) ^ (e >>> 25 | e << 7))
          + ((e & s[5]) ^ (~e & s[6])) + K[i] + w[i]) | 0;
        var t2 = (((a >>> 2 | a << 30) ^ (a >>> 13 | a << 19) ^ (a >>> 22 | a << 10))
          + ((a & s[1]) ^ (a & s[2]) ^ (s[1] & s[2]))) | 0;
        s = [(t1 + t2) | 0, a, s[1], s[2], (s[3] + t1) | 0, e, s[5], s[6]];
      }
      for (i = 0; i < 8; i++) h[i] = (h[i] + s[i]) | 0;
    }
    var out = new Uint8Array(32), view = new DataView(out.buffer);
    for (i = 0; i < 8; i++) view.setInt32(i * 4, h[i]);
    return out;
  }
  function hmac(key, m) {
    var block = new Uint8Array(64);
    block.set(key.length > 64 ? sha256(key) : key);
    return sha256(concat(block.map(function (b) { return b ^ 92; }),
      sha256(concat(block.map(function (b) { return b ^ 54; }), m))));
  }
  var SBOX = new Uint8Array(256), p = 1, q = 1;
  do {
    p = (p ^ p << 1 ^ (p & 128 ? 283 : 0)) & 255;
    q ^= q << 1; q ^= q << 2; q ^= q << 4; q &= 255; if (q & 128) q ^= 9;
    SBOX[p] = (q ^ (q << 1 | q >> 7) ^ (q << 2 | q >> 6) ^ (q << 3 | q >> 5) ^ (q << 4 | q >> 4) ^ 99) & 255;
  } while (p !== 1);
  SBOX[0] = 99;
  function expand(key) {
    var words = key.length / 4, total = 4 * (words + 7), w = new Uint8Array(total * 4), rcon = 1;
    w.set(key);
    for (var i = words; i < total; i++) {
      var t = [w[i * 4 - 4], w[i * 4 - 3], w[i * 4 - 2], w[i * 4 - 1]];
      if (i % words === 0) {
        t = [SBOX[t[1]] ^ rcon, SBOX[t[2]], SBOX[t[3]], SBOX[t[0]]];
        rcon = (rcon << 1 ^ (rcon & 128 ? 283 : 0)) & 255;
      } else if (words > 6 && i % words === 4) t = t.map(function (b) { return SBOX[b]; });
      for (var j = 0; j < 4; j++) w[i * 4 + j] = w[(i - words) * 4 + j] ^ t[j];
    }
    return w;
  }
  function encryptBlock(w, input) {
    var s = new Uint8Array(16), t = new Uint8Array(16), rounds = w.length / 16 - 1, i;
    for (i = 0; i < 16; i++) s[i] = input[i] ^ w[i];
    for (var r = 1; r <= rounds; r++) {
      for (i = 0; i < 16; i++) t[i] = SBOX[s[(i + 4 * (i & 3)) & 15]];
      for (var c = 0; c < 16; c += 4) {
        var all = t[c] ^ t[c + 1] ^ t[c + 2] ^ t[c + 3];
        for (i = 0; i < 4; i++) {
          var x = t[c + i] ^ t[c + ((i + 1) & 3)];
          s[c + i] = (r === rounds ? t[c + i] : t[c + i] ^ all ^ (x << 1 ^ (x & 128 ? 283 : 0))) ^ w[r * 16 + c + i];
        }
      }
    }
    return s;
  }
  function ghash(h, data) {
    var H = new DataView(h.buffer), D = new DataView(data.buffer), y = [0, 0, 0, 0];
    for (var o = 0; o < data.length; o += 16) {
      var i, z = [0, 0, 0, 0], v = [H.getInt32(0), H.getInt32(4), H.getInt32(8), H.getInt32(12)];
      for (i = 0; i < 4; i++) y[i] ^= D.getInt32(o + i * 4);
      for (var b = 0; b < 128; b++) {
        if (y[b >> 5] >>> (31 - (b & 31)) & 1) for (i = 0; i < 4; i++) z[i] ^= v[i];
        var low = v[3] & 1;
        for (i = 3; i > 0; i--) v[i] = v[i] >>> 1 | v[i - 1] << 31;
        v[0] = v[0] >>> 1 ^ (low ? 0xe1000000 : 0);
      }
      y = z;
    }
    var out = new Uint8Array(16), view = new DataView(out.buffer);
    for (i = 0; i < 4; i++) view.setInt32(i * 4, y[i]);
    return out;
  }
  function padded(x) { return concat(x, new Uint8Array((16 - x.length % 16) % 16)); }
  function gcmDecrypt(key, iv, aad, data) {
    if (iv.length !== 12 || data.length < 16) throw new Error('unsupported AES-GCM input');
    var w = expand(key), body = data.subarray(0, data.length - 16), tag = data.subarray(data.length - 16);
    var lengths = new Uint8Array(16), view = new DataView(lengths.buffer), counter = new Uint8Array(16), i;
    view.setUint32(4, aad.length * 8); view.setUint32(12, body.length * 8);
    counter.set(iv); counter[15] = 1;
    var mask = encryptBlock(w, counter), diff = 0;
    var sum = ghash(encryptBlock(w, new Uint8Array(16)), concat(padded(aad), padded(body), lengths));
    for (i = 0; i < 16; i++) diff |= sum[i] ^ mask[i] ^ tag[i];
    if (diff) throw new Error('AES-GCM authentication failed');
    var out = new Uint8Array(body.length), count = new DataView(counter.buffer);
    for (var o = 0; o < body.length; o += 16) {
      count.setUint32(12, 2 + o / 16);
      var stream = encryptBlock(w, counter);
      for (i = 0; i < 16 && o + i < body.length; i++) out[o + i] = body[o + i] ^ stream[i];
    }
    return out;
  }
  function name(algorithm) { return String(algorithm && algorithm.name || algorithm).toUpperCase(); }
  function operation(run) {
    return function () {
      var args = arguments;
      return new Promise(function (resolve) { resolve(run.apply(null, args)); });
    };
  }
  function unsupported(what) { throw new Error('unsupported crypto operation: ' + what); }
  globalThis.crypto = {
    getRandomValues: function (array) {
      var b = bytes(array);
      for (var i = 0; i < b.length; i++) b[i] = Math.floor(Math.random() * 256);
      return array;
    },
    subtle: {
      importKey: operation(function (format, key, algorithm, extractable, usages) {
        if (format !== 'raw') unsupported('importKey ' + format);
        return {type: 'secret', algorithm: algorithm, usages: usages, raw: bytes(key).slice()};
      }),
      digest: operation(function (algorithm, data) {
        if (name(algorithm) !== 'SHA-256') unsupported('digest ' + name(algorithm));
        return sha256(bytes(data)).buffer;
      }),
      sign: operation(function (algorithm, key, data) {
        if (name(algorithm) !== 'HMAC' || name(key.algorithm.hash) !== 'SHA-256') unsupported('sign');
        return hmac(key.raw, bytes(data)).buffer;
      }),
      decrypt: operation(function (algorithm, key, data) {
        if (name(algorithm) !== 'AES-GCM' || (algorithm.tagLength || 128) !== 128) unsupported('decrypt');
        var aad = algorithm.additionalData ? bytes(algorithm.additionalData).slice() : new Uint8Array(0);
        return gcmDecrypt(key.raw, bytes(algorithm.iv), aad, bytes(data)).buffer;
      })
    }
  };
})();
"""
