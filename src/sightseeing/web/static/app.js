(() => {
  "use strict";

  const state = {
    sessionId: new URLSearchParams(window.location.search).get("session"),
    language: "es",
    radiusM: 100,
    nearbyRadiusM: 300,
    audioEnabled: true,
    lastCoords: null,
    hasCenteredOnce: false,
    watchId: null,
    eventSource: null,
    map: null,
    userMarker: null,
    accuracyCircle: null,
    visitedLayer: null,
    previewLayer: null,
    visitedPois: new Map(),
  };

  const els = {
    gpsToggleBtn: document.getElementById("gps-toggle-btn"),
    gpsBtnLabel: document.getElementById("gps-btn-label"),
    recenterGpsBtn: document.getElementById("recenter-gps-btn"),
    visitedMapPill: document.getElementById("visited-map-pill"),
    visitedMapCount: document.getElementById("visited-map-count"),
    openNearbyBtn: document.getElementById("open-nearby-btn"),
    openSettingsBtn: document.getElementById("open-settings-btn"),
    sessionBadge: document.getElementById("session-badge"),
    statusText: document.getElementById("status-text"),
    narrationHeadline: document.getElementById("narration-headline"),
    providerPill: document.getElementById("provider-pill"),
    placeSubtitle: document.getElementById("place-subtitle"),
    narrationBody: document.getElementById("narration-body"),
    listenAudioBtn: document.getElementById("listen-audio-btn"),
    audioWrapper: document.getElementById("audio-wrapper"),
    guideAudio: document.getElementById("guide-audio"),
    poiCount: document.getElementById("poi-count"),
    poiEmpty: document.getElementById("poi-empty"),
    poiList: document.getElementById("poi-list"),
    settingsDialog: document.getElementById("settings-dialog"),
    settingLanguage: document.getElementById("setting-language"),
    settingRadius: document.getElementById("setting-radius"),
    radiusReadout: document.getElementById("radius-readout"),
    settingAudio: document.getElementById("setting-audio"),
    resetSessionBtn: document.getElementById("reset-session-btn"),
    nearbyDialog: document.getElementById("nearby-dialog"),
    nearbyOrigin: document.getElementById("nearby-origin"),
    nearbyStatus: document.getElementById("nearby-status"),
    nearbyList: document.getElementById("nearby-list"),
    nearbyGpsBtn: document.getElementById("nearby-gps-btn"),
    nearbyChips: Array.from(document.querySelectorAll("[data-nearby-radius]")),
  };

  function setStatus(badgeText, badgeKind, message) {
    els.sessionBadge.textContent = badgeText;
    els.sessionBadge.className = `pill pill-${badgeKind}`;
    els.statusText.textContent = message;
  }

  function escapeHtml(text) {
    const div = document.createElement("div");
    div.textContent = text == null ? "" : String(text);
    return div.innerHTML;
  }

  function getVisitedArray() {
    return Array.from(state.visitedPois.values()).reverse();
  }

  function initMap() {
    if (typeof window.L === "undefined") {
      setStatus("Offline", "neutral", "Map tiles require Leaflet CDN; API controls still work.");
      return;
    }

    const map = L.map("map", { zoomControl: true }).setView([-34.6083, -58.3712], 15);
    L.tileLayer("https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png", {
      maxZoom: 19,
      attribution: '&copy; <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a>',
    }).addTo(map);

    state.map = map;
    state.previewLayer = L.layerGroup().addTo(map);
    state.visitedLayer = L.layerGroup().addTo(map);

    map.on("dragstart", () => {
      state.hasCenteredOnce = true;
    });
    map.on("zoomstart", () => {
      state.hasCenteredOnce = true;
    });

    map.on("click", async (evt) => {
      const { lat, lng } = evt.latlng;
      await discoverAt(lat, lng, { recenter: false });
    });
  }

  function updateUserPosition(lat, lon, accuracyM, recenter = false) {
    state.lastCoords = {
      latitude: lat,
      longitude: lon,
      heading: state.lastCoords?.heading ?? null,
    };
    if (!state.map) return;

    const latLng = [lat, lon];
    if (!state.userMarker) {
      const icon = L.divIcon({
        className: "",
        html: '<div class="user-pulse-marker"></div>',
        iconSize: [18, 18],
        iconAnchor: [9, 9],
      });
      state.userMarker = L.marker(latLng, { icon }).addTo(state.map);
    } else {
      state.userMarker.setLatLng(latLng);
    }

    if (accuracyM && accuracyM > 0) {
      if (!state.accuracyCircle) {
        state.accuracyCircle = L.circle(latLng, {
          radius: accuracyM,
          color: "#2563eb",
          weight: 1,
          fillOpacity: 0.1,
        }).addTo(state.map);
      } else {
        state.accuracyCircle.setLatLng(latLng).setRadius(accuracyM);
      }
    }

    if (recenter || !state.hasCenteredOnce) {
      state.hasCenteredOnce = true;
      state.map.setView(latLng, Math.max(state.map.getZoom(), 16), { animate: true });
    }
  }

  function renderNarration(narration, place, audioUrl) {
    if (!narration) return;
    els.narrationHeadline.textContent = narration.headline || "Historical Guide";
    els.providerPill.textContent = narration.provider || "grounded";
    els.placeSubtitle.textContent = place ? place.display_name : "Coordinates pinned";

    const cards = Array.isArray(narration.spot_cards) ? narration.spot_cards : [];
    els.narrationBody.innerHTML = "";
    if (cards.length) {
      const labels =
        state.language === "es"
          ? {
              loc: "Ubicación",
              arch: "Arquitectura",
              hist: "Historia",
              cur: "Qué notar",
              vis: "Visitas y datos",
            }
          : {
              loc: "Location",
              arch: "Architecture",
              hist: "History",
              cur: "What to Notice",
              vis: "Visits & Tips",
            };

      cards.forEach((card) => {
        const box = document.createElement("article");
        box.className = "dossier-card";

        const heading = document.createElement("h3");
        const meta = [
          typeof card.distance_m === "number" ? `${Math.round(card.distance_m)} m` : "",
          card.direction || "",
        ]
          .filter(Boolean)
          .join(" · ");
        heading.textContent = meta ? `${card.name} (${meta})` : card.name;
        box.appendChild(heading);

        const dl = document.createElement("dl");
        dl.className = "dossier-list";

        if (card.address || (typeof card.latitude === "number" && typeof card.longitude === "number")) {
          const row = document.createElement("div");
          row.className = "dossier-row";
          const dt = document.createElement("dt");
          dt.textContent = labels.loc;
          const dd = document.createElement("dd");
          if (card.address) {
            dd.appendChild(document.createTextNode(card.address));
          }
          if (typeof card.latitude === "number" && typeof card.longitude === "number") {
            if (card.address) dd.appendChild(document.createTextNode(" · "));
            const link = document.createElement("a");
            link.href = `https://www.google.com/maps/search/?api=1&query=${card.latitude.toFixed(6)},${card.longitude.toFixed(6)}`;
            link.target = "_blank";
            link.rel = "noopener noreferrer";
            link.textContent = "Google Maps";
            dd.appendChild(link);
            dd.appendChild(
              document.createTextNode(` (${card.latitude.toFixed(5)}, ${card.longitude.toFixed(5)})`)
            );
          }
          row.append(dt, dd);
          dl.appendChild(row);
        }

        const entries = [
          [labels.arch, card.architecture],
          [labels.hist, card.history],
          [labels.cur, card.curiosity],
          [labels.vis, card.visitor_info],
        ];
        entries.forEach(([label, val]) => {
          if (!val) return;
          const row = document.createElement("div");
          row.className = "dossier-row";
          const dt = document.createElement("dt");
          dt.textContent = label;
          const dd = document.createElement("dd");
          dd.textContent = val;
          row.append(dt, dd);
          dl.appendChild(row);
        });

        box.appendChild(dl);
        els.narrationBody.appendChild(box);
      });
    } else {
      els.narrationBody.textContent = narration.chat_summary || "";
    }

    if (audioUrl) {
      els.guideAudio.src = audioUrl;
      els.audioWrapper.hidden = false;
      els.listenAudioBtn.hidden = true;
    } else {
      els.audioWrapper.hidden = true;
      els.guideAudio.removeAttribute("src");
      els.listenAudioBtn.hidden = !(
        state.sessionId && (narration.chat_summary || cards.length)
      );
    }
  }

  function renderVisitedMarkers() {
    const visited = getVisitedArray();
    const count = visited.length;
    els.poiCount.textContent = String(count);
    els.visitedMapCount.textContent = `${count} visited`;

    if (!state.map || !state.visitedLayer) return;
    state.visitedLayer.clearLayers();

    visited.forEach((poi) => {
      const markerIcon = L.divIcon({
        className: "",
        html: '<div class="visited-pin" title="Visited">&#10003;</div>',
        iconSize: [30, 30],
        iconAnchor: [15, 15],
      });
      const subline = [poi.category, poi.street].filter(Boolean).join(" · ");
      const marker = L.marker([poi.latitude, poi.longitude], { icon: markerIcon }).addTo(
        state.visitedLayer
      );
      marker.bindPopup(
        `<strong>&#10003; ${escapeHtml(poi.name)}</strong>` +
          (subline ? `<br>${escapeHtml(subline)}` : "")
      );
    });
  }

  function renderPreviewMarkers(pois) {
    if (!state.map || !state.previewLayer) return;
    state.previewLayer.clearLayers();

    (pois || []).forEach((poi, index) => {
      if (poi.poi_key && state.visitedPois.has(poi.poi_key)) return;
      const markerIcon = L.divIcon({
        className: "",
        html: `<div class="poi-pin"><span>${index + 1}</span></div>`,
        iconSize: [28, 28],
        iconAnchor: [14, 28],
      });
      const marker = L.marker([poi.latitude, poi.longitude], { icon: markerIcon }).addTo(
        state.previewLayer
      );
      marker.bindPopup(`<strong>${escapeHtml(poi.name)}</strong><br>${escapeHtml(poi.category)}`);
    });
  }

  function renderVisitedList() {
    const visited = getVisitedArray();
    els.poiEmpty.hidden = visited.length > 0;
    els.poiList.innerHTML = "";

    visited.forEach((poi) => {
      const item = document.createElement("li");
      item.className = "poi-card";

      const top = document.createElement("div");
      top.className = "poi-card-top";
      const title = document.createElement("h3");
      title.textContent = poi.name;
      const cat = document.createElement("span");
      cat.className = "pill pill-visited";
      cat.textContent = `✓ ${poi.category || "visited"}`;
      top.append(title, cat);
      item.appendChild(top);

      const badges = document.createElement("div");
      badges.className = "poi-badges";
      const distVal = typeof poi.distance_m === "number" ? `${Math.round(poi.distance_m)} m` : "";
      const dirVal = poi.relative_direction || poi.cardinal_direction || "";
      const metaParts = [
        distVal,
        dirVal,
        poi.street || "",
        poi.architectural_style || "",
        poi.start_date ? `Built ${poi.start_date}` : "",
        poi.opening_hours ? `Hours: ${poi.opening_hours}` : "",
      ].filter(Boolean);
      badges.textContent = metaParts.join(" · ");
      if (metaParts.length) item.appendChild(badges);

      if (poi.summary || poi.narrated_summary) {
        const excerpt = document.createElement("p");
        excerpt.className = "poi-excerpt";
        excerpt.textContent = poi.summary || poi.narrated_summary;
        item.appendChild(excerpt);
      }

      const actions = document.createElement("div");
      actions.className = "poi-actions";

      const focusBtn = document.createElement("button");
      focusBtn.type = "button";
      focusBtn.className = "btn btn-secondary";
      focusBtn.textContent = "Focus on Map";
      focusBtn.addEventListener("click", () => {
        if (state.map) {
          state.map.setView([poi.latitude, poi.longitude], 17, { animate: true });
        }
      });
      actions.appendChild(focusBtn);

      if (state.sessionId && poi.poi_key) {
        const narrateBtn = document.createElement("button");
        narrateBtn.type = "button";
        narrateBtn.className = "btn btn-primary";
        narrateBtn.textContent = "Narrate Stop";
        narrateBtn.addEventListener("click", () => narrateSavedPoi(poi.poi_key));
        actions.appendChild(narrateBtn);
      }

      item.appendChild(actions);

      if (poi.source_url || poi.website) {
        const details = document.createElement("details");
        details.className = "poi-details";
        const summary = document.createElement("summary");
        summary.textContent = "Verified Sources";
        details.appendChild(summary);
        [poi.source_url, poi.website].filter(Boolean).forEach((href) => {
          const p = document.createElement("p");
          const link = document.createElement("a");
          link.href = href;
          link.target = "_blank";
          link.rel = "noopener noreferrer";
          link.textContent = href;
          p.appendChild(link);
          details.appendChild(p);
        });
        item.appendChild(details);
      }

      els.poiList.appendChild(item);
    });
  }

  function upsertVisitedPois(pois) {
    (pois || []).forEach((poi) => {
      if (
        !poi ||
        !poi.poi_key ||
        typeof poi.latitude !== "number" ||
        typeof poi.longitude !== "number"
      ) {
        return;
      }
      const prev = state.visitedPois.get(poi.poi_key) || {};
      state.visitedPois.delete(poi.poi_key);
      state.visitedPois.set(poi.poi_key, { ...prev, ...poi });
    });
    renderVisitedMarkers();
    renderVisitedList();
  }

  async function ensureSession() {
    if (state.sessionId) return state.sessionId;
    const resp = await fetch("/api/sessions", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ language: state.language, radius_m: state.radiusM }),
    });
    if (!resp.ok) throw new Error("Failed to create session");
    const data = await resp.json();
    state.sessionId = data.session_id;
    const url = new URL(window.location.href);
    url.searchParams.set("session", state.sessionId);
    window.history.replaceState({}, "", url.toString());
    connectStream(state.sessionId);
    return state.sessionId;
  }

  function connectStream(sessionId) {
    if (state.eventSource) {
      state.eventSource.close();
      state.eventSource = null;
    }
    const es = new EventSource(`/api/sessions/${encodeURIComponent(sessionId)}/stream`);
    state.eventSource = es;

    es.addEventListener("connected", () => {
      setStatus("Live Sync", "live", `Connected to session ${sessionId}`);
    });

    es.addEventListener("location_update", (evt) => {
      const data = JSON.parse(evt.data);
      const coords = data.coordinates;
      if (coords) {
        updateUserPosition(coords.latitude, coords.longitude, coords.accuracy_m, false);
      }
    });

    es.addEventListener("narration", (evt) => {
      const data = JSON.parse(evt.data);
      renderNarration(data.narration, data.place, data.audio_url);
      upsertVisitedPois(data.pois || []);
      setStatus("Narrated", "live", `Updated with ${data.pois ? data.pois.length : 0} visited stops`);
    });

    es.addEventListener("audio_ready", (evt) => {
      const data = JSON.parse(evt.data);
      if (data.audio_url) {
        els.guideAudio.src = data.audio_url;
        els.audioWrapper.hidden = false;
        els.listenAudioBtn.hidden = true;
      }
    });

    es.addEventListener("session_reset", () => {
      state.visitedPois.clear();
      if (state.previewLayer) state.previewLayer.clearLayers();
      renderVisitedMarkers();
      renderVisitedList();
      setStatus("Reset", "neutral", "Visited landmarks cleared for this session.");
    });

    es.onerror = () => {
      setStatus("Reconnecting", "neutral", "Waiting for live stream reconnection...");
    };
  }

  async function loadExistingSession(sessionId) {
    const resp = await fetch(`/api/sessions/${encodeURIComponent(sessionId)}`);
    if (!resp.ok) {
      setStatus("Ready", "neutral", "Session expired or missing; start Live GPS or tap the map.");
      state.sessionId = null;
      return;
    }
    const snap = await resp.json();
    state.language = snap.language || "es";
    state.radiusM = snap.radius_m || 100;
    els.settingLanguage.value = state.language;
    els.settingRadius.value = String(state.radiusM);
    els.radiusReadout.textContent = `${state.radiusM} m`;

    if (snap.current_location) {
      updateUserPosition(
        snap.current_location.latitude,
        snap.current_location.longitude,
        snap.current_location.accuracy_m,
        false
      );
    }
    if (snap.seen_pois && snap.seen_pois.length) {
      upsertVisitedPois([...snap.seen_pois].reverse());
      if (!snap.current_location && state.map) {
        state.hasCenteredOnce = true;
        const bounds = L.latLngBounds(getVisitedArray().map((p) => [p.latitude, p.longitude]));
        state.map.fitBounds(bounds, { padding: [48, 48], maxZoom: 17 });
      }
      const latest = snap.seen_pois[0];
      renderNarration(
        {
          headline: latest.name,
          chat_summary: latest.narrated_summary || latest.summary,
          provider: "session-history",
        },
        snap.place,
        latest.audio_id ? `/api/audio/${latest.audio_id}` : null
      );
    }
    connectStream(sessionId);
  }

  async function discoverAt(lat, lon, { recenter = false } = {}) {
    setStatus("Searching", "neutral", `Checking landmarks on this block (${lat.toFixed(4)}, ${lon.toFixed(4)})...`);
    try {
      const sessionId = await ensureSession();
      const resp = await fetch("/api/discover", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          latitude: lat,
          longitude: lon,
          language: state.language,
          radius_m: state.radiusM,
          audio: false,
          session_id: sessionId,
        }),
      });
      if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
      const data = await resp.json();
      if (state.previewLayer) state.previewLayer.clearLayers();
      updateUserPosition(data.coordinates.latitude, data.coordinates.longitude, null, recenter);
      renderNarration(data.narration, data.place, data.audio_url);
      upsertVisitedPois(data.pois);
      setStatus(
        "Visited",
        "live",
        `Found ${data.pois.length} in this block · ${state.visitedPois.size} visited total.`
      );
    } catch (err) {
      setStatus("Error", "neutral", `Discovery failed: ${err.message}`);
    }
  }

  async function sendLiveStep(lat, lon, accuracyM, heading, isInitial, label = "") {
    const sessionId = await ensureSession();
    const resp = await fetch(`/api/sessions/${encodeURIComponent(sessionId)}/location`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        latitude: lat,
        longitude: lon,
        accuracy_m: accuracyM,
        heading,
        is_initial: isInitial,
        audio: !isInitial && state.audioEnabled,
        language: state.language,
        radius_m: state.radiusM,
      }),
    });
    if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
    const outcome = await resp.json();
    state.lastCoords = { latitude: lat, longitude: lon, heading: heading ?? null };
    updateUserPosition(lat, lon, accuracyM, false);

    if (outcome.should_notify && outcome.discovery) {
      if (state.previewLayer) state.previewLayer.clearLayers();
      renderNarration(
        outcome.discovery.narration,
        outcome.discovery.place,
        outcome.discovery.audio_url
      );
      upsertVisitedPois(outcome.discovery.pois);
      setStatus("New Stop", "live", label || "New historical landmark visited!");
    } else {
      const reason = outcome.skip_reason || "walking";
      setStatus("Live GPS", "live", `${label ? `${label} · ` : ""}Tracking (${reason})`);
    }
  }

  async function narrateSavedPoi(poiKey) {
    if (!state.sessionId) return;
    setStatus("Narrating", "neutral", "Preparing dedicated story & audio...");
    try {
      const url = `/api/sessions/${encodeURIComponent(state.sessionId)}/poi/${encodeURIComponent(
        poiKey
      )}/narrate?lang=${encodeURIComponent(state.language)}&audio=${state.audioEnabled}`;
      const resp = await fetch(url, { method: "POST" });
      if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
      const data = await resp.json();
      renderNarration(data.narration, null, data.audio_url);
      setStatus("Ready", "live", `Narrating ${data.poi.name}`);
    } catch (err) {
      setStatus("Error", "neutral", err.message);
    }
  }

  function toggleGps() {
    if (state.watchId !== null) {
      navigator.geolocation.clearWatch(state.watchId);
      state.watchId = null;
      els.gpsToggleBtn.setAttribute("aria-pressed", "false");
      els.gpsBtnLabel.textContent = "Start Live GPS";
      setStatus("Paused", "neutral", "Browser GPS tracking stopped.");
      return;
    }

    if (!("geolocation" in navigator)) {
      setStatus("Unsupported", "neutral", "Geolocation is unavailable in this browser.");
      return;
    }

    let firstFix = true;
    els.gpsToggleBtn.setAttribute("aria-pressed", "true");
    els.gpsBtnLabel.textContent = "Stop Live GPS";
    setStatus("GPS Active", "live", "Waiting for GPS lock...");

    state.watchId = navigator.geolocation.watchPosition(
      async (pos) => {
        const { latitude, longitude, accuracy, heading } = pos.coords;
        await sendLiveStep(
          latitude,
          longitude,
          accuracy,
          Number.isFinite(heading) ? heading : null,
          firstFix,
          "Live GPS"
        );
        firstFix = false;
      },
      (err) => {
        setStatus(
          "GPS Error",
          "neutral",
          `${err.message} Browser GPS requires HTTPS on non-localhost URLs (use Tailscale HTTPS or Telegram Share Live Location).`
        );
      },
      { enableHighAccuracy: true, maximumAge: 5000, timeout: 15000 }
    );
  }

  function getBrowserLocationOnce() {
    return new Promise((resolve, reject) => {
      if (!("geolocation" in navigator)) {
        reject(new Error("Geolocation is unavailable in this browser."));
        return;
      }
      navigator.geolocation.getCurrentPosition(
        (pos) => {
          resolve({
            latitude: pos.coords.latitude,
            longitude: pos.coords.longitude,
            accuracy: pos.coords.accuracy,
            heading: Number.isFinite(pos.coords.heading) ? pos.coords.heading : null,
          });
        },
        (err) => reject(err),
        { enableHighAccuracy: true, maximumAge: 15000, timeout: 7000 }
      );
    });
  }

  async function resolveNearbyOrigin(forceGps = false) {
    if (forceGps || !state.lastCoords) {
      try {
        const pos = await getBrowserLocationOnce();
        state.lastCoords = {
          latitude: pos.latitude,
          longitude: pos.longitude,
          heading: pos.heading,
        };
        updateUserPosition(pos.latitude, pos.longitude, pos.accuracy, forceGps);
        return {
          latitude: pos.latitude,
          longitude: pos.longitude,
          heading: pos.heading,
          source: "GPS",
          gpsNotice: null,
        };
      } catch (err) {
        if (forceGps) {
          const fallbackLabel = state.lastCoords ? "Current pin" : "Map center";
          const notice = `${err.message || "GPS unavailable."} Using ${fallbackLabel.toLowerCase()}.`;
          if (state.lastCoords) {
            return {
              latitude: state.lastCoords.latitude,
              longitude: state.lastCoords.longitude,
              heading: state.lastCoords.heading ?? null,
              source: fallbackLabel,
              gpsNotice: notice,
            };
          }
          const center = state.map ? state.map.getCenter() : { lat: -34.6083, lng: -58.3712 };
          return {
            latitude: center.lat,
            longitude: center.lng,
            heading: null,
            source: fallbackLabel,
            gpsNotice: notice,
          };
        }
      }
    }
    if (state.lastCoords) {
      return {
        latitude: state.lastCoords.latitude,
        longitude: state.lastCoords.longitude,
        heading: state.lastCoords.heading ?? null,
        source: "Current pin",
        gpsNotice: null,
      };
    }
    const center = state.map ? state.map.getCenter() : { lat: -34.6083, lng: -58.3712 };
    return {
      latitude: center.lat,
      longitude: center.lng,
      heading: null,
      source: "Map center",
      gpsNotice: null,
    };
  }

  function syncNearbyChipState() {
    els.nearbyChips.forEach((chip) => {
      const radiusVal = Number(chip.dataset.nearbyRadius);
      chip.setAttribute("aria-pressed", String(radiusVal === state.nearbyRadiusM));
    });
  }

  function renderNearbyPlaces(pois) {
    els.nearbyList.innerHTML = "";
    pois.forEach((poi) => {
      const item = document.createElement("li");
      item.className = "nearby-item";

      const top = document.createElement("div");
      top.className = "nearby-item-top";
      const title = document.createElement("h3");
      title.textContent = poi.name;
      const cat = document.createElement("span");
      cat.className = "pill pill-gold";
      cat.textContent = poi.category || "landmark";
      top.append(title, cat);
      item.appendChild(top);

      const walkLabel = poi.walking_minutes <= 0.5 ? "< 1 min walk" : `${poi.walking_minutes} min walk`;
      const metaParts = [
        `${Math.round(poi.distance_m)} m`,
        walkLabel,
        poi.relative_direction || poi.cardinal_direction || "",
        poi.street || "",
      ].filter(Boolean);
      const meta = document.createElement("div");
      meta.className = "nearby-meta";
      meta.textContent = metaParts.join(" · ");
      item.appendChild(meta);

      if (poi.summary) {
        const excerpt = document.createElement("p");
        excerpt.className = "nearby-excerpt";
        excerpt.textContent = poi.summary;
        item.appendChild(excerpt);
      }

      const actions = document.createElement("div");
      actions.className = "nearby-actions";

      const inspectBtn = document.createElement("button");
      inspectBtn.type = "button";
      inspectBtn.className = "btn btn-primary";
      inspectBtn.textContent = "Inspect Spot";
      inspectBtn.addEventListener("click", async () => {
        els.nearbyDialog.close();
        await discoverAt(poi.latitude, poi.longitude, { recenter: true });
      });

      const mapBtn = document.createElement("button");
      mapBtn.type = "button";
      mapBtn.className = "btn btn-secondary";
      mapBtn.textContent = "Show on Map";
      mapBtn.addEventListener("click", () => {
        els.nearbyDialog.close();
        renderPreviewMarkers(pois);
        if (state.map) {
          state.map.setView([poi.latitude, poi.longitude], 17, { animate: true });
        }
        setStatus("Nearby", "live", `Previewing ${pois.length} places around ${poi.name}`);
      });

      actions.append(inspectBtn, mapBtn);
      item.appendChild(actions);
      els.nearbyList.appendChild(item);
    });
  }

  async function loadNearbyPlaces({ forceGps = false } = {}) {
    syncNearbyChipState();
    els.nearbyList.innerHTML = "";
    els.nearbyStatus.textContent = "Finding nearby historical places...";
    els.nearbyStatus.hidden = false;

    try {
      const origin = await resolveNearbyOrigin(forceGps);
      const resp = await fetch("/api/nearby", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          latitude: origin.latitude,
          longitude: origin.longitude,
          heading: origin.heading,
          language: state.language,
          radius_m: state.nearbyRadiusM,
          limit: 15,
        }),
      });
      if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
      const data = await resp.json();

      const placeLabel = data.place
        ? [data.place.road, data.place.city].filter(Boolean).join(", ") || data.place.display_name
        : `${origin.latitude.toFixed(4)}, ${origin.longitude.toFixed(4)}`;
      els.nearbyOrigin.textContent = `${placeLabel} (${origin.source} · ${data.radius_m} m)`;

      if (!data.pois || data.pois.length === 0) {
        const emptyMsg = `No documented places found within ${data.radius_m} m. Try switching to 300 m or 600 m.`;
        els.nearbyStatus.textContent = origin.gpsNotice ? `${origin.gpsNotice} ${emptyMsg}` : emptyMsg;
        els.nearbyStatus.hidden = false;
        return;
      }

      if (origin.gpsNotice) {
        els.nearbyStatus.textContent = origin.gpsNotice;
        els.nearbyStatus.hidden = false;
      } else {
        els.nearbyStatus.hidden = true;
      }
      renderNearbyPlaces(data.pois);
    } catch (err) {
      els.nearbyStatus.textContent = `Could not load nearby places: ${err.message}`;
      els.nearbyStatus.hidden = false;
    }
  }

  function bindEvents() {
    els.listenAudioBtn.addEventListener("click", async () => {
      if (!state.sessionId) return;
      els.listenAudioBtn.disabled = true;
      setStatus("Synthesizing", "neutral", "Generating voice guide audio...");
      try {
        const resp = await fetch(
          `/api/sessions/${encodeURIComponent(state.sessionId)}/audio?lang=${encodeURIComponent(
            state.language
          )}`,
          { method: "POST" }
        );
        if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
        const data = await resp.json();
        if (data.audio_url) {
          els.guideAudio.src = data.audio_url;
          els.audioWrapper.hidden = false;
          els.listenAudioBtn.hidden = true;
        }
        setStatus("Audio Ready", "live", "Audio guide ready.");
      } catch (err) {
        setStatus("Error", "neutral", `Audio generation failed: ${err.message}`);
      } finally {
        els.listenAudioBtn.disabled = false;
      }
    });

    els.gpsToggleBtn.addEventListener("click", toggleGps);

    els.recenterGpsBtn.addEventListener("click", async () => {
      if (state.lastCoords && state.map) {
        state.hasCenteredOnce = true;
        state.map.setView(
          [state.lastCoords.latitude, state.lastCoords.longitude],
          Math.max(state.map.getZoom(), 16),
          { animate: true }
        );
        return;
      }
      try {
        const pos = await getBrowserLocationOnce();
        updateUserPosition(pos.latitude, pos.longitude, pos.accuracy, true);
        setStatus("Centered", "live", "Map centered on your current GPS location.");
      } catch (err) {
        setStatus("GPS Error", "neutral", err.message || "Could not get GPS location.");
      }
    });

    els.visitedMapPill.addEventListener("click", () => {
      const visited = getVisitedArray();
      if (!visited.length) {
        setStatus("Ready", "neutral", "No visited places yet. Start Live GPS or tap the map.");
        return;
      }
      if (state.map) {
        const bounds = L.latLngBounds(visited.map((p) => [p.latitude, p.longitude]));
        state.map.fitBounds(bounds, { padding: [48, 48], maxZoom: 17 });
      }
    });

    els.openSettingsBtn.addEventListener("click", () => {
      els.settingsDialog.showModal();
    });

    els.openNearbyBtn.addEventListener("click", () => {
      els.nearbyDialog.showModal();
      loadNearbyPlaces({ forceGps: false });
    });

    els.nearbyGpsBtn.addEventListener("click", () => {
      loadNearbyPlaces({ forceGps: true });
    });

    els.nearbyChips.forEach((chip) => {
      chip.addEventListener("click", () => {
        state.nearbyRadiusM = Number(chip.dataset.nearbyRadius) || 300;
        loadNearbyPlaces({ forceGps: false });
      });
    });

    els.settingLanguage.addEventListener("change", () => {
      state.language = els.settingLanguage.value;
    });

    els.settingRadius.addEventListener("input", () => {
      state.radiusM = Number(els.settingRadius.value);
      els.radiusReadout.textContent = `${state.radiusM} m`;
    });

    els.settingAudio.addEventListener("change", () => {
      state.audioEnabled = els.settingAudio.checked;
    });

    els.resetSessionBtn.addEventListener("click", async () => {
      if (!state.sessionId) return;
      await fetch(`/api/sessions/${encodeURIComponent(state.sessionId)}/reset`, {
        method: "POST",
      });
      state.visitedPois.clear();
      if (state.previewLayer) state.previewLayer.clearLayers();
      renderVisitedMarkers();
      renderVisitedList();
      setStatus("Reset", "neutral", "Visited landmarks cleared.");
    });
  }

  async function boot() {
    initMap();
    bindEvents();
    try {
      const health = await fetch("/api/health").then((r) => r.json());
      if (!state.sessionId) {
        state.language = health.default_language || "es";
        state.radiusM = health.default_radius_m || 100;
        els.settingLanguage.value = state.language;
        els.settingRadius.value = String(state.radiusM);
        els.radiusReadout.textContent = `${state.radiusM} m`;
      }
    } catch {
      // Non-fatal if health check fails during early startup.
    }

    if (state.sessionId) {
      await loadExistingSession(state.sessionId);
    }
  }

  document.addEventListener("DOMContentLoaded", boot);
})();
