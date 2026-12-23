/* Voice controls: dictation into any [data-dictate] field, and the hands-free assistant loop (#voice-loop).
 *
 * Speech-to-text: server (/api/v1/voice/transcribe: Groq Whisper -> OpenAI) when configured, else the browser's
 * SpeechRecognition. Text-to-speech: server (/api/v1/voice/speak: ElevenLabs -> OpenAI), else speechSynthesis.
 * Every failure ends in a visible message; the page and its typed forms keep working without this script.
 * Voice never writes anything by itself: it fills an input or asks the assistant a question.
 * Privacy (config.local_only, PDPL kill switch): no server engines and no browser SpeechRecognition (Chrome sends
 * the audio to Google); reading aloud uses on-device voices only (SpeechSynthesisVoice.localService).
 */
(function () {
  'use strict';

  var API = '/api/v1/voice';
  var HEADERS = { 'X-Requested-With': 'fetch' };
  var Recognition = window.SpeechRecognition || window.webkitSpeechRecognition;
  var MIC_SVG = '<svg viewBox="0 0 24 24" width="18" height="18" aria-hidden="true" focusable="false">' +
    '<path fill="currentColor" d="M12 14a3 3 0 0 0 3-3V5a3 3 0 0 0-6 0v6a3 3 0 0 0 3 3zm5-3a5 5 0 0 1-10 0H5a7 7 0 0 0 6 6.92V21h2v-3.08A7 7 0 0 0 19 11z"/></svg>';

  function isArabic() { return document.documentElement.lang === 'ar'; }
  function lang() { return isArabic() ? 'ar' : 'en'; }
  function locale() { return isArabic() ? 'ar-EG' : 'en-US'; }
  function tr(en, ar) { return isArabic() ? ar : en; }
  var LOCAL_ONLY_MSG = ['Voice input is turned off by the privacy settings. Please type instead.',
    'الإدخال الصوتي متوقف بسبب إعدادات الخصوصية. من فضلك اكتب.'];
  function localOnly(config) { return !!(config && config.local_only); }
  function canRecord() { return !!(navigator.mediaDevices && navigator.mediaDevices.getUserMedia && window.MediaRecorder); }

  function VoiceError(message, fallback) { this.message = message; this.fallback = fallback; }

  // Web storage can throw (privacy mode, blocked cookies): every access is guarded.
  function store(kind) { try { var s = window[kind]; s.getItem('x'); return s; } catch (e) { return null; } }
  var AUDIO_PREF = 'cc-voice-audio';  // "1" after the user starts voice-only mode, "0" after they stop it
  function setAudioEnabled(on) { var s = store('localStorage'); if (s) { s.setItem(AUDIO_PREF, on ? '1' : '0'); } }

  var configPromise = null;
  function voiceConfig() {
    if (!configPromise) {
      configPromise = fetch(API + '/config', { headers: HEADERS, credentials: 'same-origin' })
        .then(function (r) { return r.ok ? r.json() : null; })
        .then(function (body) { return (body && body.data) || null; })
        .catch(function () { return null; });
    }
    return configPromise;
  }

  /* ---------- microphone: record one utterance, with optional end-of-speech detection ---------- */
  function rms(analyser, buffer) {
    analyser.getFloatTimeDomainData(buffer);
    var sum = 0;
    for (var i = 0; i < buffer.length; i++) { sum += buffer[i] * buffer[i]; }
    return Math.sqrt(sum / buffer.length);
  }

  function levelMeter(stream) {
    var Ctx = window.AudioContext || window.webkitAudioContext;
    if (!Ctx) { return null; }
    var ctx = new Ctx();
    var analyser = ctx.createAnalyser();
    analyser.fftSize = 1024;
    ctx.createMediaStreamSource(stream).connect(analyser);
    var buffer = new Float32Array(analyser.fftSize);
    return { level: function () { return rms(analyser, buffer); }, close: function () { ctx.close().catch(function () {}); } };
  }

  function pickMime() {
    var types = ['audio/webm;codecs=opus', 'audio/webm', 'audio/ogg;codecs=opus', 'audio/mp4'];
    for (var i = 0; i < types.length; i++) {
      if (window.MediaRecorder.isTypeSupported && MediaRecorder.isTypeSupported(types[i])) { return types[i]; }
    }
    return '';
  }

  // options: autoStop (stop after silenceMs of quiet), waitMs (give up if nobody speaks), maxMs, threshold
  function recordUtterance(stream, options) {
    var opts = Object.assign({ autoStop: true, silenceMs: 1200, waitMs: 9000, maxMs: 30000, threshold: 0.02 }, options);
    var mime = pickMime();
    var recorder = new MediaRecorder(stream, mime ? { mimeType: mime } : undefined);
    var chunks = [];
    var meter = levelMeter(stream);
    var heard = !meter; // without a meter we cannot tell, so keep the audio
    var quietSince = null;
    var started = Date.now();
    var timer = null;

    function stop() { if (recorder.state !== 'inactive') { recorder.stop(); } }

    var done = new Promise(function (resolve) {
      recorder.ondataavailable = function (event) { if (event.data && event.data.size) { chunks.push(event.data); } };
      recorder.onstop = function () {
        clearInterval(timer);
        if (meter) { meter.close(); }
        var type = (recorder.mimeType || mime || 'audio/webm').split(';')[0];
        resolve(chunks.length && (heard || !opts.autoStop) ? new Blob(chunks, { type: type }) : null);
      };
    });
    timer = setInterval(function () {
      var now = Date.now();
      if (meter) {
        if (meter.level() > opts.threshold) { heard = true; quietSince = null; }
        else if (heard) { quietSince = quietSince || now; }
      }
      if (opts.autoStop && heard && quietSince && now - quietSince > opts.silenceMs) { stop(); }
      if (opts.autoStop && !heard && now - started > opts.waitMs) { stop(); }
      if (now - started > opts.maxMs) { stop(); }
    }, 100);
    recorder.start(250);
    return { stop: stop, done: done };
  }

  function serverTranscribe(blob) {
    var form = new FormData();
    var extension = blob.type.indexOf('ogg') >= 0 ? 'ogg' : (blob.type.indexOf('mp4') >= 0 ? 'mp4' : 'webm');
    form.append('audio', blob, 'speech.' + extension);
    form.append('lang', lang());
    return fetch(API + '/transcribe', { method: 'POST', body: form, headers: HEADERS, credentials: 'same-origin' })
      .catch(function () { throw new VoiceError(tr('Network error while sending the recording.', 'خطأ في الشبكة أثناء إرسال التسجيل.'), 'browser'); })
      .then(function (response) {
        return response.json().catch(function () { return null; }).then(function (body) {
          if (!response.ok) {
            var error = (body && body.error) || {};
            throw new VoiceError(error.message || tr('Speech recognition failed.', 'تعذر التعرف على الكلام.'),
              (error.details && error.details.fallback) || null);
          }
          return (body.data && body.data.text) || '';
        });
      });
  }

  // one phrase from the browser's own recogniser; resolves '' when nothing was heard
  function browserRecognize() {
    if (!Recognition) {
      return { stop: function () {}, done: Promise.reject(new VoiceError(
        tr('Voice input is not supported in this browser. Please type instead.', 'المتصفح لا يدعم الإدخال الصوتي. من فضلك اكتب.'))) };
    }
    var recognizer = new Recognition();
    recognizer.lang = locale();
    recognizer.interimResults = false;
    recognizer.maxAlternatives = 1;
    recognizer.continuous = false;
    var text = '';
    var done = new Promise(function (resolve, reject) {
      recognizer.onresult = function (event) {
        for (var i = event.resultIndex; i < event.results.length; i++) {
          if (event.results[i].isFinal) { text += event.results[i][0].transcript; }
        }
      };
      recognizer.onerror = function (event) {
        if (event.error === 'no-speech' || event.error === 'aborted') { return; }
        var blocked = event.error === 'not-allowed' || event.error === 'service-not-allowed';
        reject(new VoiceError(blocked ? tr('Microphone access was blocked.', 'تم منع الوصول إلى الميكروفون.')
          : tr('Browser speech recognition is unavailable.', 'التعرف على الكلام في المتصفح غير متاح.')));
      };
      recognizer.onend = function () { resolve(text.trim()); };
    });
    try { recognizer.start(); } catch (error) { return { stop: function () {}, done: Promise.reject(new VoiceError(String(error))) }; }
    return { stop: function () { try { recognizer.stop(); } catch (e) { /* already stopped */ } }, done: done };
  }

  function micError(error) {
    if (error instanceof VoiceError) { return error; }
    if (error && (error.name === 'NotAllowedError' || error.name === 'SecurityError')) {
      return new VoiceError(tr('Microphone access was blocked. Allow it in the browser to use voice.', 'تم منع الوصول إلى الميكروفون. اسمح به من المتصفح لاستخدام الصوت.'));
    }
    if (error && error.name === 'NotFoundError') { return new VoiceError(tr('No microphone was found.', 'لم يتم العثور على ميكروفون.')); }
    return new VoiceError(tr('Voice is unavailable right now. Please type instead.', 'الصوت غير متاح الآن. من فضلك اكتب.'));
  }

  /* ---------- dictate-to-input ---------- */
  function insertText(field, text) {
    if (!text) { return; }
    var start = field.selectionStart != null ? field.selectionStart : field.value.length;
    var end = field.selectionEnd != null ? field.selectionEnd : field.value.length;
    var before = field.value.slice(0, start);
    var after = field.value.slice(end);
    var piece = (before && !/\s$/.test(before) ? ' ' : '') + text.trim();
    var max = field.maxLength > 0 ? field.maxLength : Infinity;
    var value = (before + piece + after).slice(0, max);
    field.value = value;
    var caret = Math.min(before.length + piece.length, value.length);
    try { field.setSelectionRange(caret, caret); } catch (e) { /* type=search etc. */ }
    field.dispatchEvent(new Event('input', { bubbles: true }));
    field.focus();
  }

  function attachDictation(field) {
    if (field.dataset.dictateReady) { return; }
    field.dataset.dictateReady = '1';
    var button = document.createElement('button');
    button.type = 'button';
    button.className = 'mic-btn';
    button.innerHTML = MIC_SVG;
    button.setAttribute('aria-pressed', 'false');
    var label = function () { return tr('Dictate into this field', 'إملاء صوتي في هذا الحقل'); };
    button.setAttribute('aria-label', label());
    button.title = label();
    var status = document.createElement('span');
    status.className = 'voice-status small';
    status.setAttribute('role', 'status');
    status.setAttribute('aria-live', 'polite');
    field.insertAdjacentElement('afterend', button);
    var holder = field.closest('.ask-row, .dictate-row') || button;
    holder.insertAdjacentElement('afterend', status);

    var active = null;
    var useBrowser = false;

    function show(message, isError) {
      status.textContent = message || '';
      status.classList.toggle('voice-error-text', !!isError);
    }
    function reset() { active = null; button.classList.remove('recording'); button.setAttribute('aria-pressed', 'false'); }

    function runBrowser(note) {
      show(note || tr('Listening… (browser)', 'جارٍ الاستماع… (المتصفح)'));
      active = browserRecognize();
      return active.done.then(function (text) {
        insertText(field, text);
        show(text ? '' : tr('Nothing was heard.', 'لم يُسمع شيء.'));
      });
    }

    button.addEventListener('click', function () {
      if (active) { active.stop(); show(tr('Processing…', 'جارٍ المعالجة…')); return; }
      button.classList.add('recording');
      button.setAttribute('aria-pressed', 'true');
      voiceConfig().then(function (config) {
        if (localOnly(config)) { throw new VoiceError(tr(LOCAL_ONLY_MSG[0], LOCAL_ONLY_MSG[1])); }
        var server = config && config.stt && config.stt.server && canRecord() && !useBrowser;
        if (!server) { return runBrowser(); }
        return navigator.mediaDevices.getUserMedia({ audio: { echoCancellation: true, noiseSuppression: true } })
          .then(function (stream) {
            show(tr('Listening… click the microphone again to stop.', 'جارٍ الاستماع… اضغط الميكروفون مرة أخرى للإيقاف.'));
            active = recordUtterance(stream, { autoStop: true, silenceMs: 2000, waitMs: 10000, maxMs: 60000 });
            return active.done.then(function (blob) {
              stream.getTracks().forEach(function (track) { track.stop(); });
              if (!blob) { show(tr('Nothing was heard.', 'لم يُسمع شيء.')); return; }
              show(tr('Transcribing…', 'جارٍ التفريغ…'));
              return serverTranscribe(blob).then(function (text) {
                insertText(field, text);
                show(text ? '' : tr('Nothing was heard.', 'لم يُسمع شيء.'));
              }, function (error) {
                if (error.fallback === 'browser' && Recognition) {
                  useBrowser = true;
                  return runBrowser(tr('Server voice is unavailable. Please say it again (browser).', 'الصوت عبر الخادم غير متاح. قلها مرة أخرى (المتصفح).'));
                }
                throw error;
              });
            });
          });
      }).catch(function (error) { show(micError(error).message, true); }).then(reset, reset);
    });
  }

  /* ---------- text-to-speech with barge-in ---------- */
  function speak(text, stream, cfg, onState, control) {
    // the reply follows the language of the question, so the voice follows the reply, not the page
    var textLang = /[\u0600-\u06FF]/.test(text) ? 'ar' : 'en';
    // resolves 'ended' | 'interrupted' | 'unavailable' | 'blocked' (the browser's autoplay policy said no).
    // onState('playing') fires when sound really starts; control.cancelled = true stops a playback not yet started.
    control = control || {};
    var meter = stream ? levelMeter(stream) : null;
    function watch(stopPlayback, resolve) {
      if (!meter) { return function () {}; }
      var loud = 0;
      var timer = setInterval(function () {
        loud = meter.level() > 0.06 ? loud + 1 : 0;   // the speaker is echo-cancelled; a voice above this is the user
        if (loud >= 3) { clearInterval(timer); stopPlayback(); resolve('interrupted'); }
      }, 100);
      return function () { clearInterval(timer); };
    }
    function viaBrowser() {
      return new Promise(function (resolve) {
        if (!window.speechSynthesis) { resolve('unavailable'); return; }
        var utterance = new SpeechSynthesisUtterance(text);
        utterance.lang = textLang === 'ar' ? 'ar-EG' : 'en-US';
        var voices = speechSynthesis.getVoices().filter(function (v) {
          return v.lang && v.lang.indexOf(textLang) === 0 && (!localOnly(cfg) || v.localService);
        });
        if (localOnly(cfg) && !voices.length) { resolve('unavailable'); return; }  // never a cloud voice
        var voice = voices[0];
        if (voice) { utterance.voice = voice; }
        var unwatch = function () {};
        utterance.onstart = function () {
          if (control.cancelled) { speechSynthesis.cancel(); return; }
          onState('playing');
          unwatch = watch(function () { speechSynthesis.cancel(); }, resolve);
        };
        utterance.onend = function () { unwatch(); resolve('ended'); };
        utterance.onerror = function (event) { unwatch(); resolve(event && event.error === 'not-allowed' ? 'blocked' : 'unavailable'); };
        if (control.cancelled) { resolve('unavailable'); return; }
        speechSynthesis.cancel();
        speechSynthesis.speak(utterance);
      });
    }
    function viaServer() {
      return fetch(API + '/speak', {
        method: 'POST', credentials: 'same-origin',
        headers: Object.assign({ 'Content-Type': 'application/json' }, HEADERS),
        body: JSON.stringify({ text: text, lang: textLang })
      }).then(function (response) {
        if (!response.ok) { throw new VoiceError('tts'); }
        return response.blob();
      }).then(function (blob) {
        return new Promise(function (resolve, reject) {
          var url = URL.createObjectURL(blob);
          var audio = new Audio(url);
          var unwatch = function () {};
          function finish(result) { unwatch(); URL.revokeObjectURL(url); resolve(result); }
          audio.onended = function () { finish('ended'); };
          audio.onerror = function () { unwatch(); URL.revokeObjectURL(url); reject(new VoiceError('play')); };
          if (control.cancelled) { URL.revokeObjectURL(url); resolve('unavailable'); return; }
          audio.play().then(function () {
            if (control.cancelled) { audio.pause(); finish('unavailable'); return; }
            onState('playing');
            unwatch = watch(function () { audio.pause(); }, function (r) { URL.revokeObjectURL(url); resolve(r); });
          }, function (error) {
            unwatch(); URL.revokeObjectURL(url);
            // NotAllowedError = autoplay blocked: the browser voice would be blocked too, so report it as such
            if (error && error.name === 'NotAllowedError') { resolve('blocked'); return; }
            reject(new VoiceError('play'));
          });
        });
      });
    }
    onState('speaking');
    var attempt = cfg && cfg.tts && cfg.tts.server ? viaServer().catch(viaBrowser) : viaBrowser();
    return attempt.then(function (result) { if (meter) { meter.close(); } return result; });
  }

  /* ---------- transcript rendering (textContent only: never inject HTML) ---------- */
  function el(tag, className, text) {
    var node = document.createElement(tag);
    if (tag === 'p') { node.dir = 'auto'; }  // each message takes the direction of its own text
    if (className) { node.className = className; }
    if (text != null) { node.textContent = text; }
    return node;
  }

  function appendMessage(log, sender, data) {
    var empty = log.querySelector('.chat-empty');
    if (empty) { empty.remove(); }
    var item = el('li', 'message ' + (sender === 'user' ? 'message-user' : 'message-assistant'));
    if (sender === 'user') { item.appendChild(el('p', null, data)); log.appendChild(item); return; }
    var badges = el('div', 'badge-row');
    if (data.confidence === 'verified') { badges.appendChild(el('span', 'badge badge-verified', tr('Cited source', 'مصدر موثق'))); }
    if (data.confidence === 'low') { badges.appendChild(el('span', 'badge badge-low', tr('Low confidence · please check', 'ثقة منخفضة · يرجى التأكد'))); }
    if (data.confidence === 'unverified') { badges.appendChild(el('span', 'badge badge-unverified', tr('Unverified source', 'مصدر غير موثق'))); }
    if (data.kind === 'tool' && data.write) { badges.appendChild(el('span', 'badge badge-confirm', tr('Needs confirmation', 'يحتاج تأكيد'))); }
    if (data.kind === 'admin_action') { badges.appendChild(el('span', 'badge badge-confirm', tr('Admin-only task', 'مهمة للمسؤول فقط'))); }
    if (data.kind === 'refusal') { badges.appendChild(el('span', 'badge badge-escalate', tr('Safety reply', 'رد السلامة'))); }
    if (data.mode_label) { badges.appendChild(el('span', 'badge badge-mode', data.mode_label)); }
    if (badges.childNodes.length) { item.appendChild(badges); }
    item.appendChild(el('p', 'pre-line', data.text));
    if (data.interpreted_as) { item.appendChild(el('p', 'muted small', tr('Understood as: ', 'فُهم على أنه: ') + data.interpreted_as)); }
    if (data.sources && data.sources.length) {
      var sources = el('div', 'sources', tr('Sources: ', 'المصادر: '));
      data.sources.forEach(function (source) { sources.appendChild(el('span', 'chip', source)); sources.appendChild(document.createTextNode(' ')); });
      item.appendChild(sources);
    }
    if (data.actions && data.actions.length) {
      // database proposals: each button is step 1 of the confirmation gate (a POST that only shows a review page)
      var csrf = document.querySelector('input[name="csrf_token"]');
      var box = el('div', 'tool-actions');
      data.actions.forEach(function (action) {
        if (!action || typeof action.url !== 'string' || action.url.charAt(0) !== '/' || action.url.charAt(1) === '/') { return; }  // same-site only
        if (action.method === 'get') {  // a plain link to a page
          var link = el('a', 'btn btn-small', action.label);
          link.href = action.url;
          box.appendChild(link);
          return;
        }
        var form = el('form', 'inline-form');
        form.method = 'POST';
        form.action = action.url;
        var fields = Object.assign({ csrf_token: csrf ? csrf.value : '' }, action.fields || {});
        Object.keys(fields).forEach(function (name) {
          var input = el('input');
          input.type = 'hidden'; input.name = name; input.value = String(fields[name]);
          form.appendChild(input);
        });
        var button = el('button', 'btn btn-small' + (action.danger ? ' btn-danger' : ''), action.label + '…');
        button.type = 'submit';
        form.appendChild(button);
        box.appendChild(form);
      });
      item.appendChild(box);
    }
    if (data.suggested_action && data.suggested_action.url) {
      var link = el('a', 'btn btn-small', data.suggested_action.label);
      link.href = data.suggested_action.url;
      item.appendChild(link);
    }
    if (data.kind !== 'answer' && data.kind !== 'tool') { item.classList.add('kind-abstained'); }
    log.appendChild(item);
    if (data.handoff && data.handoff.text) {  // the assistant opened a staff ticket by itself
      var notice = el('li', 'message message-assistant kind-abstained');
      notice.setAttribute('role', 'status');
      notice.appendChild(el('p', 'pre-line', data.handoff.text));
      log.appendChild(notice);
    }
  }

  /* ---------- hands-free loop ---------- */
  function initVoiceLoop(panel) {
    var section = panel.closest('section') || document.body;
    var toggle = panel.querySelector('[data-voice-toggle]');
    var transcriptToggle = panel.querySelector('[data-show-transcript]');
    var state = panel.querySelector('[data-voice-state]');
    var errorBox = panel.querySelector('[data-voice-error]');
    var log = section.querySelector('.chat-log');
    var running = false;
    var stream = null;
    var current = null;   // the recorder or recogniser in use, so Stop can end it
    var useBrowserStt = false;
    var idleRounds = 0;
    var cfg = null;

    var STATES = {
      idle: ['Voice-only mode is off.', 'وضع الصوت فقط متوقف.'],
      listening: ['Listening… speak now.', 'جارٍ الاستماع… تحدث الآن.'],
      thinking: ['Looking it up in the clinic documents…', 'جارٍ البحث في مستندات العيادة…'],
      speaking: ['Speaking… talk to interrupt.', 'جارٍ التحدث… تكلم للمقاطعة.'],
      paused: ['Paused: nothing was heard. Press Start to continue.', 'متوقف مؤقتًا: لم يُسمع شيء. اضغط ابدأ للمتابعة.']
    };
    function setState(name) {
      if (!STATES[name]) { return; }  // 'playing' from speak(): the panel already says "Speaking…"
      panel.dataset.state = name;
      if (state) { state.textContent = tr(STATES[name][0], STATES[name][1]); }
    }
    function showError(message) {
      if (!errorBox) { return; }
      errorBox.textContent = message || '';
      errorBox.hidden = !message;
    }
    function applyTranscript() {
      var hide = running && !(transcriptToggle && transcriptToggle.checked);
      section.classList.toggle('voice-only', hide);
    }
    function setRunning(value) {
      running = value;
      toggle.setAttribute('aria-pressed', value ? 'true' : 'false');
      toggle.textContent = value ? tr('Stop voice-only mode', 'إيقاف وضع الصوت فقط') : tr('Start voice-only mode', 'تشغيل وضع الصوت فقط');
      applyTranscript();
    }
    function stopAll(nextState) {
      setRunning(false);
      if (current) { try { current.stop(); } catch (e) { /* ignore */ } current = null; }
      if (window.speechSynthesis) { speechSynthesis.cancel(); }
      if (stream) { stream.getTracks().forEach(function (track) { track.stop(); }); stream = null; }
      setState(nextState || 'idle');
    }

    function listen() {
      if (!running) { return Promise.resolve(null); }
      setState('listening');
      if (!useBrowserStt && stream && cfg && cfg.stt && cfg.stt.server) {
        current = recordUtterance(stream, { autoStop: true, silenceMs: 1100, waitMs: 10000, maxMs: 20000 });
        return current.done.then(function (blob) {
          current = null;
          if (!running || !blob) { return blob ? null : ''; }
          setState('thinking');
          return serverTranscribe(blob).catch(function (error) {
            configPromise = null;  // the server now skips the failed providers; the next page check sees that
            if (error.fallback === 'browser' && Recognition) {
              useBrowserStt = true;  // for the rest of this run: no more recordings sent to a failing server
              showError(tr('Server speech recognition is unavailable; using the browser instead. Please repeat. You can also type your question below.',
                'التعرف على الكلام عبر الخادم غير متاح؛ سيتم استخدام المتصفح. من فضلك أعد. يمكنك أيضًا كتابة سؤالك بالأسفل.'));
              return listen();
            }
            throw new VoiceError(tr('Voice input is unavailable right now. Please type your question below.',
              'الإدخال الصوتي غير متاح الآن. من فضلك اكتب سؤالك بالأسفل.'));
          });
        });
      }
      current = browserRecognize();
      return current.done.then(function (text) { current = null; return text; });
    }

    function ask(question) {
      setState('thinking');
      return fetch('/api/v1/chat/messages', {
        method: 'POST', credentials: 'same-origin',
        headers: Object.assign({ 'Content-Type': 'application/json' }, HEADERS),
        body: JSON.stringify({ question: question })
      }).then(function (response) {
        return response.json().catch(function () { return null; }).then(function (body) {
          if (!response.ok) {
            throw new VoiceError((body && body.error && body.error.message) || tr('The assistant is unavailable.', 'المساعد غير متاح.'));
          }
          return body.data;
        });
      });
    }

    function loop() {
      if (!running) { return; }
      listen().then(function (text) {
        if (!running) { return; }
        if (!text) {
          idleRounds += 1;
          if (idleRounds >= 3) { stopAll('paused'); return; }
          return loop();
        }
        idleRounds = 0;
        appendMessage(log, 'user', text);
        return ask(text).then(function (reply) {
          appendMessage(log, 'assistant', reply);
          if (!running) { return; }
          return speak(reply.text, stream, cfg, setState).then(function (result) {
            if (result === 'unavailable' || result === 'blocked') {
              showError(tr('Spoken replies are unavailable; the transcript is shown instead.', 'الردود الصوتية غير متاحة؛ يتم عرض النص بدلًا منها.'));
              if (transcriptToggle) { transcriptToggle.checked = true; applyTranscript(); }
            }
            return loop();
          });
        });
      }).catch(function (error) {
        showError(micError(error).message);
        if (transcriptToggle) { transcriptToggle.checked = true; }
        stopAll('idle');
        focusTyping();  // a mic, STT or network problem never blocks the typed question box
      });
    }

    function focusTyping() {
      var field = section.querySelector('form.ask-row [name="question"]:not([type="hidden"])');
      if (field && !field.disabled) { try { field.focus({ preventScroll: true }); } catch (e) { field.focus(); } }
    }

    toggle.addEventListener('click', function () {
      if (running) { setAudioEnabled(false); stopAll('idle'); return; }
      setAudioEnabled(true);
      showError('');
      idleRounds = 0;
      voiceConfig().then(function (config) {
        cfg = config;
        if (localOnly(config)) { throw new VoiceError(tr(LOCAL_ONLY_MSG[0], LOCAL_ONLY_MSG[1])); }
        var serverStt = config && config.stt && config.stt.server && canRecord();
        if (!serverStt && !Recognition) {
          throw new VoiceError(tr('Voice input is not supported in this browser. Please type instead.', 'المتصفح لا يدعم الإدخال الصوتي. من فضلك اكتب.'));
        }
        useBrowserStt = !serverStt;
        // the microphone stream also powers barge-in, so open it whenever the browser allows
        return canRecord() ? navigator.mediaDevices.getUserMedia({ audio: { echoCancellation: true, noiseSuppression: true } }) : null;
      }).then(function (micStream) {
        stream = micStream;
        setRunning(true);
        loop();
      }).catch(function (error) { showError(micError(error).message); stopAll('idle'); focusTyping(); });
    });
    if (transcriptToggle) { transcriptToggle.addEventListener('change', applyTranscript); }
    document.addEventListener('visibilitychange', function () { if (document.hidden && running) { stopAll('idle'); } });
    setState('idle');
  }

  /* ---------- welcome greeting: once per visit, per user and role ---------- */
  // Plays by itself on entry. If the browser blocks autoplay, it retries once on the first pointer press or key
  // press anywhere on the page; the "Play greeting" button stays visible as a fallback. The sessionStorage key is
  // set once the greeting has been heard (or speech is unavailable), so a blocked greeting is tried on the next page.
  var GESTURES = ['pointerdown', 'pointerup', 'keydown'];

  function initGreeting(bubble) {
    var key = 'cc-greeted:' + (bubble.dataset.greetingKey || '');
    var session = store('sessionStorage');
    if (session && session.getItem(key)) { bubble.remove(); return; }  // already greeted in this visit
    bubble.classList.add('greeting-shown');
    var text = bubble.dataset.greetingText || '';
    var button = bubble.querySelector('[data-greeting-play]');
    var note = bubble.querySelector('[data-greeting-note]');
    var busy = false;
    var finished = false;
    var armed = false;

    function markGreeted() { if (session) { session.setItem(key, '1'); } }
    function disarm() {
      if (!armed) { return; }
      armed = false;
      GESTURES.forEach(function (name) { document.removeEventListener(name, onGesture, true); });
    }
    function onGesture(event) {
      // touch/pen presses grant the browser's user activation on release, mouse presses on press
      if (event.type === 'pointerdown' && event.pointerType && event.pointerType !== 'mouse') { return; }
      if (event.type === 'pointerup' && (!event.pointerType || event.pointerType === 'mouse')) { return; }
      if (event.type === 'keydown' && (event.key === 'Escape' || event.repeat)) { return; }
      disarm();
      play('gesture');
    }
    function armGestureRetry() {
      if (armed || finished) { return; }
      armed = true;
      GESTURES.forEach(function (name) { document.addEventListener(name, onGesture, true); });
    }

    function play(source) {   // 'auto' | 'gesture' | 'button'
      if (busy || finished) { return Promise.resolve(); }
      busy = true;
      if (button) { button.disabled = true; }
      var started = false;
      var control = { cancelled: false };
      var onState = function (name) { if (name === 'playing') { started = true; } };
      // some browsers never fire speech events when autoplay is blocked: a silent start counts as blocked
      var timeout = new Promise(function (resolve) {
        setTimeout(function () { resolve(started ? 'pending' : 'blocked'); }, source === 'auto' ? 8000 : 15000);
      });
      var playing = voiceConfig().then(function (cfg) { return speak(text, null, cfg, onState, control); });
      return Promise.race([playing, timeout])
        .then(function (result) {
          if (result === 'pending') { return playing; }  // already speaking: let it finish
          if (result === 'blocked' && !started) {
            control.cancelled = true;
            if (window.speechSynthesis) { speechSynthesis.cancel(); }
          }
          return result;
        })
        .catch(function () { return 'unavailable'; })
        .then(function (result) {
          busy = false;
          if (button) { button.disabled = false; }
          if (result === 'ended' || result === 'interrupted') {
            finished = true; disarm(); markGreeted();
            if (button) { button.hidden = true; }
            if (note) { note.textContent = ''; }
            return;
          }
          if (button) { button.hidden = false; }   // the visible fallback in every other case
          if (result === 'blocked' && source === 'auto') { armGestureRetry(); return; }
          // the retry was used, or speech is not available at all: do not keep trying on every page
          finished = true; disarm(); markGreeted();
          if (source !== 'auto' && note) {
            note.textContent = result === 'blocked'
              ? tr('Your browser blocked the spoken greeting.', 'المتصفح منع الترحيب الصوتي.')
              : tr('Spoken greeting is unavailable right now.', 'الترحيب الصوتي غير متاح الآن.');
          }
        });
    }

    if (button) {
      button.hidden = false;
      button.addEventListener('click', function () {
        disarm();
        if (finished) { finished = false; }  // an explicit press may always try again
        play('button');
      });
    }
    play('auto');
  }

  function init() {
    var greeting = document.querySelector('.greeting-bubble[data-greeting-key]');
    if (greeting) { initGreeting(greeting); }
    var fields = document.querySelectorAll('[data-dictate]');
    if (fields.length && !canRecord() && !Recognition) {
      // nothing can record: no buttons, the typed forms are unchanged
    } else {
      fields.forEach(attachDictation);
    }
    var panel = document.getElementById('voice-loop');
    if (panel) {
      panel.hidden = false;
      initVoiceLoop(panel);
    }
  }

  if (document.readyState === 'loading') { document.addEventListener('DOMContentLoaded', init); } else { init(); }
})();
