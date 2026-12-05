/* Networking Arena: live updates, server-based timers, confirmations. */
(function () {
  "use strict";

  // ---- Server clock offset: timers use server timestamps, not the browser clock.
  let offsetMs = 0;
  function computeOffset() {
    const s = document.body.dataset.serverNow;
    if (s) offsetMs = new Date(s).getTime() - Date.now();
  }
  function serverNow() { return Date.now() + offsetMs; }

  function fmt(sec) {
    sec = Math.abs(Math.floor(sec));
    const m = Math.floor(sec / 60), s = sec % 60;
    return m + ":" + String(s).padStart(2, "0");
  }

  function tickTimers() {
    const now = serverNow();
    document.querySelectorAll(".arena-timer").forEach(function (el) {
      const end = new Date(el.dataset.end).getTime();
      const start = new Date(el.dataset.start).getTime();
      const remaining = (end - now) / 1000;
      if (remaining >= 0) {
        el.textContent = fmt(remaining);
        el.classList.toggle("timer-warn", remaining < 120);
        el.classList.remove("timer-over");
        el.title = "Remaining · elapsed " + fmt((now - start) / 1000);
      } else {
        el.textContent = "+" + fmt(remaining);
        el.classList.add("timer-over");
        el.classList.remove("timer-warn");
        el.title = "Over time · elapsed " + fmt((now - start) / 1000);
      }
    });
  }

  // ---- Live updates over WebSocket. Each message names topics; panels re-fetch themselves.
  let ws, retry = 0;
  function setDot(ok) {
    const d = document.getElementById("live-dot");
    if (d) { d.classList.toggle("on", ok); d.title = ok ? "Live" : "Reconnecting… (panels still refresh every 30 s)"; }
  }
  function connect() {
    const slot = document.body.dataset.slotId;
    if (!slot) return;
    const proto = location.protocol === "https:" ? "wss" : "ws";
    ws = new WebSocket(proto + "://" + location.host + "/ws/slot/" + slot + "/");
    ws.onopen = function () { retry = 0; setDot(true); };
    ws.onclose = function () {
      setDot(false);
      retry = Math.min(retry + 1, 6);
      setTimeout(connect, 1000 * Math.pow(2, retry - 1));
    };
    ws.onmessage = function (msg) {
      let data;
      try { data = JSON.parse(msg.data); } catch (e) { return; }
      if (data.type !== "changed") return;
      if (data.topics.indexOf("slot") !== -1) { location.reload(); return; }
      data.topics.forEach(function (t) {
        document.body.dispatchEvent(new CustomEvent("arena-" + t, { bubbles: true }));
      });
      if (data.topics.indexOf("all") !== -1) {
        ["tables", "waitlist", "stats"].forEach(function (t) {
          document.body.dispatchEvent(new CustomEvent("arena-" + t));
        });
      }
    };
  }

  // ---- Do not replace a panel while someone is typing in it; refresh when they leave.
  document.addEventListener("htmx:beforeRequest", function (evt) {
    const region = evt.detail.elt;
    if (!region.classList || !region.classList.contains("live-region")) return;
    const a = document.activeElement;
    if (a && region.contains(a) && (a.tagName === "INPUT" || a.tagName === "SELECT" || a.tagName === "TEXTAREA") && a.value) {
      evt.preventDefault();
      region.dataset.stale = "1";
    }
  });
  document.addEventListener("focusout", function (evt) {
    const region = evt.target.closest && evt.target.closest(".live-region[data-stale]");
    if (region) {
      setTimeout(function () {
        if (!region.contains(document.activeElement)) {
          delete region.dataset.stale;
          if (window.htmx) htmx.ajax("GET", region.getAttribute("hx-get"), { target: region, swap: "innerHTML" });
        }
      }, 300);
    }
  });
  document.addEventListener("htmx:afterSwap", tickTimers);

  // ---- Clear confirmation before important actions (e.g. ending a session).
  document.addEventListener("submit", function (evt) {
    const msg = evt.target.dataset && evt.target.dataset.confirm;
    if (msg && !window.confirm(msg)) evt.preventDefault();
    else if (!evt.defaultPrevented) {
      // stop double submits
      evt.target.querySelectorAll("button").forEach(function (b) { setTimeout(function () { b.disabled = true; }, 0); });
    }
  }, true);

  document.addEventListener("DOMContentLoaded", function () {
    computeOffset();
    tickTimers();
    setInterval(tickTimers, 1000);
    connect();
    // Auto-hide success messages
    setTimeout(function () {
      document.querySelectorAll("#flash .alert-success").forEach(function (a) { a.remove(); });
    }, 6000);
  });
})();
window.addEventListener("pageshow", function () {
  document.querySelectorAll("form button[disabled]").forEach(function (b) { b.disabled = false; });
});
