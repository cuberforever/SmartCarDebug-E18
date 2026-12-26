export function symbolLabel(raw, note) {
  const display = note?.display_name;
  return display && display !== raw ? display + " · " + raw : raw;
}

export function formatWatchValue(note, value) {
  if (value == null) return "—";
  const labels = note?.enum_labels;
  const raw = String(value);
  return labels && Object.hasOwn(labels, raw) ? labels[raw] + " (" + raw + ")" : raw;
}

export function annotationSearchText(annotation) {
  if (!annotation || typeof annotation !== "object") return "";
  const parts = [];
  for (const field of ["display_name", "description", "unit"]) {
    if (typeof annotation[field] === "string" && annotation[field]) parts.push(annotation[field]);
  }
  if (Array.isArray(annotation.tags)) {
    for (const tag of annotation.tags) if (typeof tag === "string" && tag) parts.push(tag);
  }
  if (annotation.enum_labels && typeof annotation.enum_labels === "object" && !Array.isArray(annotation.enum_labels)) {
    for (const label of Object.values(annotation.enum_labels)) {
      if (typeof label === "string" && label) parts.push(label);
    }
  }
  return parts.join(" ");
}

// A gateway can expose several copies of exactly the same build, each with
// its own annotation database. Scope requests and UI events to that owner.
export function annotationContext(snapshot) {
  const id = snapshot?.selected || "";
  const unit = snapshot?.devices?.find(entry=>entry.device_id === id);
  const instance = snapshot?.instance_id || "";
  const session = unit?.session_id || "";
  const identity = JSON.stringify([instance,id,session]);
  const scope = JSON.stringify([identity,unit?.build_id,unit?.active_index,unit?.online]);
  const headers = instance ? {
    "X-SmartCar-Instance":encodeURIComponent(instance),
    "X-SmartCar-Device":encodeURIComponent(id),
    "X-SmartCar-Session":encodeURIComponent(session),
  } : {};
  return Object.freeze({identity,scope,name:unit?.name || id,headers:Object.freeze(headers)});
}

// A paginated, read-only mirror for the browser, plans and live values.
// The index's unit is a compile-unit path. Only an annotation supplies a physical unit.
export function createAnnotationCatalog({state, pairedToken, onChange, fetcher = fetch}) {
  const annotationCaches = new Map();
  let owner = annotationContext(state.snapshot);

  function changeTarget() {
    const next = annotationContext(state.snapshot);
    if (next.scope === owner.scope) return false;
    owner = next;
    annotationCaches.clear();
    return true;
  }

  function annotationForIndex(digest, key) {
    if (!digest || !key) return null;
    return annotationCaches.get(digest)?.map.get(key) || null;
  }
  async function fetchBuildAnnotations(buildId, context, current) {
    const headers = {Accept: "application/json", ...context.headers};
    if (pairedToken) headers.Authorization = `Bearer ${pairedToken}`;
    const items = [];
    let offset = 0;
    for (let page = 0; page < 200; page += 1) {
      const params = new URLSearchParams({build_id: buildId, limit: "500", offset: String(offset)});
      let response;
      try {
        response = await fetcher(`./api/v1/annotations?${params.toString()}`, {headers});
      } catch {
        return {error: "network"};
      }
      if (!current()) return null;
      if (!response.ok) return {error: `HTTP ${response.status}`};
      let data;
      try {
        data = await response.json();
      } catch {
        return {error: "non-json"};
      }
      if (!current()) return null;
      if (!data || !Array.isArray(data.items)) return {error: "bad-shape"};
      for (const item of data.items) {
        const annotation = item && item.annotation;
        if (annotation && typeof annotation === "object" && typeof annotation.var_key === "string" &&
            (!annotation.build_id || annotation.build_id === buildId)) {
          items.push(annotation);
        }
      }
      if (!data.has_more) break;
      const step = data.items.length;
      if (!step) break;
      offset += step;
    }
    return {error: "", items};
  }

  function ensureAnnotations(digest, buildId, {force = false} = {}) {
    if (!digest || !buildId) return Promise.resolve(null);
    let entry = annotationCaches.get(digest);
    if (!entry || entry.buildId !== buildId) {
      entry = {digest, buildId, map: new Map(), loaded: false, loading: false, error: "", seq: 0, promise: null};
      annotationCaches.set(digest, entry);
    }
    if (!force && (entry.loading || (entry.loaded && !entry.error))) {
      return entry.promise || Promise.resolve(entry);
    }
    const context = owner, seq = ++entry.seq;
    const current = () => owner === context && annotationCaches.get(digest) === entry && entry.seq === seq;
    entry.loading = true;
    entry.promise = fetchBuildAnnotations(buildId, context, current).then((result) => {
      if (!current() || !result) return null;
      entry.loading = false;
      entry.loaded = true;
      if (result.error) {
        entry.error = result.error;
      } else {
        entry.map = new Map(result.items.map((annotation) => [annotation.var_key, annotation]));
        entry.error = "";
      }
      if (state.index?.digest === digest || state.activeIndex?.digest === digest) {
        onChange(state.activeIndex?.digest === digest);
      }
      return entry;
    });
    return entry.promise;
  }

  // annotations.js broadcasts this after loads and successful writes/deletes.
  // The cache is updated in place for an immediate UI refresh, then reconciled
  // with the server for mutations.
  function applyAnnotationChange(detail) {
    if (!detail || typeof detail.build_id !== "string" || !detail.build_id) return;
    if (detail.owner !== owner && (detail.owner || state.snapshot?.instance_id)) return;
    let touched = false;
    for (const entry of annotationCaches.values()) {
      if (entry.buildId !== detail.build_id) continue;
      touched = true;
      entry.loaded = true;
      entry.error = "";
      if (typeof detail.var_key === "string") {
        if (detail.annotation && typeof detail.annotation === "object" && !Array.isArray(detail.annotation)) {
          entry.map.set(detail.var_key, detail.annotation);
        } else {
          entry.map.delete(detail.var_key);
        }
      }
    }
    if (!touched) return;
    onChange(true);
    if (detail.refresh === true) {
      for (const entry of [...annotationCaches.values()]) {
        if (entry.buildId === detail.build_id) void ensureAnnotations(entry.digest, entry.buildId, {force: true});
      }
    }
  }

  function watchValue(key, value) {
    return formatWatchValue(annotationForIndex(state.activeIndex?.digest, key), value);
  }

  return {annotationForIndex, annotationSearchText, symbolLabel, watchValue, ensureAnnotations, applyAnnotationChange,
    changeTarget, get owner() { return owner; }};
}
