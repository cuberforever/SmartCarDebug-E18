"use strict";

const api = require("./gateway-api");

// The same firmware can run on two different paired Edges. Their annotation
// databases and in-flight requests must stay separate, even for equal digests.
function annotationOwner(host, snapshot = host.snapshot) {
  const device = host.selected(snapshot);
  return JSON.stringify([snapshot?.instance_id, device?.device_id, device?.session_id]);
}

function newCache({build_id, index_digest}, host) {
  return {build_id, index_digest, owner: annotationOwner(host), map: new Map(), loaded: false, attempted: false,
    loading: null, pending: null, error: null};
}

function validateRecord(record, parsed) {
  if (!record || typeof record !== "object" || Array.isArray(record) ||
      record.var_key !== parsed.var_key || (record.build_id && record.build_id !== parsed.build_id) ||
      !Number.isInteger(record.revision)) {
    throw api.annotationFailure(0, "annotation_bad_response", "变量标注接口返回的标注记录无效");
  }
}

// GatewayWatch retains the public state used by CodeLens, hover and dashboards.
// This controller owns pagination, conflict handling and editing that state.
class GatewayAnnotations {
  constructor(host, request) {
    this.host = host;
    this.request = request;
  }

  // -- variable annotations (v1.0; optional gateway capability) ------------
  //
  // The cache is keyed by session and index and is a read-only mirror
  // of the gateway SQLite annotations.  Reads are synchronous (no HTTP per
  // row); writes validate the target against the current firmware/index,
  // never set force automatically, and preserve HTTP conflicts as
  // {status, code, detail, existing}.

  annotationContext() {
    const selected = this.host.selected();
    const index = this.host.index;
    if (!selected || !index || typeof index.digest !== "string" || !index.digest) return null;
    if (selected.active_index !== index.digest) return null;
    const buildId = typeof index.build_id === "string" && index.build_id
      ? index.build_id : (typeof selected.build_id === "string" ? selected.build_id : "");
    if (!buildId) return null;
    return {build_id: buildId, index_digest: index.digest};
  }

  annotationTarget(varKey) {
    if (!this.host.annotationAvailable || typeof varKey !== "string" || !varKey) return null;
    const context = this.annotationContext();
    if (!context) return null;
    if (!Array.isArray(this.host.index?.variables) || !this.host.index.variables.some((item) => item.key === varKey)) return null;
    return {...context, var_key: varKey};
  }

  annotationSummary(varKey) {
    if (!this.host.annotationAvailable || typeof varKey !== "string" || !varKey) return null;
    const context = this.annotationContext();
    const cache = this._annotationCacheFor(context);
    if (!cache) return null;
    return cache.map.get(varKey) || null;
  }

  _annotationCacheFor(context) {
    const cache = this.host.annotationCache;
    if (!context || !cache || cache.owner !== annotationOwner(this.host)) return null;
    return cache.build_id === context.build_id && cache.index_digest === context.index_digest ? cache : null;
  }

  _rememberAnnotation(context, record) {
    const current = this.annotationContext();
    if (!current || current.build_id !== context.build_id || current.index_digest !== context.index_digest) return false;
    let cache = this._annotationCacheFor(context);
    if (!cache) {
      cache = newCache(context, this.host);
      this.host.annotationCache = cache;
    }
    const previous = cache.map.get(record.var_key);
    cache.map.set(record.var_key, record);
    cache.pending?.set(record.var_key, record);
    this.host.annotationBuildId = context.build_id;
    this.host.annotationIndexDigest = context.index_digest;
    this.host.annotationError = null;
    return JSON.stringify(previous) !== JSON.stringify(record);
  }

  _forgetAnnotation(context, varKey) {
    const cache = this._annotationCacheFor(context);
    cache?.pending?.set(varKey, null);
    return cache ? cache.map.delete(varKey) : false;
  }

  _notifyAnnotationsChanged() {
    this.host.changed.fire();
    if (typeof this.host.onLenses === "function") this.host.onLenses();
  }

  // Called from refreshState (and safe to call repeatedly): refreshes the
  // capability flag, invalidates the cache when the firmware/index changes,
  // and starts one background load per context.  Errors are kept in
  // annotationError and never turn existing annotations into "unannotated".
  syncAnnotationState() {
    const capabilities = this.host.health?.capabilities;
    this.host.annotationAvailable = Array.isArray(capabilities) && capabilities.includes("annotations");
    const context = this.annotationContext();
    this.host.annotationBuildId = context ? context.build_id : "";
    this.host.annotationIndexDigest = context ? context.index_digest : "";
    if (!this.host.annotationAvailable || !context) {
      this.host.annotationCache = null;
      this.host.annotationError = null;
      return;
    }
    let cache = this._annotationCacheFor(context);
    if (!cache) {
      cache = newCache(context, this.host);
      this.host.annotationCache = cache;
      this.host.annotationError = null;
    }
    if (!cache.loaded && !cache.loading && !cache.attempted) {
      void this._fetchAnnotations(context).catch(() => {});
    }
  }

  _scopedRequest(context) {
    // The local Host can proxy /annotations to another Edge. Pin the target
    // of both reads and writes, including later pages and revision history.
    const owner = context.owner ?? annotationOwner(this.host);
    const device = this.host.selected();
    const values = {Device: device?.device_id, Session: device?.session_id, Instance: this.host.snapshot?.instance_id};
    const headers = {};
    for (const [name, value] of Object.entries(values)) {
      if (typeof value === "string" && value) headers["X-SmartCar-" + name] = encodeURIComponent(value);
    }
    return (route, options = {}) => {
      this._checkOwner({owner});
      return this.request(route, {...options, headers});
    };
  }

  async _fetchAllAnnotations(context) {
    const request = this._scopedRequest(context);
    const map = new Map();
    let offset = 0;
    for (let page = 0; page < 200; page += 1) {
      let data;
      try {
        data = await api.annotationList(request, context.build_id, {limit: 500, offset});
      } catch (error) {
        throw api.annotationTransportError(error);
      }
      if (!data || typeof data !== "object" || !Array.isArray(data.items)) {
        throw api.annotationFailure(0, "annotation_bad_response", "变量标注接口返回格式异常");
      }
      for (const item of data.items) {
        const annotation = item && item.annotation;
        if (!annotation || typeof annotation !== "object" || typeof annotation.var_key !== "string" || !annotation.var_key) {
          throw api.annotationFailure(0, "annotation_bad_response", "变量标注接口返回了无效的标注记录");
        }
        if (annotation.build_id && annotation.build_id !== context.build_id) {
          throw api.annotationFailure(0, "annotation_bad_response", "变量标注接口返回了其他固件的标注");
        }
        map.set(annotation.var_key, annotation);
      }
      const more = data.has_more === true || (data.has_more !== false && Number.isInteger(data.total) &&
        offset + data.items.length < data.total);
      if (!more) return map;
      if (!data.items.length) {
        throw api.annotationFailure(0, "annotation_bad_response", "变量标注分页返回空页但仍声明 has_more");
      }
      offset += data.items.length;
    }
    throw api.annotationFailure(0, "annotation_bad_response", "变量标注分页结果过长，未能完整加载");
  }

  _fetchAnnotations(context) {
    let cache = this._annotationCacheFor(context);
    if (!cache) {
      cache = newCache(context, this.host);
      this.host.annotationCache = cache;
    }
    if (cache.loading) return cache.loading;
    cache.attempted = true;
    cache.pending = new Map();
    const task = (async () => {
      try {
        const map = await this._fetchAllAnnotations(context);
        if (this._annotationCacheFor(context) !== cache) {
          return {available: true, build_id: context.build_id, index_digest: context.index_digest,
            total: map.size, stale: true};
        }
        // An editor can save or delete a variable while the list is paginating.
        // Do not let an earlier page roll that change back.
        for (const [key, record] of cache.pending) {
          if (record === null) map.delete(key);
          else if ((map.get(key)?.revision ?? -1) <= record.revision) map.set(key, record);
        }
        cache.map = map;
        cache.loaded = true;
        cache.error = null;
        this.host.annotationError = null;
        this.host.annotationBuildId = context.build_id;
        this.host.annotationIndexDigest = context.index_digest;
        this._notifyAnnotationsChanged();
        return {available: true, build_id: context.build_id, index_digest: context.index_digest, total: map.size};
      } catch (error) {
        const normalized = api.annotationTransportError(error);
        cache.error = normalized;
        if (this._annotationCacheFor(context) === cache) this.host.annotationError = normalized;
        throw normalized;
      } finally {
        cache.pending = null;
        cache.loading = null;
      }
    })();
    cache.loading = task;
    return task;
  }

  async refreshAnnotations() {
    if (!this.host.annotationAvailable) return {available: false, build_id: "", index_digest: "", total: 0};
    let context = this.annotationContext();
    if (!context) {
      await this.host.refresh(true).catch(() => {});
      context = this.annotationContext();
    }
    if (!this.host.annotationAvailable) return {available: false, build_id: "", index_digest: "", total: 0};
    if (!context) {
      throw api.annotationFailure(409, "annotation_context_unavailable", "当前设备未绑定固件索引，无法刷新变量标注");
    }
    this.host.annotationBuildId = context.build_id;
    this.host.annotationIndexDigest = context.index_digest;
    return this._fetchAnnotations(context);
  }

  _validateAnnotationTarget(target) {
    const parsed = api.annotationTarget(target);
    if (!this.host.annotationAvailable) {
      throw api.annotationFailure(404, "annotations_unavailable", "当前网关未启用变量标注能力，请升级网关后重试。");
    }
    const context = this.annotationContext();
    if (!context || parsed.build_id !== context.build_id || parsed.index_digest !== context.index_digest) {
      throw api.annotationFailure(409, "target_mismatch", "目标固件或索引已切换，请重新打开变量标注。");
    }
    if (!Array.isArray(this.host.index?.variables) || !this.host.index.variables.some((item) => item.key === parsed.var_key)) {
      throw api.annotationFailure(409, "target_mismatch", "目标变量已不在当前固件索引中，请重新加载。");
    }
    return {target: parsed, context: {...context, owner: annotationOwner(this.host)}};
  }

  _checkOwner(context) {
    if (context.owner !== annotationOwner(this.host))
      throw api.annotationFailure(409, "target_mismatch", "设备会话已切换，请重新打开当前设备的标注。");
  }

  async _validateAnnotationTargetForWrite(target) {
    const {target: parsed, context} = this._validateAnnotationTarget(target);
    let snapshot;
    try {
      snapshot = await this.request("workspace");
    } catch (error) {
      throw api.annotationTransportError(error);
    }
    const device = this.host.selected(snapshot);
    this._checkOwner(context);
    if (!snapshot || annotationOwner(this.host, snapshot) !== context.owner || !device?.online ||
        device.active_index !== parsed.index_digest ||
        (device.build_id && device.build_id !== parsed.build_id)) {
      throw api.annotationFailure(409, "target_mismatch", "目标固件或索引已切换，请重新打开变量标注。");
    }
    const current = this.annotationContext();
    if (!current || current.build_id !== parsed.build_id || current.index_digest !== parsed.index_digest) {
      throw api.annotationFailure(409, "target_mismatch", "目标固件或索引已切换，请重新打开变量标注。");
    }
    return {target: parsed, context};
  }

  _annotationPayload(body, {requireExpected = false} = {}) {
    if (!body || typeof body !== "object" || Array.isArray(body)) {
      throw api.annotationFailure(422, "invalid_argument", "标注请求体必须是对象");
    }
    const payload = {...body};
    // index_digest is client-side context validation only; build_id/var_key
    // come from the path.  None of them belong in the frozen HTTP body.
    delete payload.index_digest;
    delete payload.build_id;
    delete payload.var_key;
    if (requireExpected && !Object.hasOwn(payload, "expected_revision")) {
      throw api.annotationFailure(422, "invalid_argument", "保存标注需要 expected_revision（新建用 0）");
    }
    return payload;
  }

  async openAnnotation(target) {
    const {target: parsed} = this._validateAnnotationTarget(target);
    if (typeof this.host.view?.openAnnotation !== "function") {
      throw api.annotationFailure(0, "annotation_editor_unavailable", "变量标注编辑页尚未就绪，请更新前端面板后重试。");
    }
    await this.host.view.openAnnotation({...parsed});
    return parsed;
  }

  async getAnnotation(target) {
    const {target: parsed, context} = this._validateAnnotationTarget(target);
    let record;
    try {
      record = await api.annotationGet(this._scopedRequest(context), parsed);
    } catch (error) {
      const normalized = api.annotationTransportError(error);
      // Only the annotation router's explicit "not annotated" 404 means
      // null.  Route-missing 404s, 403/503/500 and network errors are thrown.
      this._checkOwner(context);
      if (normalized.status === 404 && normalized.detail === "标注不存在") {
        this._forgetAnnotation(context, parsed.var_key);
        return null;
      }
      throw normalized;
    }
    this._checkOwner(context);
    validateRecord(record, parsed);
    // Read paths update the cache silently: periodic refreshes must never
    // reset an editor's local draft.
    this._rememberAnnotation(context, record);
    return record;
  }

  async saveAnnotation(target, body) {
    const payload = this._annotationPayload(body, {requireExpected: true});
    const {target: parsed, context} = await this._validateAnnotationTargetForWrite(target);
    let record;
    try {
      record = await api.annotationSave(this._scopedRequest(context), parsed, payload);
    } catch (error) {
      throw api.annotationTransportError(error);
    }
    this._checkOwner(context);
    validateRecord(record, parsed);
    this._rememberAnnotation(context, record);
    this._notifyAnnotationsChanged();
    return record;
  }

  async deleteAnnotation(target, expectedRevision) {
    if (expectedRevision === undefined) {
      throw api.annotationFailure(422, "invalid_argument", "删除标注需要 expectedRevision（当前修订号；无记录可用 0）");
    }
    if (expectedRevision !== null && (!Number.isInteger(expectedRevision) || expectedRevision < 0)) {
      throw api.annotationFailure(422, "invalid_argument", "expectedRevision 必须是非负整数或 null");
    }
    const {target: parsed, context} = await this._validateAnnotationTargetForWrite(target);
    let result;
    try {
      result = await api.annotationDelete(this._scopedRequest(context), parsed, expectedRevision);
    } catch (error) {
      throw api.annotationTransportError(error);
    }
    this._checkOwner(context);
    if (!result || typeof result !== "object" || Array.isArray(result) || typeof result.deleted !== "boolean") {
      throw api.annotationFailure(0, "annotation_bad_response", "删除标注接口返回格式异常");
    }
    this._forgetAnnotation(context, parsed.var_key);
    this._notifyAnnotationsChanged();
    return result;
  }

  async getAnnotationRevisions(target) {
    const {target: parsed, context} = this._validateAnnotationTarget(target);
    let data;
    try {
      data = await api.annotationRevisions(this._scopedRequest(context), parsed);
    } catch (error) {
      throw api.annotationTransportError(error);
    }
    this._checkOwner(context);
    if (!data || typeof data !== "object" || !Array.isArray(data.items)) {
      throw api.annotationFailure(0, "annotation_bad_response", "变量标注修订接口返回格式异常");
    }
    // Return the revision list itself; entries are the server's
    // {revision, action, snapshot, actor, recorded_at} objects (newest first).
    return data.items;
  }

  async restoreAnnotation(target, body) {
    const payload = this._annotationPayload(body);
    if (!Object.hasOwn(payload, "revision")) {
      throw api.annotationFailure(422, "invalid_argument", "恢复标注需要 revision");
    }
    const {target: parsed, context} = await this._validateAnnotationTargetForWrite(target);
    let record;
    try {
      record = await api.annotationRestore(this._scopedRequest(context), parsed, payload);
    } catch (error) {
      throw api.annotationTransportError(error);
    }
    this._checkOwner(context);
    validateRecord(record, parsed);
    this._rememberAnnotation(context, record);
    this._notifyAnnotationsChanged();
    return record;
  }
}

module.exports = {GatewayAnnotations, annotationOwner};
