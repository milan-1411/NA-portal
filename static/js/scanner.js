/* Registration desk QR scanner: device camera + BarcodeDetector where available, jsQR otherwise.
   Also accepts USB/handheld scanners, which type the code into the box and press Enter. */
(function () {
  "use strict";
  var video, stream = null, detector = null, canvas, ctx, busy = false, lastScan = 0, usedCamera = false;
  var lookupUrl;

  function $(id) { return document.getElementById(id); }
  function msg(text) { var m = $("scanner-msg"); if (m) m.textContent = text || ""; }

  function beep() {
    try {
      var ac = new (window.AudioContext || window.webkitAudioContext)();
      var o = ac.createOscillator(); o.frequency.value = 880; o.connect(ac.destination);
      o.start(); setTimeout(function () { o.stop(); ac.close(); }, 120);
    } catch (e) { /* no sound is fine */ }
  }

  function lookup(code) {
    $("code-input").value = code;
    htmx.ajax("GET", lookupUrl + "?code=" + encodeURIComponent(code), { target: "#scan-result", swap: "innerHTML" });
  }

  function stop() {
    if (stream) { stream.getTracks().forEach(function (t) { t.stop(); }); stream = null; }
    $("scanner-box").classList.add("d-none");
    $("scan-stop").classList.add("d-none");
    $("scan-start").classList.remove("d-none");
    msg("");
  }

  function found(code) {
    beep();
    stop();
    lookup(code);
  }

  function tick() {
    if (!stream) return;
    var now = Date.now();
    if (busy || now - lastScan < 150 || video.readyState < 2) { requestAnimationFrame(tick); return; }
    lastScan = now;
    if (detector) {
      busy = true;
      detector.detect(video).then(function (codes) {
        busy = false;
        if (codes && codes.length) found(codes[0].rawValue); else requestAnimationFrame(tick);
      }).catch(function () { busy = false; detector = null; requestAnimationFrame(tick); });
      return;
    }
    var w = Math.min(640, video.videoWidth), h = Math.round(video.videoHeight * w / video.videoWidth);
    canvas.width = w; canvas.height = h;
    ctx.drawImage(video, 0, 0, w, h);
    var img = ctx.getImageData(0, 0, w, h);
    var res = window.jsQR ? window.jsQR(img.data, w, h, { inversionAttempts: "dontInvert" }) : null;
    if (res && res.data) found(res.data); else requestAnimationFrame(tick);
  }

  function start() {
    if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) {
      msg("This browser cannot open the camera here. The camera needs HTTPS (the live site has it). Use the code box or the search instead.");
      return;
    }
    msg("Opening camera…");
    navigator.mediaDevices.getUserMedia({ video: { facingMode: { ideal: "environment" } }, audio: false })
      .then(function (s) {
        stream = s; usedCamera = true;
        video.srcObject = s;
        video.play();
        $("scanner-box").classList.remove("d-none");
        $("scan-stop").classList.remove("d-none");
        $("scan-start").classList.add("d-none");
        msg("Hold the QR code inside the square.");
        requestAnimationFrame(tick);
      })
      .catch(function (err) {
        msg(err && err.name === "NotAllowedError"
          ? "Camera permission was refused. Allow the camera for this site in the browser's address bar, then try again."
          : "Could not open a camera (" + (err && err.name || "error") + "). Use the code box or the search instead.");
      });
  }

  document.addEventListener("DOMContentLoaded", function () {
    video = $("scanner-video");
    if (!video) return;
    lookupUrl = $("code-form").getAttribute("hx-get");
    canvas = document.createElement("canvas");
    ctx = canvas.getContext("2d", { willReadFrequently: true });
    if ("BarcodeDetector" in window) {
      try {
        window.BarcodeDetector.getSupportedFormats().then(function (f) {
          if (f.indexOf("qr_code") !== -1) detector = new window.BarcodeDetector({ formats: ["qr_code"] });
        });
      } catch (e) { detector = null; }
    }
    $("scan-start").addEventListener("click", start);
    $("scan-stop").addEventListener("click", stop);
    $("code-input").focus();
    window.arenaScanNext = function () {
      $("code-input").value = "";
      $("scan-result").innerHTML = '<div class="scan-placeholder text-center text-muted"><div class="fs-5">Ready for the next startup.</div></div>';
      if (usedCamera) start(); else $("code-input").focus();
    };
  });
})();
