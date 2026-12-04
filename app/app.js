// Cartucho: a webOS TV player that Home Assistant (or anything that can launch a webOS app) controls
// through launch parameters. ES5 only, so it runs on older webOS versions (Chromium 38+).
//
// Launch params (all optional except url when starting playback):
//   url        video URL (anything the TV decodes natively: mkv/mp4, H.264/HEVC, AAC/AC3/EAC3...)
//   subtitle   SRT or WebVTT URL, drawn by the app itself (no browser track support needed)
//   audio      URL of the server's /a/<folder>.json, which says which audio track is in the movie's
//              original language. Learned from any url of the form <server>/v/<folder> when left out.
//   title      shown on the loading screen and the on-screen display
//   start      start position in seconds (overrides resume)
//   resume     true (default) resumes where this url last stopped, false starts from the beginning
//   action     "stop" | "pause" | "play" | "toggle" | "seek" (with "position" in seconds),
//              acts on what is already playing without changing the video
//   server     a Cartucho server (server/cartucho_server.py) base URL. Remembered, and also
//              learned from any url of the form <server>/v/<folder>, or read from an optional
//              config.json {"server": "..."} next to index.html. With a server known, opening
//              the app without a url shows the server's movie list.
(function () {
  'use strict';
  var VERSION = '1.5.0';
  var RESUME_MIN = 60, RESUME_TAIL = 300, SAVE_EVERY = 10;
  var $ = function (id) { return document.getElementById(id); };
  var video = $('video'), subEl = $('subtitle'), notice = $('notice'), home = $('home');
  var osd = $('osd'), osdTitle = $('osd-title'), osdTime = $('osd-time'), bar = document.querySelector('#bar div');
  var library = $('library'), help = $('help'), choice = $('choice');
  var cues = [], cueIdx = -1, osdTimer = null, current = null, lastSave = 0, pendingSeek = null, holdNotice = 0;
  var audioInfo = null, audioApplied = false;
  var SORTS = [{ id: 'alpha', label: 'A to Z' }, { id: 'added', label: 'Recently added' },
               { id: 'released', label: 'Release date' }, { id: 'rating', label: 'IMDb rating' }];
  var shelf = null, shelfY = 0, PEEK = 90;
  var sortBtn = $('sortbtn'), sortMenu = $('sortmenu'), sortFocus = false, sortIdx = 0;
  var subBase = null, subList = null, subCurrent = null, subMenuIdx = 0, menu = $('submenu');
  var movies = [], focusIdx = 0, fromList = false, retryTimer = null, choiceIdx = 0, choiceMovie = -1;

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

  function loadSubtitle(url, done) {
    cues = []; cueIdx = -1; subEl.innerHTML = '';
    if (!url) return;
    var xhr = new XMLHttpRequest();
    xhr.open('GET', url);
    xhr.onload = function () {
      if (xhr.status === 200) { cues = parseSubtitles(xhr.responseText); drawSubtitle(); }
      if (done) done(xhr.status === 200);
    };
    xhr.onerror = function () { if (done) done(false); };
    xhr.send();
  }

  // Subtitle menu (blue button): every subtitle the server has for this movie, plus Off.
  // The choice is remembered per movie. Only works with a Cartucho server subtitle URL.
  function subStoreKey() { return 'sub:' + (current ? current.url : ''); }
  function setupSubtitles(p) {
    subList = null; subCurrent = null;
    var m = /^(.*)\/s\/([^\/?#]+)\.vtt$/.exec(p.subtitle || '');
    subBase = m ? { server: m[1], folder: m[2] } : null;
    var saved = null;
    try { saved = localStorage.getItem(subStoreKey()); } catch (e) {}
    if (subBase && saved === 'off') { subCurrent = 'off'; return; }
    if (subBase && saved) { subCurrent = saved; loadSubtitle(subUrl(saved)); return; }
    loadSubtitle(p.subtitle);
  }
  function subUrl(id) { return subBase.server + '/s/' + subBase.folder + '.vtt?t=' + encodeURIComponent(id); }
  function openSubMenu() {
    if (!subBase) { flash('This video has no subtitle list'); return; }
    var xhr = new XMLHttpRequest();
    xhr.open('GET', subBase.server + '/subs/' + subBase.folder + '.json');
    xhr.onload = function () {
      var info = null;
      try { info = JSON.parse(xhr.responseText); } catch (e) {}
      if (xhr.status !== 200 || !info) { flash('Could not get the subtitle list'); return; }
      subList = [{ id: 'off', label: 'Off' }].concat(info.tracks || []);
      if (subCurrent === null) subCurrent = info['default'] || 'off';
      drawSubMenu();
    };
    xhr.onerror = function () { flash('Could not get the subtitle list'); };
    xhr.send();
  }
  function drawSubMenu() {
    menu.innerHTML = '';
    var h = document.createElement('div');
    h.className = 'title';
    h.textContent = 'Subtitles';
    menu.appendChild(h);
    var list = document.createElement('div');
    list.className = 'list';
    subMenuIdx = 0;
    for (var i = 0; i < subList.length; i++) {
      var o = document.createElement('div');
      o.className = 'opt';
      if (subList[i].id === subCurrent) o.appendChild(dot());
      o.appendChild(document.createTextNode(subList[i].label));
      if (subList[i].id === subCurrent) subMenuIdx = i;
      (function (idx) {
        o.addEventListener('mouseover', function () { setSubFocus(idx); });
        o.addEventListener('click', function () { pickSub(idx); });
      })(i);
      list.appendChild(o);
    }
    menu.appendChild(list);
    menu.style.display = 'block';
    setSubFocus(subMenuIdx);
  }
  function dot() { var d = document.createElement('span'); d.className = 'dot'; return d; }  // marks the current choice
  function subMenuOpen() { return menu.style.display === 'block'; }
  function closeSubMenu() { menu.style.display = 'none'; }
  function setSubFocus(i) {
    var opts = menu.querySelectorAll('.opt');
    subMenuIdx = Math.max(0, Math.min(opts.length - 1, i));
    for (var k = 0; k < opts.length; k++) opts[k].className = k === subMenuIdx ? 'opt focus' : 'opt';
    var el = opts[subMenuIdx], list = el && el.parentNode;
    if (list) {
      if (el.offsetTop < list.scrollTop) list.scrollTop = el.offsetTop;
      else if (el.offsetTop + el.offsetHeight > list.scrollTop + list.clientHeight)
        list.scrollTop = el.offsetTop + el.offsetHeight - list.clientHeight;
    }
  }
  function pickSub(i) {
    var item = subList[i];
    closeSubMenu();
    if (!item) return;
    subCurrent = item.id;
    try { localStorage.setItem(subStoreKey(), item.id); } catch (e) {}
    if (item.id === 'off') { loadSubtitle(null); flash('Subtitles off'); return; }
    flash('Loading subtitle: ' + item.label, true);
    loadSubtitle(subUrl(item.id), function (ok) { flash(ok ? 'Subtitle: ' + item.label : 'Could not load this subtitle'); });
  }
  function flash(text, keep) {
    showNotice(text);
    holdNotice = Date.now() + (keep ? 600000 : 3000);
    if (!keep) setTimeout(function () { if (Date.now() >= holdNotice) hideNotice(); }, 3000);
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

  function getServer() { try { return localStorage.getItem('server') || ''; } catch (e) { return ''; } }
  function setServer(s) { try { localStorage.setItem('server', String(s).replace(/\/+$/, '')); } catch (e) {} }
  function rememberServer(p) {
    if (p.server) { setServer(p.server); return; }
    var m = p.url && /^(https?:\/\/[^\/]+)\/v\//.exec(p.url);
    if (m) setServer(m[1]);
  }
  function loadConfig(done) {
    if (getServer()) { done(); return; }
    var xhr = new XMLHttpRequest();
    xhr.onreadystatechange = function () {
      if (xhr.readyState !== 4) return;
      try { var c = JSON.parse(xhr.responseText); if (c && c.server) setServer(c.server); } catch (e) {}
      done();
    };
    try { xhr.open('GET', 'config.json'); xhr.send(); } catch (e) { done(); }
  }

  function splitName(n) {
    var m = /^(.*?)\s*\((\d{4})\)/.exec(n);
    return m ? { title: m[1], year: m[2] } : { title: n, year: '' };
  }
  function movieUrl(folder) { return getServer() + '/v/' + encodeURIComponent(folder); }

  // /library has Jellyfin titles and posters; older servers only have /movies (folder names).
  function fetchLibrary(server, done) {
    var xhr = new XMLHttpRequest();
    xhr.onreadystatechange = function () {
      if (xhr.readyState !== 4) return;
      var list = null;
      try { list = xhr.status === 200 ? JSON.parse(xhr.responseText) : null; } catch (e) {}
      if (list) { done(list); return; }
      var old = new XMLHttpRequest();
      old.onreadystatechange = function () {
        if (old.readyState !== 4) return;
        var names = null;
        try { names = old.status === 200 ? JSON.parse(old.responseText) : null; } catch (e) {}
        done(names && names.map(function (n) {
          var s = splitName(n);
          return { folder: n, title: s.title, year: s.year, poster: false };
        }));
      };
      old.open('GET', server + '/movies');
      old.send();
    };
    xhr.open('GET', server + '/library');
    xhr.send();
  }

  // Library order, chosen with the button at the top right and remembered.
  function getSort() {
    var v = null;
    try { v = localStorage.getItem('sort'); } catch (e) {}
    for (var i = 0; i < SORTS.length; i++) if (SORTS[i].id === v) return v;
    return 'alpha';
  }
  function sortLabel(id) { for (var i = 0; i < SORTS.length; i++) if (SORTS[i].id === id) return SORTS[i].label; return ''; }
  function sortMovies(list) {
    var by = getSort();
    for (var i = 0; i < list.length; i++) if (list[i].order == null) list[i].order = i;  // server order is A to Z
    function desc(field) {
      return function (a, b) {
        var x = a[field], y = b[field];
        if (x == null && y == null) return a.order - b.order;
        if (x == null) return 1;
        if (y == null) return -1;
        return x < y ? 1 : x > y ? -1 : a.order - b.order;
      };
    }
    list.sort(by === 'alpha' ? function (a, b) { return a.order - b.order; } : desc(by));
    sortBtn.textContent = 'Sort: ' + sortLabel(by);
    var arrow = document.createElement('span');  // drawn with CSS: the TV font has no arrow glyph
    arrow.className = 'arrow';
    sortBtn.appendChild(arrow);
    return list;
  }
  function setSortFocus(on) {
    sortFocus = on;
    sortBtn.className = on ? 'focus' : '';
    var items = cards();
    for (var k = 0; k < items.length; k++) items[k].className = !on && k === focusIdx ? 'card focus' : 'card';
    if (on) scrollShelf(0);
  }
  function openSortMenu() {
    sortMenu.innerHTML = '';
    var cur = getSort();
    for (var i = 0; i < SORTS.length; i++) {
      var o = document.createElement('div');
      o.className = 'opt';
      if (SORTS[i].id === cur) o.appendChild(dot());
      o.appendChild(document.createTextNode(SORTS[i].label));
      if (SORTS[i].id === cur) sortIdx = i;
      (function (idx) {
        o.addEventListener('mouseover', function () { setSortIdx(idx); });
        o.addEventListener('click', function () { pickSort(idx); });
      })(i);
      sortMenu.appendChild(o);
    }
    sortMenu.style.display = 'block';
    setSortIdx(sortIdx);
  }
  function sortMenuOpen() { return sortMenu.style.display === 'block'; }
  function setSortIdx(i) {
    var opts = sortMenu.children;
    sortIdx = Math.max(0, Math.min(opts.length - 1, i));
    for (var k = 0; k < opts.length; k++) opts[k].className = k === sortIdx ? 'opt focus' : 'opt';
  }
  function pickSort(i) {
    sortMenu.style.display = 'none';
    try { localStorage.setItem('sort', SORTS[i].id); } catch (e) {}
    movies = sortMovies(movies);
    focusIdx = 0;
    drawLibrary();
    setSortFocus(false);
  }

  function showHome() {
    hideNotice();
    osd.style.display = 'none';
    subEl.innerHTML = '';
    home.style.display = 'block';
    var server = getServer();
    if (!server) { library.style.display = 'none'; sortBtn.style.display = 'none'; help.style.display = 'block'; return; }
    help.style.display = 'none';
    library.style.display = 'block';
    fetchLibrary(server, function (list) {
      if (!list) {
        movies = [];
        library.textContent = 'Could not reach ' + server + '. Trying again every few seconds, or press OK to try now.';
        clearTimeout(retryTimer);
        retryTimer = setTimeout(function () { if (!current && home.style.display === 'block') showHome(); }, 3000);
        return;
      }
      movies = sortMovies(list);
      sortBtn.style.display = 'block';
      drawLibrary();
      if (sortFocus) setSortFocus(true);
    });
  }

  function drawLibrary() {
    library.innerHTML = '';
    shelf = null;
    if (!movies.length) { library.textContent = 'No movies found'; return; }
    shelf = document.createElement('div');
    shelf.id = 'shelf';
    library.appendChild(shelf);
    shelfY = 0;
    var server = getServer();
    for (var i = 0; i < movies.length; i++) {
      var m = movies[i], card = document.createElement('div'), art = document.createElement('div');
      card.className = 'card';
      art.className = 'art';
      if (m.poster) {
        var img = document.createElement('img');
        img.src = server + '/p/' + encodeURIComponent(m.folder) + '.jpg';
        art.appendChild(img);
      } else {
        art.className = 'art blank';
        art.textContent = m.title;
      }
      var pos = savedPosition(movieUrl(m.folder));
      if (pos) {
        var badge = document.createElement('span');
        badge.className = 'resume';
        badge.textContent = fmt(pos);
        art.appendChild(badge);
      }
      card.appendChild(art);
      var name = document.createElement('div');
      name.className = 'name';
      name.textContent = m.title + (m.year ? ' (' + m.year + ')' : '');
      card.appendChild(name);
      (function (idx) {
        card.addEventListener('mouseover', function () { setFocus(idx); });
        card.addEventListener('click', function () { pickMovie(idx); });
      })(i);
      shelf.appendChild(card);
    }
    var foot = document.createElement('div');  // after the last row, seen only when scrolled to the end
    foot.className = 'foot';
    foot.textContent = 'Cartucho ' + VERSION;
    shelf.appendChild(foot);
    setFocus(focusIdx);
  }

  function cards() { return shelf ? shelf.querySelectorAll('.card') : []; }
  // Rows slide instead of jumping. The row below the focused one shows a strip of its posters, so it's
  // clear there's more.
  function scrollShelf(y) {
    if (!shelf) return;
    var max = Math.max(0, shelf.offsetHeight - library.clientHeight);
    shelfY = Math.max(0, Math.min(max, y));
    var t = 'translateY(' + (-shelfY) + 'px)';
    shelf.style.webkitTransform = t;
    shelf.style.transform = t;
  }
  function columns() {
    var items = cards(), n = 1;
    while (n < items.length && items[n].offsetTop === items[0].offsetTop) n++;
    return n;
  }

  function setFocus(i) {
    var items = cards();
    if (!items.length) return;
    focusIdx = Math.max(0, Math.min(items.length - 1, i));
    sortFocus = false;
    sortBtn.className = '';
    for (var k = 0; k < items.length; k++) items[k].className = k === focusIdx ? 'card focus' : 'card';
    var el = items[focusIdx];
    var last = focusIdx >= items.length - columns();
    if (el.offsetTop < shelfY + 12) scrollShelf(el.offsetTop - 12);
    else if (el.offsetTop + el.offsetHeight > shelfY + library.clientHeight - (last ? 0 : PEEK))
      scrollShelf(last ? shelf.offsetHeight : el.offsetTop + el.offsetHeight - library.clientHeight + PEEK);
  }

  // A movie stopped halfway asks whether to resume or start over.
  function pickMovie(i) {
    var m = movies[i];
    if (!m) return;
    var pos = savedPosition(movieUrl(m.folder));
    if (!pos) { playMovie(i, false); return; }
    choiceMovie = i;
    choice.innerHTML = '';
    var h = document.createElement('div');
    h.className = 'title';
    h.textContent = m.title;
    choice.appendChild(h);
    var opts = ['Resume at ' + fmt(pos), 'Start from the beginning'];
    for (var k = 0; k < opts.length; k++) {
      var o = document.createElement('div');
      o.className = 'opt';
      o.textContent = opts[k];
      (function (idx) {
        o.addEventListener('mouseover', function () { setChoice(idx); });
        o.addEventListener('click', function () { choose(idx); });
      })(k);
      choice.appendChild(o);
    }
    choice.style.display = 'block';
    setChoice(0);
  }
  function setChoice(i) {
    var opts = choice.querySelectorAll('.opt');
    choiceIdx = Math.max(0, Math.min(opts.length - 1, i));
    for (var k = 0; k < opts.length; k++) opts[k].className = k === choiceIdx ? 'opt focus' : 'opt';
  }
  function closeChoice() { choice.style.display = 'none'; choiceMovie = -1; }
  function choose(i) {
    var m = choiceMovie;
    closeChoice();
    playMovie(m, i === 1);
  }

  function playMovie(i, fromStart) {
    var m = movies[i];
    if (!m) return;
    fromList = true;
    var p = { url: movieUrl(m.folder), subtitle: getServer() + '/s/' + encodeURIComponent(m.folder) + '.vtt',
              title: m.title };
    if (fromStart) p.start = 0;
    play(p);
  }

  // Audio: files often carry a dubbed track marked as default. The server says which track is in the
  // original language, and the yellow button cycles through the tracks.
  function audioUrl(p) {
    if (p.audio) return p.audio;
    var m = /^(.*)\/v\/([^\/?#]+)$/.exec(p.url || '');
    return m ? m[1] + '/a/' + m[2] + '.json' : null;
  }
  function loadAudio(url) {
    audioInfo = null; audioApplied = false;
    if (!url) return;
    var xhr = new XMLHttpRequest();
    xhr.open('GET', url);
    xhr.onload = function () {
      if (xhr.status !== 200) return;
      try { audioInfo = JSON.parse(xhr.responseText); } catch (e) { return; }
      applyAudio();
    };
    xhr.send();
  }
  function tracks() { var t = video.audioTracks; return t && t.length > 1 ? t : null; }
  function enabledTrack(t) { for (var i = 0; i < t.length; i++) if (t[i].enabled) return i; return 0; }
  function enableTrack(t, n) { for (var i = 0; i < t.length; i++) t[i].enabled = (i === n); }
  function applyAudio() {
    var t = tracks();
    if (audioApplied || !t || !audioInfo || audioInfo.pick == null || audioInfo.pick >= t.length) return;
    audioApplied = true;
    if (enabledTrack(t) !== audioInfo.pick) enableTrack(t, audioInfo.pick);
  }
  function trackName(t, n) {
    var info = audioInfo && audioInfo.tracks && audioInfo.tracks[n];
    var name = (info && (info.title || info.lang)) || t[n].label || t[n].language || '';
    return (n + 1) + ' of ' + t.length + (name ? ': ' + name : '');
  }
  function nextAudio() {
    var t = tracks();
    if (!t) { showNotice(video.audioTracks ? 'This movie has one audio track' : 'This TV does not let the app change the audio'); }
    else { var n = (enabledTrack(t) + 1) % t.length; audioApplied = true; enableTrack(t, n); showNotice('Audio ' + trackName(t, n)); }
    holdNotice = Date.now() + 3000;
    setTimeout(function () { if (Date.now() >= holdNotice) hideNotice(); }, 3000);
  }

  function libraryActive() { return !current && home.style.display === 'block' && library.style.display === 'block'; }

  function play(p) {
    savePosition(true);
    current = { url: p.url, title: p.title || '' };
    home.style.display = 'none';
    showNotice(p.title ? 'Loading ' + p.title : 'Loading');
    closeSubMenu();
    setupSubtitles(p);
    loadAudio(audioUrl(p));
    var start = typeof p.start === 'number' ? p.start : (p.resume === false ? 0 : savedPosition(p.url));
    pendingSeek = start > 0 ? start : null;
    video.src = p.url;
    video.load();
    var pr = video.play();
    if (pr && pr['catch']) pr['catch'](function () {});
  }

  // Back from a movie picked in the list returns to the list; anything else closes the app.
  function stopAndClose(forceClose) {
    savePosition(true);
    try { video.pause(); video.removeAttribute('src'); video.load(); } catch (e) {}
    current = null;
    if (fromList && !forceClose) { fromList = false; showHome(); return; }
    fromList = false;
    if (window.PalmSystem && window.PalmSystem.platformBack) window.PalmSystem.platformBack();
    else window.close();
  }

  function togglePlay() { if (video.paused) video.play(); else video.pause(); showOsd(video.paused); }
  function seekBy(d) { seekTo(video.currentTime + d); }
  function seekTo(t) { video.currentTime = Math.max(0, Math.min(video.duration || 0, t)); showOsd(); }

  function handleLaunch(raw) {
    var p = parseParams(raw);
    rememberServer(p);
    switch (p.action) {
      case 'stop': stopAndClose(true); return;
      case 'pause': video.pause(); showOsd(true); return;
      case 'play': video.play(); showOsd(); return;
      case 'toggle': togglePlay(); return;
      case 'seek': if (typeof p.position === 'number') seekTo(p.position); return;
    }
    if (!p.url) {
      if (!current) showHome();
      return;
    }
    fromList = false;
    if (current && p.url === current.url && video.src && !video.ended) {
      if (p.subtitle) loadSubtitle(p.subtitle);
      if (typeof p.start === 'number') seekTo(p.start);
      if (video.paused) video.play();
      return;
    }
    play(p);
  }

  video.addEventListener('loadedmetadata', function () {
    applyAudio();
    if (pendingSeek && pendingSeek < video.duration - RESUME_TAIL) {
      video.currentTime = pendingSeek;
      showNotice('Resuming at ' + fmt(pendingSeek), 'Press Down to start from the beginning');
      holdNotice = Date.now() + 5000;
      setTimeout(function () { if (Date.now() >= holdNotice) hideNotice(); }, 5000);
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
    if (subMenuOpen()) {
      if (k === 38) setSubFocus(subMenuIdx - 1);
      else if (k === 40) setSubFocus(subMenuIdx + 1);
      else if (k === 33) setSubFocus(subMenuIdx - 8);
      else if (k === 34) setSubFocus(subMenuIdx + 8);
      else if (k === 13) pickSub(subMenuIdx);
      else if (k === 461 || k === 8 || k === 406) closeSubMenu();
      else return;
      e.preventDefault();
      return;
    }
    if (choiceMovie >= 0) {
      if (k === 38) setChoice(choiceIdx - 1);
      else if (k === 40) setChoice(choiceIdx + 1);
      else if (k === 13 || k === 415) choose(choiceIdx);
      else if (k === 461 || k === 8) closeChoice();
      else return;
      e.preventDefault();
      return;
    }
    if (current && k === 40 && Date.now() < holdNotice) {    // Down during "Resuming at": start over
      holdNotice = 0;
      hideNotice();
      seekTo(0);
      e.preventDefault();
      return;
    }
    if (libraryActive() && !movies.length && (k === 13 || k === 415)) { showHome(); e.preventDefault(); return; }
    if (sortMenuOpen()) {
      if (k === 38) setSortIdx(sortIdx - 1);
      else if (k === 40) setSortIdx(sortIdx + 1);
      else if (k === 13 || k === 415) pickSort(sortIdx);
      else if (k === 461 || k === 8) sortMenu.style.display = 'none';
      else return;
      e.preventDefault();
      return;
    }
    if (libraryActive() && movies.length && sortFocus) {
      if (k === 40 || k === 34) setSortFocus(false);              // Down: back to the movies
      else if (k === 13) openSortMenu();
      else if (k === 461 || k === 8) stopAndClose(true);
      else if (k !== 37 && k !== 38 && k !== 39) return;
      e.preventDefault();
      return;
    }
    if (libraryActive() && movies.length) {
      if ((k === 38 || k === 33) && focusIdx < columns()) { setSortFocus(true); e.preventDefault(); return; }  // Up from the first row
      if (k === 37) setFocus(focusIdx - 1);                       // Left
      else if (k === 39) setFocus(focusIdx + 1);                  // Right
      else if (k === 38 || k === 33) setFocus(focusIdx - columns()); // Up, Channel up
      else if (k === 40 || k === 34) setFocus(focusIdx + columns()); // Down, Channel down
      else if (k === 13 || k === 415) pickMovie(focusIdx);        // OK, Play
      else if (k === 461 || k === 8) stopAndClose(true);          // Back
      else return;
      e.preventDefault();
      return;
    }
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
    } else if (k === 405) {                              // Yellow: next audio track
      nextAudio();
    } else if (k === 406) {                              // Blue: subtitle menu
      openSubMenu();
    } else if (k === 461 || k === 413 || k === 8) {      // Back, Stop
      stopAndClose();
    } else {
      return;
    }
    e.preventDefault();
  });

  document.addEventListener('visibilitychange', function () { if (document.hidden) savePosition(true); });
  document.addEventListener('webOSRelaunch', function (e) { handleLaunch(e.detail); });
  $('version').textContent = 'Version ' + VERSION;  // on the help screen
  sortBtn.addEventListener('click', function () { setSortFocus(true); openSortMenu(); });
  sortBtn.addEventListener('mouseover', function () { if (!sortMenuOpen()) setSortFocus(true); });
  loadConfig(function () {
    handleLaunch(window.PalmSystem ? window.PalmSystem.launchParams
      : (location.hash.length > 1 ? decodeURIComponent(location.hash.slice(1)) : null));
  });
})();
