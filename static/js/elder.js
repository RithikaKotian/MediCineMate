/* MedicineMate 2.0 Elderly Screen Controller
   - Displays current time, date, name, and upcoming medicine information
   - Plays cached gTTS voice reminders (English/Kannada) with SpeechSynthesis fallback
   - Provides large "I Have Taken My Medicine" and "Remind Me Later" buttons
*/

(function () {
  var cfg = window.ELDER_CONFIG;
  if (!cfg || cfg.invalid) return;

  var STORAGE_KEY = "mm2_elder_started_" + cfg.elderId;
  var AUTO_RELOAD_MS = 4 * 60 * 60 * 1000;

  var screenStart = document.getElementById("screen-start");
  var screenNormal = document.getElementById("screen-normal");
  var screenReminder = document.getElementById("screen-reminder");
  var screenThankyou = document.getElementById("screen-thankyou");

  var btnStart = document.getElementById("btn-start");
  var btnConfirm = document.getElementById("btn-confirm");
  var btnSnooze = document.getElementById("btn-snooze");
  var btnListen = document.getElementById("btn-listen");

  var clockEl = document.getElementById("elder-clock");
  var dateEl = document.getElementById("elder-date");
  var greetingEl = document.getElementById("elder-greeting");
  var earlyBanner = document.getElementById("early-banner");

  var upcomingBox = document.getElementById("upcoming-box");
  var upcomingTitle = document.getElementById("upcoming-title");
  var upcomingMedEl = document.getElementById("upcoming-med");
  var upcomingMetaEl = document.getElementById("upcoming-meta");

  var reminderBadgeEl = document.getElementById("reminder-badge");
  var reminderTextEl = document.getElementById("reminder-text");
  var instructionTextEl = document.getElementById("instruction-text");
  var thankyouTextEl = document.getElementById("thankyou-text");

  var audioPlayer = new Audio();
  var currentLogId = null;
  var currentAudioUrl = null;
  var currentMessage = "";
  var currentLang = cfg.language || "en";
  var isReminderActive = false;
  var isThankYouShowing = false;
  var lastSpokenAt = 0;
  var repeatIntervalMs = 5 * 60 * 1000;
  var playedEarlyKeys = {};
  var pendingReload = false;

  function setActiveScreen(mode) {
    screenStart.classList.add("elder-hidden");
    screenNormal.classList.add("elder-hidden");
    screenReminder.classList.add("elder-hidden");
    screenThankyou.classList.add("elder-hidden");

    if (mode === "start") screenStart.classList.remove("elder-hidden");
    else if (mode === "normal") screenNormal.classList.remove("elder-hidden");
    else if (mode === "reminder") screenReminder.classList.remove("elder-hidden");
    else if (mode === "thankyou") screenThankyou.classList.remove("elder-hidden");
  }

  function updateClock() {
    var now = new Date();
    var hours = now.getHours();
    var mins = String(now.getMinutes()).padStart(2, "0");
    var ampm = hours >= 12 ? "PM" : "AM";
    var h12 = hours % 12 || 12;
    clockEl.textContent = h12 + ":" + mins + " " + ampm;

    var opts = { weekday: "long", month: "long", day: "numeric", year: "numeric" };
    dateEl.textContent = now.toLocaleDateString(currentLang === "kn" ? "kn-IN" : "en-US", opts);
  }

  function requestWakeLock() {
    if ("wakeLock" in navigator) {
      navigator.wakeLock.request("screen").catch(function () {});
    }
  }

  document.addEventListener("visibilitychange", function () {
    if (document.visibilityState === "visible" && localStorage.getItem(STORAGE_KEY) === "1") {
      requestWakeLock();
    }
  });

  function stopVoice() {
    try {
      audioPlayer.pause();
      audioPlayer.currentTime = 0;
    } catch (e) {}
    if ("speechSynthesis" in window) {
      try { window.speechSynthesis.cancel(); } catch (e) {}
    }
  }

  function speakFallback(text, lang) {
    if (!("speechSynthesis" in window) || !text) return;
    try {
      window.speechSynthesis.cancel();
      var utter = new SpeechSynthesisUtterance(text);
      utter.lang = lang === "kn" ? "kn-IN" : "en-US";
      utter.rate = 0.92;
      window.speechSynthesis.speak(utter);
    } catch (e) {}
  }

  function playVoice(audioUrl, messageText, lang) {
    stopVoice();
    if (audioUrl) {
      audioPlayer.src = audioUrl;
      var p = audioPlayer.play();
      if (p && typeof p.catch === "function") {
        p.catch(function () { speakFallback(messageText, lang); });
      }
    } else {
      speakFallback(messageText, lang);
    }
  }

  function applyLocalizedLabels(lang, snoozeMins) {
    currentLang = lang || "en";
    if (lang === "kn") {
      greetingEl.textContent = "ನಮಸ್ಕಾರ, " + cfg.elderName;
      upcomingTitle.textContent = "ಮುಂದಿನ ಔಷಧಿ";
      btnConfirm.textContent = "ನಾನು ನನ್ನ ಔಷಧಿ ತೆಗೆದುಕೊಂಡಿದ್ದೇನೆ";
      btnSnooze.textContent = "ನಂತರ ನೆನಪಿಸಿ (" + snoozeMins + " ನಿಮಿಷ)";
      btnListen.textContent = "ಮತ್ತೊಮ್ಮೆ ಕೇಳಿ";
      thankyouTextEl.textContent = "ಧನ್ಯವಾದಗಳು!";
    } else {
      greetingEl.textContent = "Hello, " + cfg.elderName;
      upcomingTitle.textContent = "Next Medicine";
      btnConfirm.textContent = "I Have Taken My Medicine";
      btnSnooze.textContent = "Remind Me Later (" + snoozeMins + " min)";
      btnListen.textContent = "Listen Again";
      thankyouTextEl.textContent = "Thank You!";
    }
  }

  function renderUpcoming(upcoming, lang) {
    if (!upcoming) {
      upcomingBox.classList.add("elder-hidden");
      return;
    }
    upcomingBox.classList.remove("elder-hidden");
    upcomingMedEl.textContent = upcoming.name + " (" + upcoming.dosage_info + ")";
    var metaParts = [upcoming.label + " • " + upcoming.scheduled_time_12h];
    if (upcoming.instruction) metaParts.push(upcoming.instruction);
    if (upcoming.is_tomorrow_or_later) {
      metaParts.push(lang === "kn" ? "ಮುಂದಿನ ದಿನ" : "Next scheduled day");
    }
    upcomingMetaEl.textContent = metaParts.join(" — ");
  }

  function pollStatus() {
    if (isThankYouShowing) return;

    var url = "/api/elder/" + cfg.elderId + "/status?token=" + encodeURIComponent(cfg.token);
    fetch(url, { cache: "no-store" })
      .then(function (resp) { return resp.ok ? resp.json() : null; })
      .then(function (data) {
        if (!data) return;

        if (data.active) {
          var newLog = currentLogId !== data.log_id;
          currentLogId = data.log_id;
          currentAudioUrl = data.audio_url;
          currentMessage = data.message;
          isReminderActive = true;
          repeatIntervalMs = Math.max(1, data.repeat_interval_minutes || 5) * 60 * 1000;

          applyLocalizedLabels(data.language, data.snooze_minutes || 10);
          reminderBadgeEl.textContent = data.label + " • " + (data.scheduled_time_12h || data.scheduled_time);

          if (data.language === "kn") {
            reminderTextEl.textContent = data.medicines;
          } else {
            reminderTextEl.textContent = data.medicines;
          }

          var details = [];
          if (data.dosages && data.dosages.length > 0) details.push(data.dosages.join(", "));
          if (data.instructions && data.instructions.length > 0) details.push(data.instructions.join(" • "));

          if (details.length > 0) {
            instructionTextEl.textContent = details.join(" — ");
            instructionTextEl.classList.remove("elder-hidden");
          } else {
            instructionTextEl.classList.add("elder-hidden");
          }

          if ((data.snoozes_remaining || 0) > 0) {
            btnSnooze.classList.remove("elder-hidden");
          } else {
            btnSnooze.classList.add("elder-hidden");
          }

          earlyBanner.classList.add("elder-hidden");
          setActiveScreen("reminder");

          var nowMs = Date.now();
          if (newLog || nowMs - lastSpokenAt >= repeatIntervalMs) {
            lastSpokenAt = nowMs;
            playVoice(data.audio_url, data.message, data.language);
          }
        } else {
          currentLogId = null;
          isReminderActive = false;
          applyLocalizedLabels(data.language || cfg.language, 10);
          renderUpcoming(data.upcoming, data.language || cfg.language);
          setActiveScreen("normal");

          if (data.early_reminder && data.early_reminder.key) {
            earlyBanner.textContent = data.early_reminder.message;
            earlyBanner.classList.remove("elder-hidden");
            if (!playedEarlyKeys[data.early_reminder.key]) {
              playedEarlyKeys[data.early_reminder.key] = true;
              playVoice(
                data.early_reminder.audio_url,
                data.early_reminder.message,
                data.early_reminder.language
              );
            }
          } else {
            earlyBanner.classList.add("elder-hidden");
          }

          if (pendingReload) location.reload();
        }
      })
      .catch(function () {});
  }

  function handleConfirm() {
    if (!currentLogId) return;
    stopVoice();
    btnConfirm.disabled = true;

    var url = "/api/elder/" + cfg.elderId + "/confirm?token=" + encodeURIComponent(cfg.token);
    fetch(url, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ log_id: currentLogId })
    })
      .then(function () {
        isReminderActive = false;
        currentLogId = null;
        isThankYouShowing = true;
        setActiveScreen("thankyou");
        setTimeout(function () {
          isThankYouShowing = false;
          btnConfirm.disabled = false;
          setActiveScreen("normal");
          pollStatus();
        }, 4000);
      })
      .catch(function () {
        btnConfirm.disabled = false;
      });
  }

  function handleSnooze() {
    if (!currentLogId) return;
    stopVoice();
    btnSnooze.disabled = true;

    var url = "/api/elder/" + cfg.elderId + "/snooze?token=" + encodeURIComponent(cfg.token);
    fetch(url, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ log_id: currentLogId })
    })
      .then(function () {
        isReminderActive = false;
        currentLogId = null;
        btnSnooze.disabled = false;
        setActiveScreen("normal");
        pollStatus();
      })
      .catch(function () {
        btnSnooze.disabled = false;
      });
  }

  function unlockAudioAndStart() {
    localStorage.setItem(STORAGE_KEY, "1");
    requestWakeLock();

    try {
      var AudioCtx = window.AudioContext || window.webkitAudioContext;
      if (AudioCtx) {
        var ctx = new AudioCtx();
        if (ctx.state === "suspended") ctx.resume();
      }
    } catch (e) {}

    if ("speechSynthesis" in window) {
      try {
        window.speechSynthesis.speak(new SpeechSynthesisUtterance(""));
      } catch (e) {}
    }

    startMainLoop();
  }

  function startMainLoop() {
    applyLocalizedLabels(cfg.language, 10);
    setActiveScreen("normal");
    updateClock();
    setInterval(updateClock, 1000);
    pollStatus();
    setInterval(pollStatus, 10000);

    setTimeout(function () {
      if (!isReminderActive && !isThankYouShowing) location.reload();
      else pendingReload = true;
    }, AUTO_RELOAD_MS);
  }

  btnStart.addEventListener("click", unlockAudioAndStart);
  btnConfirm.addEventListener("click", handleConfirm);
  btnSnooze.addEventListener("click", handleSnooze);
  btnListen.addEventListener("click", function () {
    playVoice(currentAudioUrl, currentMessage, currentLang);
  });

  if (localStorage.getItem(STORAGE_KEY) === "1") {
    requestWakeLock();
    startMainLoop();
  } else {
    setActiveScreen("start");
  }
})();
