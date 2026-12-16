/*
  GSXMap: the offline map used by the dashboard (Map tab, Map look tab, MID map page, pop-out) and the floating window.

  Built on MapLibre (draws the map), PMTiles (reads the downloaded map file through the local server, /maps/<id>.pmtiles)
  and the Protomaps layer style with our own colour sets. Works with no internet, except Satellite / Hybrid imagery.

  const m = GSXMap.create(element, {file: "south-india.pmtiles", look: GSXMap.loadLook(), dark: false});
  m.setLook(look) / m.setDark(bool)   change the look (see DEFAULT_LOOK) or day/night
  m.setRoute(geojson)                 route line + stops + destination (from /api/nav/route)
  m.setPos(pos)                       your position {lat, lon, heading, speed}; in follow mode the camera keeps you low on
                                      the screen, tilted, turned the way you ride, and zooms out when you are faster
  m.setPlaces(list)                   fuel / food dots [{lat, lon, name, kind}]
  m.setSignals(list)                  traffic lights on the route (Soumit's favourite only)
  m.setCameras(list)                  speed cameras
  m.setGroup(frame.group)             group riding: riders, regroup flag, SOS pins [{id, lat, lon, limit, src}]; m.onCamera(cb) -> tapped camera
  m.follow(on) / m.following()        follow mode (dragging the map turns it off; m.onFollowChange tells the UI)
  m.fitRoute()                        zoom out to show the whole route
  m.setInset({left, bottom})          keep "you" and the route clear of the page's cards
  m.onLongPress(cb)                   long-press -> cb({lat, lon})
  m.setInteractive(bool)              allow dragging / zooming (off on the small MID map)
*/
window.GSXMap = (() => {
  let protocolReady = false;
  const EMPTY = {type: "FeatureCollection", features: []};

  // ------------------------------------------------------------------ looks
  // Everything you can change in the Map look tab. Saved per phone in localStorage "map-look".
  const DEFAULT_LOOK = {
    style: "auto",          // auto = Google-like by day, Google-like night after sunset; or one of STYLES
    buildings3d: true,      // Apple-Maps-like 3D buildings (where the map has buildings)
    height: 1,              // building height x0.5 .. x2
    tilt: 55,               // camera tilt in follow mode, 0 (flat) .. 60 degrees
    headingUp: true,        // map turns with you; false = north always up
    zoom: 0,                // -1 farther, 0 normal, +1 closer (follow mode)
    labels: 1,              // label size x0.8 .. x1.4
    pois: true,             // shops, places, petrol pumps from the map data
    route: "#1a73e8",       // route line colour
    cameras: true};         // show speed cameras
  const STYLES = {
    fav: "Soumit's favourite", google: "Google day", night: "Google night", ev: "EV cockpit", sun: "Sunlight", dark: "Dark", grey: "Grey",
    black: "AMOLED black", satellite: "Satellite", hybrid: "Hybrid"};
  function loadLook() { try { return {...DEFAULT_LOOK, ...JSON.parse(localStorage.getItem("map-look") || "{}")}; } catch { return {...DEFAULT_LOOK}; } }
  function saveLook(l) {                       // also to the phone file at once (uistate.py), so a quick app close can't lose it
    const v = JSON.stringify(l);
    try { localStorage.setItem("map-look", v); } catch {}
    try { fetch("/api/ui", {method: "POST", body: JSON.stringify({set: {"map-look": v}}), keepalive: true}).catch(() => {}); } catch {}
  }
  // which style is actually drawn: "auto" follows day / night
  const resolve = (look, dark) => look.style === "auto" ? (dark ? "night" : "google") : look.style === "fav" ? (dark ? "fav-night" : "fav") : look.style;

  // Google-Maps-like colours on top of the Protomaps light / dark colour sets.
  function flavorFor(name) {
    if (name === "grey") return basemaps.namedFlavor("grayscale");
    if (name === "black") return basemaps.namedFlavor("black");
    if (name === "dark") return basemaps.namedFlavor("dark");
    if (name === "ev") {                          // EV cockpit: calm blue-black, roads in steel tones (our own design)
      const f = JSON.parse(JSON.stringify(basemaps.namedFlavor("black")));
      Object.assign(f, {background: "#0b0f14", earth: "#10151c", water: "#0c1f2e", buildings: "#18202a", park_a: "#111d1a", park_b: "#111d1a",
        wood_a: "#101b18", wood_b: "#101b18", scrub_a: "#111a17", scrub_b: "#111a17", hospital: "#16151c", school: "#14171f", industrial: "#13171e",
        pedestrian: "#151b24", other: "#1c2430", minor_service: "#1c2430", minor_a: "#212a37", minor_b: "#212a37", link: "#34425a", major: "#3a4a60",
        highway: "#55708f", minor_casing: "#0b0f14", minor_service_casing: "#0b0f14", link_casing: "#0b0f14", major_casing_early: "#0b0f14",
        major_casing_late: "#0b0f14", highway_casing_early: "#0b0f14", highway_casing_late: "#0b0f14", bridges_minor: "#283241", bridges_major: "#334052",
        bridges_highway: "#6a87a8", bridges_link: "#3d4c60", bridges_other: "#283241", roads_label_minor: "#6b7a8d", roads_label_minor_halo: "#0b0f14",
        roads_label_major: "#94a3b8", roads_label_major_halo: "#0b0f14", city_label: "#cbd5e1", city_label_halo: "#0b0f14", subplace_label: "#64748b",
        subplace_label_halo: "#0b0f14", railway: "#263140", boundaries: "#334155"});
      return f;
    }
    if (name === "sun") {                         // Sunlight: maximum contrast for reading in bright sun
      const f = JSON.parse(JSON.stringify(basemaps.namedFlavor("light")));
      Object.assign(f, {background: "#ffffff", earth: "#ffffff", water: "#3d8bfd", buildings: "#d4d4d4", park_a: "#b7e4b1", park_b: "#a5dc9e",
        other: "#ffffff", minor_service: "#ffffff", minor_a: "#ffffff", minor_b: "#ffffff", link: "#ffffff", major: "#ffffff", highway: "#ffd000",
        minor_casing: "#5c5c5c", minor_service_casing: "#5c5c5c", link_casing: "#1f1f1f", major_casing_early: "#1f1f1f", major_casing_late: "#1f1f1f",
        highway_casing_early: "#1f1f1f", highway_casing_late: "#1f1f1f", bridges_minor: "#ffffff", bridges_major: "#ffffff", bridges_highway: "#ffd000",
        roads_label_minor: "#000000", roads_label_minor_halo: "#ffffff", roads_label_major: "#000000", roads_label_major_halo: "#ffffff",
        city_label: "#000000", city_label_halo: "#ffffff", subplace_label: "#1f1f1f", subplace_label_halo: "#ffffff"});
      return f;
    }
    if (name === "night" || name === "hybrid" || name === "fav-night") {
      const f = JSON.parse(JSON.stringify(basemaps.namedFlavor("dark")));
      Object.assign(f, {background: "#1d2c4d", earth: "#242f3e", water: "#17263c", buildings: "#2b3647",
        park_a: "#263c3f", park_b: "#263c3f", wood_a: "#25363a", wood_b: "#25363a", scrub_a: "#26393b", scrub_b: "#26393b",
        hospital: "#3a2f3a", school: "#33343f", industrial: "#2d3340", pedestrian: "#2a3546", aerodrome: "#2d3647",
        other: "#38414e", minor_service: "#38414e", minor_a: "#38414e", minor_b: "#38414e", link: "#4b5567", major: "#4b5567",
        highway: "#746855", minor_casing: "#212a37", minor_service_casing: "#212a37", link_casing: "#212a37",
        major_casing_early: "#212a37", major_casing_late: "#212a37", highway_casing_early: "#1f2835", highway_casing_late: "#1f2835",
        bridges_minor: "#38414e", bridges_major: "#4b5567", bridges_highway: "#746855", bridges_link: "#4b5567", bridges_other: "#38414e",
        roads_label_minor: "#9ca5b3", roads_label_minor_halo: "#242f3e", roads_label_major: "#c6c9ce", roads_label_major_halo: "#242f3e",
        city_label: "#d59563", city_label_halo: "#242f3e", subplace_label: "#9ca5b3", subplace_label_halo: "#242f3e",
        state_label: "#8a92a0", state_label_halo: "#242f3e", country_label: "#a5adbb", ocean_label: "#515c6d", railway: "#4a5160", boundaries: "#5b6477"});
      return f;
    }
    const f = JSON.parse(JSON.stringify(basemaps.namedFlavor("light")));            // "google" day (also Soumit's favourite by day)
    Object.assign(f, {background: "#e8eaed", earth: "#f1f3f4", water: "#90c8f8", buildings: "#e2e4e8",
      park_a: "#c8e6c9", park_b: "#bfe2c2", wood_a: "#cfe8cf", wood_b: "#c3e2c3", scrub_a: "#d4eccc", scrub_b: "#cbe7c3",
      hospital: "#fbe4e4", school: "#f3ece3", industrial: "#ebe8f2", pedestrian: "#f1f1ee", aerodrome: "#e6e8ef", beach: "#f5ecd5", sand: "#f2ead2",
      other: "#ffffff", minor_service: "#ffffff", minor_a: "#ffffff", minor_b: "#ffffff", link: "#ffffff", major: "#ffffff",
      highway: "#fde293", minor_casing: "#dadce0", minor_service_casing: "#dadce0", link_casing: "#d2d5da",
      major_casing_early: "#d2d5da", major_casing_late: "#d2d5da", highway_casing_early: "#f9ab00", highway_casing_late: "#f9ab00",
      bridges_minor: "#ffffff", bridges_major: "#ffffff", bridges_highway: "#fde293", bridges_link: "#ffffff", bridges_other: "#ffffff",
      roads_label_minor: "#70757a", roads_label_minor_halo: "#ffffff", roads_label_major: "#5f6368", roads_label_major_halo: "#ffffff",
      city_label: "#3c4043", city_label_halo: "#ffffff", subplace_label: "#5f6368", subplace_label_halo: "#ffffff", ocean_label: "#4a7ec2",
      railway: "#b9bec6", boundaries: "#9aa0a6"});
    if (f.landcover) Object.assign(f.landcover, {forest: "rgba(197, 232, 197, 1)", grassland: "rgba(214, 238, 205, 1)", farmland: "rgba(226, 240, 214, 1)",
      urban_area: "rgba(236, 238, 240, 1)", scrub: "rgba(222, 238, 205, 1)", barren: "rgba(245, 239, 222, 1)"});
    return f;
  }

  // text-size can be a number or a zoom curve; scale the numbers inside it (zoom curves can't be multiplied whole)
  function scaleSize(v, s) {
    if (typeof v === "number") return +(v * s).toFixed(2);
    if (Array.isArray(v) && (v[0] === "interpolate" || v[0] === "step")) {
      const out = v.slice(); const from = v[0] === "interpolate" ? 3 : 2;
      for (let i = from + (v[0] === "interpolate" ? 1 : 0); i < out.length; i += 2) if (typeof out[i] === "number") out[i] = +(out[i] * s).toFixed(2);
      return out;
    }
    return v;
  }

  // style(file, look, dark): the full MapLibre style for one look
  function style(file, look, dark) {
    const name = resolve(look, dark), sat = name === "satellite" || name === "hybrid";
    const flavor = flavorFor(name), nightish = ["night", "dark", "black", "hybrid", "satellite", "ev", "fav-night"].includes(name);
    let base = basemaps.layers("protomaps", flavor, {lang: "en"});
    if (!look.pois) base = base.filter(l => l["source-layer"] !== "pois");
    // Soumit's favourite keeps only what a rider needs (fuel, food, parking, hospital, police, ATM, landmarks) - less clutter
    if (name.startsWith("fav")) base = base.map(l => l["source-layer"] === "pois" && l.type === "symbol" ? {...l, filter: ["all", l.filter || true,
      ["in", ["get", "kind"], ["literal", ["fuel", "charging_station", "restaurant", "fast_food", "cafe", "parking", "motorcycle_parking", "hospital", "police",
        "atm", "toilets", "attraction", "museum", "viewpoint", "car_repair", "motorcycle_repair", "bus_station", "train_station", "station", "aerodrome"]]]]} : l);
    if (look.labels !== 1) base = base.map(l => l.layout && l.layout["text-size"] != null ? {...l, layout: {...l.layout, "text-size": scaleSize(l.layout["text-size"], look.labels)}} : l);
    if (sat) {                                   // imagery underneath; hybrid keeps roads + labels on top, satellite only labels of places
      const keep = l => l.type === "symbol" || (name === "hybrid" && l["source-layer"] === "roads") || l["source-layer"] === "boundaries";
      base = [{id: "sat-bg", type: "background", paint: {"background-color": "#0b0d10"}},
              {id: "sat", type: "raster", source: "sat", paint: {"raster-fade-duration": 150}}]
        .concat(base.filter(keep).map(l => l["source-layer"] === "roads" && l.type === "line" ? {...l, paint: {...l.paint, "line-opacity": .75}} : l));
    }
    // 3D buildings: the flat building fill is replaced by extrusions placed AFTER the ground-level roads and BEFORE
    // bridges. So a building in front hides the road behind it (no road "through" a building), and flyovers / bridges
    // are drawn over the buildings, like a raised road.
    const bIdx = base.findIndex(l => l.id === "buildings");
    if (bIdx >= 0 && look.buildings3d) {
      base.splice(bIdx, 1);
      let at = base.findIndex(l => /^roads_bridges/.test(l.id)); if (at < 0) at = base.findIndex(l => l.type === "symbol"); if (at < 0) at = base.length;
      const fav = name.startsWith("fav");
      base.splice(at, 0, {id: "buildings-3d", type: "fill-extrusion", source: "protomaps", "source-layer": "buildings", minzoom: 13,
        filter: ["in", ["get", "kind"], ["literal", ["building", "building_part"]]],
        paint: {"fill-extrusion-color": nightish ? (name === "ev" ? "#1c2632" : "#3a4559") : fav ? ["interpolate", ["linear"], ["coalesce", ["get", "height"], 9], 0, "#ece9e4", 60, "#dcd8d2"] : "#e4e2de",
                "fill-extrusion-height": ["*", look.height, ["coalesce", ["get", "height"], 9]],
                "fill-extrusion-base": ["*", look.height, ["coalesce", ["get", "min_height"], 0]],
                "fill-extrusion-opacity": ["interpolate", ["linear"], ["zoom"], 13, 0, 14.5, .92],
                "fill-extrusion-vertical-gradient": true}},
        // flyovers / bridges: a soft shadow on the ground under them so they read as raised
        {id: "bridges-shadow", type: "line", source: "protomaps", "source-layer": "roads", minzoom: 13,
         filter: ["all", ["has", "is_bridge"], ["in", ["get", "kind"], ["literal", ["highway", "major_road", "minor_road"]]]],
         layout: {"line-cap": "butt", "line-join": "round"},
         paint: {"line-color": "rgba(0,0,0,.35)", "line-blur": 4, "line-translate": [4, 6], "line-width": ["interpolate", ["linear"], ["zoom"], 13, 6, 17, 22]}});
    }
    // labels on bridges and underpasses (tunnels are drawn dashed underneath everything)
    base = base.map(l => /^roads_tunnels_.*(casing)$/.test(l.id) ? {...l, paint: {...l.paint, "line-dasharray": [1.2, 1]}} : l);
    const tagStyle = (id, filt, text) => ({id, type: "symbol", source: "protomaps", "source-layer": "roads", minzoom: 15.5, filter: filt,
      layout: {"symbol-placement": "line", "text-field": text, "text-font": ["Noto Sans Medium"], "text-size": 10 * look.labels, "text-letter-spacing": .2, "symbol-spacing": 400},
      paint: {"text-color": nightish ? "#fde68a" : "#7c2d12", "text-halo-color": nightish ? "#000" : "#fff", "text-halo-width": 1.6}});
    const roadKinds = ["in", ["get", "kind"], ["literal", ["highway", "major_road", "minor_road"]]];
    base.push(tagStyle("bridges-tag", ["all", ["has", "is_bridge"], roadKinds], "BRIDGE / FLYOVER"),
              tagStyle("tunnels-tag", ["all", ["has", "is_tunnel"], roadKinds], "UNDERPASS"));
    if (name.startsWith("fav")) {                 // Soumit's favourite extras: one-way arrows from zoom 15, traffic lights
      base = base.map(l => l.id === "roads_oneway" ? {...l, minzoom: 15} : l);
    }
    const halo = nightish ? "#000" : "#fff", ink = nightish ? "#fff" : "#0f172a";
    const sources = {
      protomaps: {type: "vector", url: "pmtiles://" + location.origin + "/maps/" + file, attribution: "© OpenStreetMap"},
      route: {type: "geojson", data: EMPTY}, places: {type: "geojson", data: EMPTY}, cams: {type: "geojson", data: EMPTY}, signals: {type: "geojson", data: EMPTY}};
    if (sat) sources.sat = {type: "raster", tileSize: 256, maxzoom: 19, attribution: "Imagery © Esri, Maxar, Earthstar Geographics",
                            tiles: ["https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{z}/{y}/{x}"]};
    return {
      version: 8, sources,
      glyphs: location.origin + "/assets/map/fonts/{fontstack}/{range}.pbf",
      sprite: location.origin + "/assets/map/sprites/" + (nightish ? "dark" : "light"),
      light: {anchor: "viewport", color: "#ffffff", intensity: nightish ? .25 : .38, position: [1.3, 210, 40]},
      layers: base.concat(name.startsWith("fav") ? [               // route glow (Apple-like) + traffic lights on the route
        {id: "route-glow", type: "line", source: "route", filter: ["==", ["get", "kind"], "route"], layout: {"line-join": "round", "line-cap": "round"},
         paint: {"line-color": look.route, "line-opacity": .35, "line-blur": 6, "line-width": ["interpolate", ["linear"], ["zoom"], 8, 12, 16, 30]}},
        {id: "signals-map", type: "symbol", source: "protomaps", "source-layer": "pois", minzoom: 15,      // every light in the offline map
         filter: ["==", ["get", "kind"], "traffic_signals"], layout: {"icon-image": "gsx-signal", "icon-size": .38, "icon-allow-overlap": true}},
        {id: "signals", type: "symbol", source: "signals", minzoom: 13, layout: {"icon-image": "gsx-signal", "icon-size": .45, "icon-allow-overlap": true}}] : []).concat([
        {id: "route-case", type: "line", source: "route", filter: ["==", ["get", "kind"], "route"], layout: {"line-join": "round", "line-cap": "round"},
         paint: {"line-color": "#0b3d91", "line-opacity": .55, "line-width": ["interpolate", ["linear"], ["zoom"], 8, 6, 16, 15]}},
        {id: "route-line", type: "line", source: "route", filter: ["==", ["get", "kind"], "route"], layout: {"line-join": "round", "line-cap": "round"},
         paint: {"line-color": look.route, "line-width": ["interpolate", ["linear"], ["zoom"], 8, 4, 16, 10]}},
        {id: "places-dot", type: "circle", source: "places",
         paint: {"circle-radius": 7, "circle-color": ["match", ["get", "kind"], "fuel", "#f97316", "#22c55e"], "circle-stroke-color": "#fff", "circle-stroke-width": 2}},
        {id: "places-label", type: "symbol", source: "places", minzoom: 11,
         layout: {"text-field": ["get", "name"], "text-font": ["Noto Sans Medium"], "text-size": 12 * look.labels, "text-offset": [0, 1.2], "text-anchor": "top", "text-optional": true},
         paint: {"text-color": ink, "text-halo-color": halo, "text-halo-width": 1.4}},
        {id: "cams", type: "symbol", source: "cams", minzoom: 10, layout: {"icon-image": "gsx-cam", "icon-size": .5, "icon-allow-overlap": true,
         "text-field": ["coalesce", ["to-string", ["get", "limit"]], ""], "text-font": ["Noto Sans Medium"], "text-size": 11, "text-offset": [0, 1.5], "text-optional": true},
         paint: {"text-color": ink, "text-halo-color": halo, "text-halo-width": 1.4}},
        {id: "stops", type: "circle", source: "route", filter: ["in", ["get", "kind"], ["literal", ["stop", "dest"]]],
         paint: {"circle-radius": 9, "circle-color": ["match", ["get", "kind"], "dest", "#ea4335", "#f59e0b"], "circle-stroke-color": "#fff", "circle-stroke-width": 3}},
        {id: "stops-label", type: "symbol", source: "route", filter: ["in", ["get", "kind"], ["literal", ["stop", "dest"]]],
         layout: {"text-field": ["get", "name"], "text-font": ["Noto Sans Medium"], "text-size": 13 * look.labels, "text-offset": [0, 1.3], "text-anchor": "top"},
         paint: {"text-color": ink, "text-halo-color": halo, "text-halo-width": 1.6}}])
    };
  }

  // the speed-camera icon, drawn once (red rounded square with a white camera)
  function camIcon() {
    const c = document.createElement("canvas"); c.width = c.height = 64; const g = c.getContext("2d");
    g.fillStyle = "#dc2626"; g.strokeStyle = "#fff"; g.lineWidth = 5;
    g.beginPath(); g.roundRect(4, 4, 56, 56, 12); g.fill(); g.stroke();
    g.fillStyle = "#fff"; g.beginPath(); g.roundRect(14, 22, 30, 22, 4); g.fill();
    g.beginPath(); g.moveTo(44, 29); g.lineTo(54, 23); g.lineTo(54, 43); g.lineTo(44, 37); g.closePath(); g.fill();
    g.fillStyle = "#dc2626"; g.beginPath(); g.arc(29, 33, 6, 0, 7); g.fill();
    return g.getImageData(0, 0, 64, 64);
  }

  // a small traffic-light icon for Soumit's favourite
  function signalIcon() {
    const c = document.createElement("canvas"); c.width = 40; c.height = 64; const g = c.getContext("2d");
    g.fillStyle = "#111827"; g.strokeStyle = "#fff"; g.lineWidth = 3; g.beginPath(); g.roundRect(4, 2, 32, 60, 9); g.fill(); g.stroke();
    [["#ef4444", 16], ["#f59e0b", 32], ["#22c55e", 48]].forEach(([col, y]) => { g.fillStyle = col; g.beginPath(); g.arc(20, y, 6.5, 0, 7); g.fill(); });
    return g.getImageData(0, 0, 40, 64);
  }

  function groupCss() {
    if (document.getElementById("gsx-gm-css")) return;
    const st = document.createElement("style"); st.id = "gsx-gm-css";
    st.textContent = `.gsx-gm{display:flex;flex-direction:column;align-items:center;pointer-events:none;font:600 12px/1.2 system-ui,sans-serif}
.gsx-gm i{position:relative;display:grid;place-items:center;width:30px;height:30px;border-radius:50%;border:3px solid #fff;color:#fff;font-style:normal;font-size:15px;font-weight:800;box-shadow:0 2px 8px rgba(0,0,0,.45)}
.gsx-gm i em{position:absolute;right:-8px;top:-6px;background:#111827;color:#fde68a;font-size:9px;font-style:normal;border-radius:6px;padding:1px 3px;border:1px solid #fff}
.gsx-gm b{margin-top:3px;background:rgba(17,24,39,.86);color:#fff;border-radius:8px;padding:2px 7px;white-space:nowrap;text-align:center}
.gsx-gm b small{display:block;font-weight:500;font-size:10px;color:#cbd5e1}
.gsx-gm.stale{opacity:.55;filter:grayscale(1)}
.gsx-compact .gsx-gm i{width:18px;height:18px;font-size:10px;border-width:2px}.gsx-compact .gsx-gm i em{display:none}
.gsx-compact .gsx-gm b{display:none}.gsx-compact .gsx-gm.sosm b{display:block;font-size:9px;padding:0 4px;margin-top:1px}
.gsx-compact .gsx-gm i.sos{width:26px;height:26px;font-size:8px}.gsx-compact .gsx-gm i.flag{font-size:11px}
.gsx-compact .maplibregl-ctrl-attrib{font-size:7px;line-height:10px;min-height:0;padding:0 3px;margin:0 2px 2px 0;background:rgba(0,0,0,.45);color:#cbd5e1}
.gsx-compact .maplibregl-ctrl-attrib a{color:#cbd5e1}.gsx-compact .maplibregl-ctrl-attrib-button{display:none}
.gsx-compact .maplibregl-ctrl-attrib.maplibregl-compact{padding:0 3px;border-radius:4px}
.gsx-compact .maplibregl-ctrl-attrib.maplibregl-compact .maplibregl-ctrl-attrib-inner{display:block}
.gsx-gm i.flag{background:#16a34a;border-radius:8px;font-size:17px}
.gsx-gm i.sos{background:#dc2626;width:40px;height:40px;font-size:12px;animation:gsxsos 1s infinite}
@keyframes gsxsos{0%{box-shadow:0 0 0 0 rgba(220,38,38,.8)}100%{box-shadow:0 0 0 22px rgba(220,38,38,0)}}`;
    document.head.appendChild(st);
  }

  function ensureProtocol() {                       // teach MapLibre the pmtiles:// address scheme (once per page)
    if (protocolReady) return;
    const p = new pmtiles.Protocol();
    maplibregl.addProtocol("pmtiles", p.tile);
    protocolReady = true;
  }

  function create(el, opts) {
    ensureProtocol(); groupCss();
    let look = {...DEFAULT_LOOK, ...(opts.look || {})}, dark = !!opts.dark, following = true, pos = null, lastEase = 0;
    let inset = {left: 0, bottom: 0};
    let routeData = EMPTY, placesData = EMPTY, camsData = EMPTY, signalsData = EMPTY, styleKey = "";
    const map = new maplibregl.Map({container: el, style: style(opts.file, look, dark), center: opts.center || [77.59, 12.97], zoom: opts.zoom || 11,
                                    attributionControl: {compact: true}, maxPitch: 65, pitch: 0});
    styleKey = JSON.stringify([resolve(look, dark), look.buildings3d, look.height, look.labels, look.pois, look.route]);
    const me = document.createElement("div");      // you: a blue Google-style arrow that turns with your heading
    me.className = "gm-me";
    me.innerHTML = '<svg viewBox="0 0 40 40"><circle cx="20" cy="20" r="17" fill="rgba(26,115,232,.18)"/><path d="M20 6 31 32 20 26 9 32Z" fill="#1a73e8" stroke="#fff" stroke-width="3" stroke-linejoin="round"/></svg>';
    const meMarker = new maplibregl.Marker({element: me, rotationAlignment: "map", pitchAlignment: "map"});
    const api = {map, onFollowChange: null, onCameraTap: null};

    const reapply = () => {                         // after a style change the GeoJSON layers start empty again
      if (!map.hasImage("gsx-cam")) map.addImage("gsx-cam", camIcon(), {pixelRatio: 2});
      if (!map.hasImage("gsx-signal")) map.addImage("gsx-signal", signalIcon(), {pixelRatio: 2});
      map.getSource("signals")?.setData(signalsData);
      map.getSource("route")?.setData(routeData);
      map.getSource("places")?.setData(placesData);
      map.getSource("cams")?.setData(look.cameras ? camsData : EMPTY);
    };
    map.on("style.load", reapply);
    map.on("styleimagemissing", e => { if (e.id === "gsx-cam" && !map.hasImage("gsx-cam")) map.addImage("gsx-cam", camIcon(), {pixelRatio: 2}); });
    map.on("dragstart", () => { if (following) { following = false; api.onFollowChange?.(false); } });
    map.on("click", "cams", e => { const f = e.features?.[0]; if (f) api.onCameraTap?.(f.properties); });

    function restyle() {                            // only rebuild the style when something in it changed
      const key = JSON.stringify([resolve(look, dark), look.buildings3d, look.height, look.labels, look.pois, look.route]);
      if (key !== styleKey) { styleKey = key; map.setStyle(style(opts.file, look, dark)); }
      else map.getSource("cams")?.setData(look.cameras ? camsData : EMPTY);
    }
    api.setLook = l => { look = {...DEFAULT_LOOK, ...l}; restyle(); lastEase = 0; if (pos) api.setPos(pos); };
    api.setDark = d => { if (!!d === dark) return; dark = !!d; restyle(); };
    api.setTheme = t => api.setDark(t !== "light");                 // older callers
    api.setRoute = gj => { routeData = gj || EMPTY; map.getSource("route")?.setData(routeData); };
    api.setPlaces = list => {
      placesData = {type: "FeatureCollection", features: (list || []).map(p => ({type: "Feature", properties: {name: p.name, kind: p.kind},
                                                                                 geometry: {type: "Point", coordinates: [p.lon, p.lat]}}))};
      map.getSource("places")?.setData(placesData);
    };
    api.setSignals = list => {                    // traffic lights [{lat, lon}] (only drawn in Soumit's favourite)
      signalsData = {type: "FeatureCollection", features: (list || []).map(p => ({type: "Feature", properties: {}, geometry: {type: "Point", coordinates: [p.lon, p.lat]}}))};
      map.getSource("signals")?.setData(signalsData);
    };
    // Group riding: other riders (coloured badge with initial, name, speed/battery), regroup flag, SOS pins.
    // DOM markers, so they survive style changes. g = frame.group (group.py frame()).
    const gMarks = {};
    api.setGroup = g => {
      const want = {};
      const put = (key, ll, html, cls) => {
        want[key] = 1;
        let m = gMarks[key];
        if (!m) { const el = document.createElement("div"); m = gMarks[key] = new maplibregl.Marker({element: el, anchor: "bottom"}).setLngLat(ll).addTo(map); }
        const el = m.getElement();
        if (el._h !== html) { el._h = html; el.innerHTML = html; }
        el.classList.add("gsx-gm");                 // keep MapLibre's own marker classes (they position the element)
        for (const c of ["stale", "rg", "sosm"]) el.classList.toggle(c, c === cls);
        m.setLngLat(ll);
      };
      const esc = t => String(t ?? "").replace(/[&<>"]/g, c => ({"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;"})[c]);
      const inSos = new Set((g?.sos || []).filter(x => x.lat != null).map(x => x.uid));
      for (const r of (g?.riders || [])) {
        if (r.me || r.lat == null || inSos.has(r.uid)) continue;     // a rider in SOS shows as the SOS pin only
        const sub = r.stale ? "no signal" : [r.kmh != null ? r.kmh + " km/h" : "", r.bat != null ? r.bat + "%" : ""].filter(Boolean).join(" · ");
        put("r" + r.uid, [r.lon, r.lat], `<i style="background:${esc(r.color)}">${esc((r.name || "?")[0].toUpperCase())}${r.role === "leader" ? "<em>L</em>" : r.role === "sweep" ? "<em>S</em>" : ""}</i>`
          + `<b>${esc(r.name)}<small>${esc(sub)}</small></b>`, r.stale ? "stale" : "");
      }
      if (g?.regroup) put("rg", [g.regroup.lon, g.regroup.lat], `<i class="flag">⚑</i><b>${esc(g.regroup.name)}</b>`, "rg");
      for (const x of (g?.sos || [])) if (x.lat != null && !x.me) put("sos" + x.uid, [x.lon, x.lat], `<i class="sos">SOS</i><b>${esc(x.name)}</b>`, "sosm");
      for (const k in gMarks) if (!want[k]) { gMarks[k].remove(); delete gMarks[k]; }
    };
    api.setCameras = list => {
      camsData = {type: "FeatureCollection", features: (list || []).map(c => ({type: "Feature", properties: {id: c.id, limit: c.limit || null, src: c.src, t: c.t},
                                                                              geometry: {type: "Point", coordinates: [c.lon, c.lat]}}))};
      map.getSource("cams")?.setData(look.cameras ? camsData : EMPTY);
    };
    api.setPos = p => {
      pos = p;
      if (!p) { meMarker.remove(); return; }
      meMarker.setLngLat([p.lon, p.lat]).setRotation(p.heading || 0).addTo(map);
      if (following && performance.now() - lastEase > 900) {        // gentle camera moves, about once a second
        lastEase = performance.now();
        const kmh = (p.speed || 0) * 3.6, h = el.clientHeight;
        const small = el.classList.contains("gsx-compact");                      // MID: see more around you
        const z = (kmh > 80 ? 15.2 : kmh > 40 ? 16 : 16.8) + (look.zoom || 0) * .8 - (small ? 1.3 : 0), tilt = small ? Math.min(look.tilt, 40) : look.tilt;
        map.easeTo({center: [p.lon, p.lat], bearing: look.headingUp ? (p.heading || map.getBearing()) : 0, zoom: z, pitch: tilt,
                    padding: {top: Math.max(0, h * (tilt > 20 ? (small ? .25 : .42) : .3) - inset.bottom), bottom: inset.bottom, left: inset.left, right: 0}, duration: 950, easing: t => t});
      }
    };
    api.follow = on => {
      following = on; api.onFollowChange?.(on);
      if (on && pos) { lastEase = 0; api.setPos(pos); }
      if (!on) map.easeTo({padding: {top: 0, bottom: 0, left: 0, right: 0}, duration: 400});
    };
    api.following = () => following;
    api.fitRoute = () => {
      const line = routeData.features.find(f => f.properties.kind === "route");
      if (!line) return;
      const b = new maplibregl.LngLatBounds();
      line.geometry.coordinates.forEach(c => b.extend(c));
      following = false; api.onFollowChange?.(false);
      map.setPadding({top: 0, bottom: 0, left: 0, right: 0});    // fitBounds adds to the follow-camera padding otherwise
      map.fitBounds(b, {padding: {top: 70, right: 70, bottom: 40 + inset.bottom, left: 40 + inset.left}, bearing: 0, pitch: 0, duration: 700});
    };
    // setInset({left, bottom}): screen space covered by the page's own cards, so "you" and the route stay visible beside them
    api.setInset = v => {
      const n = {left: Math.round(v?.left || 0), bottom: Math.round(v?.bottom || 0)};
      if (n.left === inset.left && n.bottom === inset.bottom) return;
      inset = n; if (following && pos) { lastEase = 0; api.setPos(pos); }
    };
    api.onLongPress = cb => {                       // long-press (touch) or right-click (mouse) picks a point
      let timer = null, x0 = 0, y0 = 0;
      const fire = pt => { const ll = map.unproject(pt); cb({lat: ll.lat, lon: ll.lng}); };
      el.addEventListener("touchstart", e => { if (e.touches.length !== 1) return clearTimeout(timer);
        const r = el.getBoundingClientRect(); x0 = e.touches[0].clientX; y0 = e.touches[0].clientY;
        timer = setTimeout(() => fire([x0 - r.left, y0 - r.top]), 650); }, {passive: true});
      el.addEventListener("touchmove", e => { if (Math.hypot(e.touches[0].clientX - x0, e.touches[0].clientY - y0) > 10) clearTimeout(timer); }, {passive: true});
      el.addEventListener("touchend", () => clearTimeout(timer));
      map.on("contextmenu", e => cb({lat: e.lngLat.lat, lon: e.lngLat.lng}));
    };
    api.onCamera = cb => { api.onCameraTap = cb; };
    // setInteractive(false): the small MID map only follows you (swipes there change MID pages, not the map)
    api.setInteractive = on => {
      for (const h of [map.dragPan, map.scrollZoom, map.touchZoomRotate, map.doubleClickZoom, map.dragRotate, map.touchPitch, map.keyboard]) on ? h.enable() : h.disable();
      if (on) map.touchZoomRotate.disableRotation?.();
    };
    api.resize = () => map.resize();
    // setCompact(on): small-screen mode for the MID - smaller rider dots (initial only), tiny map credit
    api.setCompact = on => {
      if (el.classList.contains("gsx-compact") === !!on) return;
      el.classList.toggle("gsx-compact", !!on); lastEase = 0; if (pos) api.setPos(pos);
    };
    return api;
  }

  return {create, loadLook, saveLook, DEFAULT_LOOK, STYLES, resolve};
})();
