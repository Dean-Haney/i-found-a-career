/* D140: the ONE window-management mechanism for every Thinking Cap page (the Universe, its workspace windows and every department interior).
   1. Parent-relative placement: a child window opens in FRONT of the window that launched it, on the SAME monitor, at any nesting depth. Nothing here names a
      monitor, a resolution or a coordinate: the parent's own position (screenX/screenY, negative on monitors left of or above the primary) and the work area of the
      monitor the parent is on (screen.avail*) are read at the moment of the click.
   2. Independent zoom: Ctrl+wheel and Ctrl +/- zoom ONLY the window they happen in. Browsers keep ONE zoom level per site (Firefox: per host, shared by every window
      of 127.0.0.1:8770), so the browser's own zoom would resize the Universe whenever a department was zoomed. The browser zoom is therefore never used for the wheel or
      the keyboard: each window keeps its own page zoom (CSS zoom, remembered for that window only).
   Pure functions (T.childRect, T.fit, T.sane, T.zoomClamp) are unit-tested with node; the DOM glue is verified in real browser windows. */
(function (root) {
"use strict";
var T = {};
T.MIN_W = 640; T.MIN_H = 460; T.FRACTION = 0.85; T.CASCADE = 30; T.ZOOM_MIN = 0.5; T.ZOOM_MAX = 3;
function num(v) { return typeof v === "number" && isFinite(v); }
T.sane = function (r) {
  return !!r && typeof r === "object" && ["x", "y", "w", "h"].every(function (k) { return num(r[k]); }) && r.w >= T.MIN_W && r.h >= T.MIN_H && r.w <= 20000 && r.h <= 20000 && Math.abs(r.x) <= 100000 && Math.abs(r.y) <= 100000;
};
T.fit = function (r, area) {                     /* the rectangle moved (and shrunk if it must) so it lies wholly inside the monitor's work area { l, t, w, h } */
  if (!area || ![area.l, area.t, area.w, area.h].every(num) || area.w < 100 || area.h < 100) return r;
  var w = Math.min(r.w, area.w), h = Math.min(r.h, area.h);
  var x = Math.min(Math.max(r.x, area.l), area.l + area.w - w), y = Math.min(Math.max(r.y, area.t), area.t + area.h - h);
  return { x: Math.round(x), y: Math.round(y), w: Math.round(w), h: Math.round(h) };
};
T.centre = function (pt, area) { return !!area && pt.x >= area.l && pt.x <= area.l + area.w && pt.y >= area.t && pt.y <= area.t + area.h; };
/* parent: the opener's window rectangle; area: the work area of the monitor the OPENER is on; n: how many children it already opened (cascade); saved: a remembered rectangle.
   A remembered rectangle is used only if its centre is over the parent window; otherwise (another monitor, a monitor that is gone) the child opens in front of the parent. */
T.childRect = function (parent, area, n, saved) {
  if (area && T.sane(parent) && !T.centre({ x: parent.x + parent.w / 2, y: parent.y + parent.h / 2 }, area)) area = null;      /* an area that does not hold the parent is not about the parent's monitor: ignore it */
  var ok = T.sane(parent), p = ok ? parent : (area && num(area.w) ? { x: area.l + 40, y: area.t + 30, w: Math.round(area.w * 0.8), h: Math.round(area.h * 0.8) } : { x: 60, y: 40, w: 1280, h: 800 });
  var w = Math.max(T.MIN_W, Math.round(p.w * T.FRACTION)), h = Math.max(T.MIN_H, Math.round(p.h * T.FRACTION)), off = T.CASCADE * (Math.max(0, n | 0) % 5);
  var r = { x: Math.round(p.x + (p.w - w) / 2) + off, y: Math.round(p.y + (p.h - h) / 2) + off, w: w, h: h };
  if (ok && T.sane(saved) && T.centre({ x: saved.x + saved.w / 2, y: saved.y + saved.h / 2 }, { l: p.x, t: p.y, w: p.w, h: p.h })) r = { x: saved.x, y: saved.y, w: saved.w, h: saved.h };      /* a remembered place counts only if it is over the parent (so on its monitor); otherwise the child opens in front of the parent */
  return T.fit(r, area);
};
T.zoomClamp = function (z) { return Math.min(T.ZOOM_MAX, Math.max(T.ZOOM_MIN, Math.round(z * 100) / 100)); };

/* ---------------------------------------------------------------- browser glue */
T.parentRect = function () { return { x: window.screenX, y: window.screenY, w: window.outerWidth, h: window.outerHeight }; };
/* The work area of the monitor THIS window is on, or null when its origin cannot be trusted. Firefox reports availLeft/availTop as 0,0 on every monitor (screenX is
   desktop-wide), so there the area is believed only while the window is inside it, i.e. on the primary monitor; elsewhere nothing is clamped to a wrong origin. */
T.area = function () {
  var s = window.screen || {};
  if (!num(s.availWidth) || !num(s.availHeight)) return null;
  var a = { l: num(s.availLeft) ? s.availLeft : 0, t: num(s.availTop) ? s.availTop : 0, w: s.availWidth, h: s.availHeight };
  if (/Firefox\//.test((typeof navigator !== "undefined" && navigator.userAgent) || "") && !T.centre({ x: window.screenX + window.outerWidth / 2, y: window.screenY + window.outerHeight / 2 }, a)) return null;
  return a;
};
/* Chromium (Chrome, Edge) clamps a popup to the primary monitor unless the page holds the browser's "Window management" permission; Firefox needs none. With several monitors the
   browser asks the owner ONCE (on their first click); a refusal only means Chromium keeps new windows on the primary monitor. Nothing else depends on the answer. */
T.askScreens = function () {
  try {
    if (!window.screen || !window.screen.isExtended || !window.getScreenDetails || !navigator.permissions) return;
    navigator.permissions.query({ name: "window-management" }).then(function (st) {
      if (st.state === "prompt") document.addEventListener("click", function once() { document.removeEventListener("click", once, true); try { window.getScreenDetails().catch(function () {}); } catch (e) {} }, true);
    }).catch(function () {});
  } catch (e) {}
};
var opened = 0;
/* Some browsers ignore the size and place asked for at open time; correct only what is wrong. A browser that honoured the place is never moved again: Firefox clamps a
   script's moveTo to the primary monitor, which would pull a window opened on another monitor away from its parent. */
T.settle = function (w, r) {
  try {
    var offP = Math.abs(w.screenX - r.x) > 24 || Math.abs(w.screenY - r.y) > 24, offS = Math.abs(w.outerWidth - r.w) > 24 || Math.abs(w.outerHeight - r.h) > 24;
    if (offS) w.resizeTo(r.w, r.h);
    if (offP) w.moveTo(r.x, r.y);
  } catch (e) {}
};
/* Open (or focus) the window `name` showing `url`, in front of THIS window. opts.saved: a remembered rectangle; opts.n: cascade step. Returns the window or null (blocked). */
T.open = function (url, name, opts) {
  opts = opts || {};
  var r = T.childRect(T.parentRect(), T.area(), opts.n != null ? opts.n : opened, opts.saved || null), w = null;
  try { w = window.open("", name, "popup=yes,left=" + r.x + ",top=" + r.y + ",width=" + r.w + ",height=" + r.h); } catch (e) { w = null; }
  if (!w) return null;
  var fresh = false; try { fresh = w.location.href === "about:blank"; } catch (e) { fresh = false; }
  if (fresh) {
    opened++;
    T.forgetZoom(w, name);                                                                /* a newly opened window starts at 100% */
    T.settle(w, r);
    if (url) { try { w.location.href = url; } catch (e) {} }
  } else if (url) {                                                                      /* it exists already: never moved; navigated only if it shows something else */
    try { var a = new URL(url, location.href), b = w.location; if (a.pathname + a.search + a.hash !== b.pathname + b.search + b.hash) w.location.href = url; } catch (e) {}
  }
  try { w.focus(); } catch (e) {}
  return w;
};
/* A link meant for its own window (target="tcp_...") opens through T.open, so it appears in front of the page that holds the link. */
T.captureLinks = function () {
  T.askScreens();
  document.addEventListener("click", function (e) {
    if (e.defaultPrevented || e.button !== 0 || e.ctrlKey || e.metaKey || e.shiftKey || e.altKey) return;
    var a = e.target && e.target.closest ? e.target.closest("a[target]") : null;
    if (!a || !/^tcp_/.test(a.getAttribute("target") || "") || !a.getAttribute("href")) return;
    e.preventDefault();
    if (!T.open(a.getAttribute("href"), a.getAttribute("target"))) location.href = a.href;
  }, true);
};
/* Independent zoom. opts.camera(f): this page zooms its own scene with Ctrl +/- (the Universe); the wheel over the scene is the page's own business.
   Without opts.camera the page zooms with CSS zoom, remembered in THIS window's sessionStorage only. */
/* TCP-WINDOW-BASELINE-001: the zoom memory is per WINDOW NAME. A child window starts with a COPY of its opener's sessionStorage, so one shared key made
   a new window inherit the zoom of the window that opened it instead of starting at 100%. */
T.zoomKey = function (name) { return "tcp.pagezoom:" + (name || ""); };
T.forgetZoom = function (w, name) { try { w.sessionStorage.removeItem(T.zoomKey(name)); } catch (e) {} };
T.installZoomGuard = function (opts) {
  opts = opts || {};
  var framed = false; try { framed = window.self !== window.top; } catch (e) { framed = true; }
  if (framed && !window.name) window.name = "tcpz_" + Math.random().toString(36).slice(2, 8);   /* an embedded view is its own window for zoom purposes */
  var KEY = T.zoomKey(window.name) + (window.location && window.location.pathname === "/models" ? ":models" : ""), z = 1,   /* AI Models shares its window with Headquarters and the Universe: its zoom stays its own */
      de = document.documentElement, badge = null;
  function show() {                                                                       /* discreet "110%" control, only when not 100%; a click resets */
    try {
      if (!badge) {
        if (z === 1 || !document.body || !document.createElement) return;
        badge = document.createElement("button"); badge.id = "tcp-zoom"; badge.type = "button"; badge.title = "Zoom of this window only. Click, or press Ctrl+0, for 100%.";
        badge.style.cssText = "position:fixed;right:10px;bottom:10px;z-index:2147483647;background:#2c2c2e;color:#eee;border:1px solid #555;border-radius:12px;padding:3px 10px;font:12px Segoe UI,sans-serif;cursor:pointer";
        badge.onclick = function () { z = 1; apply(); };
        document.body.appendChild(badge);
      }
      badge.textContent = Math.round(z * 100) + "%"; badge.style.display = z === 1 ? "none" : "";
    } catch (e) {}
  }
  try { var v = parseFloat(sessionStorage.getItem(KEY)); if (num(v)) z = T.zoomClamp(v); } catch (e) {}
  function apply() {
    if (!de || !de.style) return;                                                         /* a page without a document element (a test stub) has nothing to zoom */
    if ("zoom" in de.style) de.style.zoom = z === 1 ? "" : String(z);
    else { var b = document.body; b.style.transformOrigin = "0 0"; b.style.transform = z === 1 ? "" : "scale(" + z + ")"; b.style.width = z === 1 ? "" : (100 / z) + "%"; }
    try { sessionStorage.setItem(KEY, String(z)); } catch (e) {}
    show();
  }
  function step(f) { if (opts.camera) { opts.camera(f); return; } z = T.zoomClamp(z * f); apply(); }
  window.addEventListener("wheel", function (e) {
    if (!e.ctrlKey) return;                                                               /* a plain wheel scrolls (or, over the Universe, zooms its camera): not ours */
    e.preventDefault();                                                                   /* never the browser's site-wide zoom */
    if (opts.skip && opts.skip(e.target)) return;                                         /* over the Universe scene its own wheel handler zooms the camera */
    if (!opts.camera) step(Math.exp(-e.deltaY * 0.0015));
  }, { passive: false, capture: true });
  window.addEventListener("keydown", function (e) {
    if (!(e.ctrlKey || e.metaKey) || e.altKey) return;
    var k = e.key;
    if (k === "+" || k === "=" || k === "-" || k === "_") { e.preventDefault(); step(k === "-" || k === "_" ? 1 / 1.1 : 1.1); }
    else if (k === "0" && z !== 1) { e.preventDefault(); z = 1; apply(); }               /* at 100% Ctrl+0 is left to the browser (it resets the shared site zoom to 100%) */
  }, true);
  apply();
  if (z !== 1 && document.addEventListener) document.addEventListener("DOMContentLoaded", show);
  return { get: function () { return z; } };
};

if (typeof module !== "undefined" && module.exports) module.exports = T; else root.TCPWIN = T;
})(typeof window !== "undefined" ? window : this);
