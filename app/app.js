// Cartucho: a webOS TV player that Home Assistant (or anything that can launch a webOS app) controls
// through launch parameters. ES5 only, so it runs on older webOS versions (Chromium 38+).
//
// Launch params (all optional except url when starting playback):
//   url        video URL (anything the TV decodes natively: mkv/mp4, H.264/HEVC, AAC/AC3/EAC3...)
//   subtitle   SRT or WebVTT URL, drawn by the app itself (no browser track support needed)
//   title      shown on the loading screen and the on-screen display
//   start      start position in seconds (overrides resume)
//   resume     true (default) resumes where this url last stopped, false starts from the beginning
//   action     "stop" | "pause" | "play" | "toggle" | "seek" (with "position" in seconds),
//              acts on what is already playing without changing the video
(function () {
  'use strict';
  var VERSION = '1.0.0';
  var RESUME_MIN = 60, RESUME_TAIL = 300, SAVE_EVERY = 10;
  var $ = function (id) { return document.getElementById(id); };
  var video = $('video'), subEl = $('subtitle'), notice = $('notice'), home = $('home');
  var osd = $('osd'), osdTitle = $('osd-title'), osdTime = $('osd-time'), bar = document.querySelector('#bar div');
  var cues = [], cueIdx = -1, osdTimer = null, current = null, lastSave = 0, pendingSeek = null, holdNotice = 0;

  function showNotice(text, detail) {
    notice.innerHTML = '';
    notice.appendChild(document.createTextNode(text));
    if (detail) {
      var s = document.createElement('small');
      s.appendChild(document.createTextNode(detail));
      notice.appendChild(s);
    }
    notice.style.display = 'flex';
  }
  function hideNotice() { notice.style.display = 'none'; }

  function parseParams(raw) {
    if (!raw) return {};
    if (typeof raw === 'object') return raw;
    try { return JSON.parse(raw); } catch (e) { return {}; }
  }

  function toSeconds(t) {
    var p = t.replace(',', '.').split(':'), s = 0;
    for (var i = 0; i < p.length; i++) s = s * 60 + parseFloat(p[i]);
    return s;
  }

  // Handles both SRT and WebVTT: blocks separated by blank lines, timing line "a --> b".
  function parseSubtitles(text) {
    var list = [], blocks = text.replace(/^﻿/, '').replace(/\r/g, '').split(/\n\n+/);
    for (var i = 0; i < blocks.length; i++) {
      var lines = blocks[i].split('\n');
      for (var j = 0; j < lines.length; j++) {
        var m = lines[j].match(/((?:\d+:)?\d{1,2}:\d{2}[.,]\d{1,3})\s*-->\s*((?:\d+:)?\d{1,2}:\d{2}[.,]\d{1,3})/);
        if (m) {
          var body = lines.slice(j + 1).join('\n')
            .replace(/<[^>]+>/g, '').replace(/\{\\[^}]*\}/g, '').replace(/&amp;/g, '&')
            .replace(/&lt;/g, '<').replace(/&gt;/g, '>').trim();
          if (body) list.push({ start: toSeconds(m[1]), end: toSeconds(m[2]), text: body });
          break;
        }
      }
    }
    list.sort(function (a, b) { return a.start - b.start; });
    return list;
  }

  function loadSubtitle(url) {
    cues = []; cueIdx = -1; subEl.innerHTML = '';
    if (!url) return;
    var xhr = new XMLHttpRequest();
    xhr.open('GET', url);
    xhr.onload = function () { if (xhr.status === 200) { cues = parseSubtitles(xhr.responseText); drawSubtitle(); } };
    xhr.send();
  }

  function drawSubtitle() {
    var t = video.currentTime, found = -1;
    for (var i = 0; i < cues.length; i++) {
      if (cues[i].start > t) break;
      if (t <= cues[i].end) found = i;
    }
    if (found === cueIdx) return;
    cueIdx = found;
    subEl.innerHTML = '';
    if (found < 0) return;
    var parts = cues[found].text.split('\n');
    for (var k = 0; k < parts.length; k++) {
      if (k) subEl.appendChild(document.createElement('br'));
      subEl.appendChild(document.createTextNode(parts[k]));
    }
  }

  function fmt(s) {
    s = Math.max(0, Math.floor(s || 0));
    var h = Math.floor(s / 3600), m = Math.floor(s % 3600 / 60), sec = s % 60;
    return (h ? h + ':' + (m < 10 ? '0' : '') : '') + m + ':' + (sec < 10 ? '0' : '') + sec;
  }

  function showOsd(sticky) {
    osdTitle.textContent = current && current.title ? current.title : '';
    osdTime.textContent = (video.paused ? 'II  ' : '') + fmt(video.currentTime) + ' / ' + fmt(video.duration);
    bar.style.width = (video.duration ? 100 * video.currentTime / video.duration : 0) + '%';
    osd.style.display = 'block';
    clearTimeout(osdTimer);
    if (!sticky) osdTimer = setTimeout(function () { if (!video.paused) osd.style.display = 'none'; }, 3000);
  }

  function storeKey(url) { return 'pos:' + url; }
  function savePosition(force) {
    if (!current || !video.duration) return;
    var now = Date.now();
    if (!force && now - lastSave < SAVE_EVERY * 1000) return;
    lastSave = now;
    try {
      if (video.currentTime > RESUME_MIN && video.currentTime < video.duration - RESUME_TAIL) {
        localStorage.setItem(storeKey(current.url), String(Math.floor(video.currentTime)));
      } else {
        localStorage.removeItem(storeKey(current.url));
      }
    } catch (e) {}
  }
  function savedPosition(url) {
    try { return parseInt(localStorage.getItem(storeKey(url)), 10) || 0; } catch (e) { return 0; }
  }

  function play(p) {
    savePosition(true);
    current = { url: p.url, title: p.title || '' };
    home.style.display = 'none';
    showNotice(p.title ? 'Loading ' + p.title : 'Loading');
    loadSubtitle(p.subtitle);
    var start = typeof p.start === 'number' ? p.start : (p.resume === false ? 0 : savedPosition(p.url));
    pendingSeek = start > 0 ? start : null;
    video.src = p.url;
    video.load();
    var pr = video.play();
    if (pr && pr['catch']) pr['catch'](function () {});
  }

  function stopAndClose() {
    savePosition(true);
    try { video.pause(); video.removeAttribute('src'); video.load(); } catch (e) {}
    current = null;
    if (window.PalmSystem && window.PalmSystem.platformBack) window.PalmSystem.platformBack();
    else window.close();
  }

  function togglePlay() { if (video.paused) video.play(); else video.pause(); showOsd(video.paused); }
  function seekBy(d) { seekTo(video.currentTime + d); }
  function seekTo(t) { video.currentTime = Math.max(0, Math.min(video.duration || 0, t)); showOsd(); }

  function handleLaunch(raw) {
    var p = parseParams(raw);
    switch (p.action) {
      case 'stop': stopAndClose(); return;
      case 'pause': video.pause(); showOsd(true); return;
      case 'play': video.play(); showOsd(); return;
      case 'toggle': togglePlay(); return;
      case 'seek': if (typeof p.position === 'number') seekTo(p.position); return;
    }
    if (!p.url) {
      if (!current) { hideNotice(); home.style.display = 'block'; }
      return;
    }
    if (current && p.url === current.url && video.src && !video.ended) {
      if (p.subtitle) loadSubtitle(p.subtitle);
      if (typeof p.start === 'number') seekTo(p.start);
      if (video.paused) video.play();
      return;
    }
    play(p);
  }

  video.addEventListener('loadedmetadata', function () {
    if (pendingSeek && pendingSeek < video.duration - RESUME_TAIL) {
      video.currentTime = pendingSeek;
      showNotice('Resuming at ' + fmt(pendingSeek));
      holdNotice = Date.now() + 2500;
      setTimeout(hideNotice, 2500);
    }
    pendingSeek = null;
  });
  video.addEventListener('playing', function () { if (Date.now() > holdNotice) hideNotice(); });
  video.addEventListener('timeupdate', function () { drawSubtitle(); savePosition(false); });
  video.addEventListener('seeked', drawSubtitle);
  video.addEventListener('pause', function () { savePosition(true); });
  video.addEventListener('ended', function () {
    if (current) { try { localStorage.removeItem(storeKey(current.url)); } catch (e) {} }
    current = null;
    stopAndClose();
  });
  video.addEventListener('error', function () {
    var c = video.error ? video.error.code : '?';
    var names = { 1: 'aborted', 2: 'network error', 3: 'decode error', 4: 'format not supported' };
    showNotice('Could not play this video', 'Error ' + c + (names[c] ? ' (' + names[c] + ')' : ''));
  });
  setInterval(function () { if (!video.paused) drawSubtitle(); }, 200);

  video.addEventListener('click', function () { if (current) togglePlay(); });  // Magic Remote pointer

  document.addEventListener('keydown', function (e) {
    var k = e.keyCode;
    if (!current && k !== 461 && k !== 8) return;
    if (k === 13 || k === 415 || k === 19) {             // OK, Play, Pause
      if (k === 415) video.play(); else if (k === 19) video.pause(); else togglePlay();
      showOsd(video.paused);
    } else if (k === 37 || k === 412) {                  // Left, Rewind
      seekBy(k === 412 ? -30 : -10);
    } else if (k === 39 || k === 417) {                  // Right, Fast forward
      seekBy(k === 417 ? 30 : 10);
    } else if (k === 38 || k === 40) {                   // Up, Down
      showOsd();
    } else if (k === 461 || k === 413 || k === 8) {      // Back, Stop
      stopAndClose();
    } else {
      return;
    }
    e.preventDefault();
  });

  document.addEventListener('visibilitychange', function () { if (document.hidden) savePosition(true); });
  document.addEventListener('webOSRelaunch', function (e) { handleLaunch(e.detail); });
  $('version').textContent = 'Version ' + VERSION;
  handleLaunch(window.PalmSystem ? window.PalmSystem.launchParams
    : (location.hash.length > 1 ? decodeURIComponent(location.hash.slice(1)) : null));
})();
