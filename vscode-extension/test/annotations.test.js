// Data-layer tests for VS Code annotation helpers: no VS Code window, no
// running gateway.  HTTP is mocked at the fetch boundary (same style as
// gateway-api.test.js); the frontend Dashboard is stubbed so this file does
// not depend on the browser/VS Code UI work.
const test = require("node:test");
const assert = require("node:assert/strict");
const Module = require("node:module");

const api = require("../gateway-api");

const originalLoad = Module._load;
Module._load = function (name, parent, isMain) {
  if (name === "vscode") {
    return {
      workspace: {getConfiguration: () => ({get: (_, fallback) => fallback})},
      window: {showInformationMessage() {}, showErrorMessage() {}, setStatusBarMessage() {}},
      EventEmitter: class {fire() {} dispose() {}},
    };
  }
  if (name === "./dashboard" && parent && /gateway-watch\.js$/.test(parent.filename)) {
    return {Dashboard: class DashboardStub {update() {} dispose() {}}};
  }
  return originalLoad.call(this, name, parent, isMain);
};
const {GatewayWatch} = require("../gateway-watch");
const {AnnotationPanels} = require("../annotation-panels");
const {annotationOwner} = require("../gateway-annotations");
Module._load = originalLoad;

const DIGEST = "d".repeat(64);
const BUILD = "b".repeat(32);
const OTHER_DIGEST = "e".repeat(64);
const OTHER_BUILD = "c".repeat(32);

function makeIndex(overrides = {}) {
  return {
    digest: DIGEST, build_id: BUILD, variables: [
      {key: "k1", name: "speed_left", file: "control/speed.c", type_name: "float", scope: "global",
        size: 4, encoding: "float", line: 1, address: 0x20000000, readable: true, writable: true},
      {key: "k2", name: "drive_mode", file: "control/mode.c", type_name: "int", scope: "global",
        size: 4, encoding: "unsigned", line: 2, address: 0x20000004, readable: true, writable: true},
    ],
    ...overrides,
  };
}

function snapshotFor(index) {
  return {
    selected: "dev", revision: 3,
    devices: [{device_id: "dev", name: "demo", online: true, session_id: "s1",
      active_index: index.digest, build_id: index.build_id, min_period: 20}],
    watch: {dev: {}}, plots: {dev: {}},
  };
}

function record(key = "k1", overrides = {}) {
  return {
    build_id: BUILD, var_key: key, display_name: "左轮速度", description: "左侧轮速",
    unit: "cm/s", range: {min: 0, max: 200}, enum_labels: {}, tags: ["速度"],
    provenance: "manual", confidence: null, author: "local",
    created_at: 1700000000000, updated_at: 1700000000000, revision: 1,
    ...overrides,
  };
}

function targetFor(key = "k1", build = BUILD, digest = DIGEST) {
  return {build_id: build, index_digest: digest, var_key: key};
}

function makeHost({snapshot, index, health, latest = {}} = {}) {
  const host = Object.create(GatewayWatch.prototype);
  Object.assign(host, {
    snapshot, index, health, latest,
    annotationAvailable: false, annotationBuildId: "", annotationIndexDigest: "",
    annotationError: null, annotationCache: null,
    changed: {fires: 0, fire() {this.fires += 1;}},
    lenses: 0,
    onLenses() {this.lenses += 1;},
    view: {},
    temporaryWatch: new Map(),
    refresh: async () => {},
  });
  return host;
}

function mockFetch(t, handler) {
  const old = global.fetch;
  const calls = [];
  global.fetch = async (url, options = {}) => {
    const path = url.split("/api/v1/")[1];
    const method = (options.method || "GET").toUpperCase();
    let body;
    if (options.body !== undefined) {
      try {body = JSON.parse(options.body);} catch {body = options.body;}
    }
    calls.push({path, method, body});
    const out = handler(path, {method, body});
    if (out instanceof Error) throw out;
    const [status, json] = out;
    return {ok: status >= 200 && status < 300, status, json: async () => structuredClone(json)};
  };
  t.after(() => {global.fetch = old;});
  return calls;
}

async function errorWith(promise, expected) {
  await assert.rejects(promise, (error) => {
    for (const [key, value] of Object.entries(expected)) {
      assert.deepEqual(error[key], value, `${key}: ${error.message}`);
    }
    return true;
  });
}

test("annotation HTTP helpers · paths, query/body, target validation and error shape", async () => {
  const calls = [];
  const request = async (path, options = {}) => {calls.push({path, options}); return {ok: true};};

  const target = {build_id: "b/1", index_digest: DIGEST, var_key: "k/2"};
  assert.equal(api.annotationPath(target), "annotations/b%2F1/k%2F2");
  await api.annotationList(request, "b 1", {limit: 500, offset: 1000});
  assert.equal(calls.at(-1).path, "annotations?build_id=b+1&limit=500&offset=1000");
  assert.deepEqual(calls.at(-1).options, {});
  await api.annotationGet(request, target);
  assert.deepEqual(calls.at(-1), {path: "annotations/b%2F1/k%2F2", options: {}});
  await api.annotationSave(request, target, {display_name: "左轮速度", expected_revision: 0});
  assert.deepEqual(calls.at(-1), {path: "annotations/b%2F1/k%2F2",
    options: {method: "PUT", body: {display_name: "左轮速度", expected_revision: 0}}});
  await api.annotationDelete(request, target, 2);
  assert.deepEqual(calls.at(-1), {path: "annotations/b%2F1/k%2F2?expected_revision=2", options: {method: "DELETE"}});
  await api.annotationDelete(request, target, null);
  assert.deepEqual(calls.at(-1), {path: "annotations/b%2F1/k%2F2", options: {method: "DELETE"}});
  await api.annotationRevisions(request, target);
  assert.deepEqual(calls.at(-1), {path: "annotations/b%2F1/k%2F2/revisions", options: {}});
  await api.annotationRestore(request, target, {revision: 1, expected_revision: 2});
  assert.deepEqual(calls.at(-1), {path: "annotations/b%2F1/k%2F2/restore",
    options: {method: "POST", body: {revision: 1, expected_revision: 2}}});
  assert.equal(calls.some((call) => JSON.stringify(call).includes("index_digest")), false);

  for (const bad of [null, {}, {build_id: "b", index_digest: DIGEST}, {build_id: "b", index_digest: "d", var_key: ""}]) {
    assert.throws(() => api.annotationTarget(bad), (error) =>
      error.status === 422 && error.code === "invalid_target" && error.conflict === false);
  }
  assert.throws(() => api.annotationPath({build_id: "b", index_digest: DIGEST}), (error) =>
    error.status === 422 && error.code === "invalid_target");

  const before = calls.length;
  await errorWith(api.annotationList(request, "", {}), {status: 422, code: "invalid_argument"});
  await errorWith(api.annotationList(request, BUILD, {limit: 501}), {status: 422, code: "invalid_argument"});
  await errorWith(api.annotationList(request, BUILD, {offset: -1}), {status: 422, code: "invalid_argument"});
  await errorWith(api.annotationDelete(request, target, -1), {status: 422, code: "invalid_argument"});
  assert.equal(calls.length, before);

  const conflict = api.failure(409, "标注已被其他操作修改", {
    detail: "标注已被其他操作修改", code: "revision_mismatch", existing: {revision: 2},
  });
  assert.equal(conflict.status, 409);
  assert.equal(conflict.conflict, true);
  assert.equal(conflict.code, "revision_mismatch");
  assert.equal(conflict.detail, "标注已被其他操作修改");
  assert.deepEqual(conflict.existing, {revision: 2});
  const protectedError = api.failure(409, "受保护", {
    detail: "受保护", code: "provenance_protected", existing: null,
  });
  assert.equal(protectedError.existing, null);
  assert(Object.hasOwn(protectedError, "existing"));
  assert.equal(api.failure(403, "当前连接只允许查看").detail, "当前连接只允许查看");

  const network = api.annotationTransportError(Object.assign(new Error("fetch failed"), {name: "TypeError"}));
  assert.deepEqual([network.status, network.code, network.detail, network.existing],
    [0, "annotation_network_error", "fetch failed", null]);
  const timeout = api.annotationTransportError(Object.assign(new Error("timed out"), {name: "TimeoutError"}));
  assert.equal(timeout.code, "annotation_timeout");
  const local = api.annotationFailure(409, "target_mismatch", "已切换", {revision: 2});
  assert.equal(api.annotationTransportError(local), local);
});

test("annotation cache · sync summary, pagination, build/index isolation and legacy gateway", async (t) => {
  const index = makeIndex();
  const snapshot = snapshotFor(index);
  const host = makeHost({snapshot, index, health: {mode: "host", capabilities: ["workbench", "annotations"]}});
  const first = record("k1");
  const second = record("k2", {display_name: "模式", unit: "", provenance: "imported"});
  const listCalls = [];
  const calls = mockFetch(t, (path) => {
    if (!path.startsWith("annotations?")) throw new Error(`unexpected ${path}`);
    const query = new URLSearchParams(path.split("?")[1]);
    listCalls.push(query);
    const buildId = query.get("build_id");
    if (buildId === OTHER_BUILD) return [200, {items: [], total: 0, limit: 500, offset: 0, has_more: false}];
    assert.equal(buildId, BUILD);
    const offset = Number(query.get("offset"));
    if (offset === 0) return [200, {items: [{annotation: first, variable: null}], total: 2, limit: 500, offset: 0, has_more: true}];
    if (offset === 1) return [200, {items: [{annotation: second, variable: null}], total: 2, limit: 500, offset: 1, has_more: false}];
    throw new Error(`unexpected offset ${offset}`);
  });

  host.syncAnnotationState();
  assert.equal(host.annotationAvailable, true);
  assert.equal(host.annotationBuildId, BUILD);
  assert.equal(host.annotationIndexDigest, DIGEST);
  assert.equal(host.annotationCache.build_id, BUILD);
  await host.annotationCache.loading;

  assert.equal(host.changed.fires, 1);
  assert.equal(host.lenses, 1);
  assert.equal(host.annotationSummary("k1").display_name, "左轮速度");
  assert.equal(host.annotationSummary("k2").display_name, "模式");
  assert.equal(host.annotationSummary("missing"), null);
  assert.deepEqual(host.annotationSummary("k1").tags, ["速度"]);
  assert.deepEqual(host.annotationTarget("k1"), {build_id: BUILD, index_digest: DIGEST, var_key: "k1"});
  assert.equal(host.annotationTarget("missing"), null);
  assert.deepEqual(listCalls.map((query) => query.get("offset")), ["0", "1"]);
  assert.equal(calls.length, 2);

  // Summary reads are synchronous and never issue HTTP.
  const before = calls.length;
  host.annotationSummary("k1");
  host.annotationTarget("k2");
  host.currentValue("k1");
  assert.equal(calls.length, before);
  host.latest = {k1: 12.5};
  assert.equal(host.currentValue("k1"), 12.5);
  assert.equal(host.currentValue("missing"), undefined);

  // Old gateways (no "annotations" capability): no HTTP, no annotation state,
  // and all existing plugin data stays untouched.
  host.health = {mode: "host", capabilities: ["workbench"]};
  host.syncAnnotationState();
  assert.equal(host.annotationAvailable, false);
  assert.equal(host.annotationSummary("k1"), null);
  assert.equal(host.annotationTarget("k1"), null);
  assert.equal(host.annotationCache, null);
  assert.equal(calls.length, before);

  // Capability comes back -> one automatic load for the same context.
  host.health = {mode: "host", capabilities: ["annotations"]};
  host.syncAnnotationState();
  await host.annotationCache.loading;
  assert.equal(host.annotationSummary("k1").display_name, "左轮速度");
  assert.equal(calls.length, before + 2);

  // Switching the bound firmware index/build invalidates the old cache and
  // keys the new cache separately (no cross-build leakage).
  const nextIndex = makeIndex({digest: OTHER_DIGEST, build_id: OTHER_BUILD});
  host.index = nextIndex;
  host.snapshot = snapshotFor(nextIndex);
  host.syncAnnotationState();
  assert.equal(host.annotationSummary("k1"), null);
  assert.equal(host.annotationBuildId, OTHER_BUILD);
  assert.equal(host.annotationIndexDigest, OTHER_DIGEST);
  await host.annotationCache.loading;
  assert.equal(host.annotationSummary("k1"), null);
  assert.deepEqual(host.annotationTarget("k1"),
    {build_id: OTHER_BUILD, index_digest: OTHER_DIGEST, var_key: "k1"});
  assert.equal(listCalls.at(-1).get("build_id"), OTHER_BUILD);

  // No active index / mismatched binding -> no annotation target and no HTTP.
  host.snapshot = snapshotFor(nextIndex);
  host.snapshot.devices[0].active_index = DIGEST;
  const lastCalls = calls.length;
  host.syncAnnotationState();
  assert.equal(host.annotationSummary("k1"), null);
  assert.equal(host.annotationTarget("k1"), null);
  assert.equal(calls.length, lastCalls);
});

test("refreshAnnotations · explicit refresh, structured errors keep old cache, unavailable/legacy", async (t) => {
  const index = makeIndex();
  const snapshot = snapshotFor(index);
  const host = makeHost({snapshot, index, health: {capabilities: ["annotations"]}});
  let mode = "ok";
  const calls = mockFetch(t, (path) => {
    if (!path.startsWith("annotations?")) throw new Error(`unexpected ${path}`);
    if (mode === "ok") return [200, {items: [{annotation: record("k1"), variable: null}], total: 1, limit: 500, offset: 0, has_more: false}];
    if (mode === "forbidden") return [403, {detail: "当前连接只允许查看"}];
    if (mode === "busy") return [503, {detail: "标注库繁忙，请稍后重试", code: "busy"}];
    throw new Error(`unknown mode ${mode}`);
  });

  host.syncAnnotationState();
  await host.annotationCache.loading;
  assert.equal(host.annotationSummary("k1").revision, 1);
  const fires = host.changed.fires, lenses = host.lenses;

  mode = "ok";
  const refreshed = await host.refreshAnnotations();
  assert.deepEqual(refreshed, {available: true, build_id: BUILD, index_digest: DIGEST, total: 1});
  assert.equal(host.changed.fires, fires + 1);
  assert.equal(host.lenses, lenses + 1);

  // 403 must be surfaced, not treated as "no annotations"; previous known
  // cache stays available and the error is kept for the UI.
  mode = "forbidden";
  const requestCount = calls.length;
  await errorWith(host.refreshAnnotations(), {status: 403, detail: "当前连接只允许查看"});
  assert.equal(host.annotationSummary("k1").revision, 1);
  assert.equal(host.annotationError.status, 403);
  assert.equal(host.annotationError.detail, "当前连接只允许查看");
  assert.equal(calls.length, requestCount + 1);
  assert.equal(host.changed.fires, fires + 1);

  // A newly bound context that fails to load has no summary (never a fake
  // empty result) and carries the structured 503 code.
  const nextIndex = makeIndex({digest: OTHER_DIGEST, build_id: OTHER_BUILD});
  host.index = nextIndex;
  host.snapshot = snapshotFor(nextIndex);
  mode = "busy";
  host.syncAnnotationState();
  await errorWith(host.annotationCache.loading, {status: 503, code: "busy", detail: "标注库繁忙，请稍后重试"});
  assert.equal(host.annotationSummary("k1"), null);
  assert.equal(host.annotationError.code, "busy");

  // Legacy gateway: refreshAnnotations degrades without HTTP.
  host.health = {capabilities: []};
  host.syncAnnotationState();
  const before = calls.length;
  assert.deepEqual(await host.refreshAnnotations(),
    {available: false, build_id: "", index_digest: "", total: 0});
  assert.equal(calls.length, before);
});

test("getAnnotation · explicit 404 is null; route/permission/network errors are not", async (t) => {
  const index = makeIndex();
  const snapshot = snapshotFor(index);
  const host = makeHost({snapshot, index, health: {capabilities: ["annotations"]}});
  host.annotationAvailable = true;
  const target = targetFor("k1");
  let reply;
  const calls = mockFetch(t, (path, {method}) => {
    if (path === `annotations/${BUILD}/k1` && method === "GET") return reply;
    throw new Error(`unexpected ${method} ${path}`);
  });

  reply = [200, record("k1")];
  const found = await host.getAnnotation(target);
  assert.equal(found.display_name, "左轮速度");
  assert.equal(host.annotationSummary("k1").display_name, "左轮速度");
  assert.equal(host.changed.fires, 0); // read paths update cache silently

  reply = [404, {detail: "标注不存在"}];
  assert.equal(await host.getAnnotation(target), null);
  assert.equal(host.annotationSummary("k1"), null);

  reply = [404, {detail: "Not Found"}];
  await errorWith(host.getAnnotation(target), {status: 404, detail: "Not Found"});
  reply = [403, {detail: "当前连接只允许查看"}];
  await errorWith(host.getAnnotation(target), {status: 403, detail: "当前连接只允许查看"});
  reply = [503, {detail: "标注库繁忙，请稍后重试", code: "busy"}];
  await errorWith(host.getAnnotation(target), {status: 503, code: "busy", detail: "标注库繁忙，请稍后重试"});
  reply = [200, {items: []}];
  await errorWith(host.getAnnotation(target), {status: 0, code: "annotation_bad_response"});
  reply = new TypeError("fetch failed");
  await errorWith(host.getAnnotation(target),
    {status: 0, code: "annotation_network_error", detail: "fetch failed", existing: null});

  const before = calls.length;
  await errorWith(host.getAnnotation({...target, index_digest: OTHER_DIGEST}),
    {status: 409, code: "target_mismatch"});
  assert.equal(calls.length, before);
  host.annotationAvailable = false;
  await errorWith(host.getAnnotation(target), {status: 404, code: "annotations_unavailable"});
  assert.equal(calls.length, before);
  await errorWith(host.getAnnotation({build_id: BUILD}), {status: 422, code: "invalid_target"});
  assert.equal(calls.length, before);
});

test("saveAnnotation · expected_revision, target revalidation, cache/events, 409 preserved", async (t) => {
  const index = makeIndex();
  const snapshot = snapshotFor(index);
  const host = makeHost({snapshot, index, health: {capabilities: ["annotations"]}});
  host.annotationAvailable = true;
  const target = targetFor("k1");
  let putReply = [200, record("k1", {unit: "cm/s", revision: 2})];
  let workspaceReply = [200, snapshot];
  const calls = mockFetch(t, (path, {method}) => {
    if (path === "workspace" && method === "GET") return workspaceReply;
    if (path === `annotations/${BUILD}/k1` && method === "PUT") return putReply;
    throw new Error(`unexpected ${method} ${path}`);
  });

  const saved = await host.saveAnnotation(target, {
    display_name: "左轮速度", unit: "cm/s", provenance: "manual", expected_revision: 1,
    force: false, index_digest: DIGEST, build_id: BUILD, var_key: "k1",
  });
  assert.equal(saved.revision, 2);
  const put = calls.find((call) => call.method === "PUT");
  assert.equal(put.path, `annotations/${BUILD}/k1`);
  assert.deepEqual(put.body, {
    display_name: "左轮速度", unit: "cm/s", provenance: "manual", expected_revision: 1, force: false,
  });
  assert.equal(host.annotationSummary("k1").revision, 2);
  assert.equal(host.changed.fires, 1);
  assert.equal(host.lenses, 1);

  // Missing expected_revision fails locally before any HTTP.
  let before = calls.length;
  await errorWith(host.saveAnnotation(target, {display_name: "x"}), {status: 422, code: "invalid_argument"});
  assert.equal(calls.length, before);

  // 409 revision_mismatch is preserved exactly; no retry, no automatic force.
  const latest = record("k1", {display_name: "别人改的", revision: 2});
  putReply = [409, {detail: "标注已被其他操作修改：期望版本 1，当前版本 2；请重新加载后再保存",
    code: "revision_mismatch", existing: latest}];
  const cached = host.annotationSummary("k1");
  await errorWith(host.saveAnnotation(target, {display_name: "旧客户端", expected_revision: 1}), {
    status: 409, conflict: true, code: "revision_mismatch",
    detail: "标注已被其他操作修改：期望版本 1，当前版本 2；请重新加载后再保存",
    existing: latest,
  });
  assert.equal(calls.filter((call) => call.method === "PUT").length, 2);
  assert.deepEqual(host.annotationSummary("k1"), cached);

  // provenance_protected also keeps code/existing/detail.
  putReply = [409, {detail: "当前是人工标注（manual），AI 推断不能自动覆盖；如确需覆盖请由用户确认后传 force=true",
    code: "provenance_protected", existing: record("k1")}];
  await errorWith(host.saveAnnotation(target, {provenance: "code-ai", confidence: 0.8, expected_revision: 2}), {
    status: 409, code: "provenance_protected",
  });
  assert.equal(host.annotationSummary("k1").revision, 2);

  // The target must still match the gateway's freshly-read workspace: a
  // locally stale cache may not write to a switched index/build.
  const switched = snapshotFor(index);
  switched.devices[0].active_index = OTHER_DIGEST;
  workspaceReply = [200, switched];
  putReply = [200, record("k1", {revision: 3})];
  const putCount = calls.filter((call) => call.method === "PUT").length;
  await errorWith(host.saveAnnotation(target, {display_name: "不应写入", expected_revision: 2}),
    {status: 409, code: "target_mismatch"});
  assert.equal(calls.filter((call) => call.method === "PUT").length, putCount);

  // Explicit user-confirmed force is forwarded untouched (never set here).
  workspaceReply = [200, snapshot];
  putReply = [200, record("k1", {display_name: "人工确认覆盖", provenance: "code-ai",
    confidence: 0.8, revision: 3})];
  const forced = await host.saveAnnotation(target, {display_name: "人工确认覆盖", provenance: "code-ai",
    confidence: 0.8, expected_revision: 2, force: true});
  assert.equal(calls.filter((call) => call.method === "PUT").at(-1).body.force, true);
  assert.equal(forced.provenance, "code-ai");
  assert.equal(host.annotationSummary("k1").revision, 3);
});

test("deleteAnnotation · expected revision query, cache removal, local and HTTP conflict handling", async (t) => {
  const index = makeIndex();
  const snapshot = snapshotFor(index);
  const host = makeHost({snapshot, index, health: {capabilities: ["annotations"]}});
  host.annotationAvailable = true;
  const context = {build_id: BUILD, index_digest: DIGEST};
  host._rememberAnnotation(context, record("k1"));
  const target = targetFor("k1");
  let deleteReply = [200, {deleted: true, build_id: BUILD, var_key: "k1"}];
  let workspaceReply = [200, snapshot];
  const calls = mockFetch(t, (path, {method}) => {
    if (path === "workspace" && method === "GET") return workspaceReply;
    if (path.startsWith(`annotations/${BUILD}/k1`) && method === "DELETE") return deleteReply;
    throw new Error(`unexpected ${method} ${path}`);
  });

  const deleted = await host.deleteAnnotation(target, 1);
  assert.deepEqual(deleted, {deleted: true, build_id: BUILD, var_key: "k1"});
  assert.equal(calls.find((call) => call.method === "DELETE").path,
    `annotations/${BUILD}/k1?expected_revision=1`);
  assert.equal(host.annotationSummary("k1"), null);
  assert.equal(host.changed.fires, 1);
  assert.equal(host.lenses, 1);

  // expectedRevision is mandatory and validated locally (no HTTP).
  const before = calls.length;
  await errorWith(host.deleteAnnotation(target, undefined), {status: 422, code: "invalid_argument"});
  await errorWith(host.deleteAnnotation(target, -1), {status: 422, code: "invalid_argument"});
  await errorWith(host.deleteAnnotation(target, "1"), {status: 422, code: "invalid_argument"});
  assert.equal(calls.length, before);

  // Stale revision conflict: fields preserved, cache untouched.
  host._rememberAnnotation(context, record("k1", {revision: 2}));
  deleteReply = [409, {detail: "标注已被其他操作修改：期望版本 1，当前版本 2；请重新加载后再保存",
    code: "revision_mismatch", existing: record("k1", {revision: 2})}];
  await errorWith(host.deleteAnnotation(target, 1), {
    status: 409, conflict: true, code: "revision_mismatch", existing: record("k1", {revision: 2}),
  });
  assert.equal(host.annotationSummary("k1").revision, 2);

  // Idempotent missing result still drops any stale cache entry.
  deleteReply = [200, {deleted: false, build_id: BUILD, var_key: "k1"}];
  assert.equal((await host.deleteAnnotation(target, 0)).deleted, false);
  assert.equal(host.annotationSummary("k1"), null);

  // Fresh workspace mismatch: no DELETE request leaves the plugin.
  host._rememberAnnotation(context, record("k1"));
  workspaceReply = [200, {...snapshot, selected: "other"}];
  deleteReply = [200, {deleted: true, build_id: BUILD, var_key: "k1"}];
  const deleteCount = calls.filter((call) => call.method === "DELETE").length;
  await errorWith(host.deleteAnnotation(target, 1), {status: 409, code: "target_mismatch"});
  assert.equal(calls.filter((call) => call.method === "DELETE").length, deleteCount);
  assert.equal(host.annotationSummary("k1").revision, 1);
});

test("getAnnotationRevisions + restoreAnnotation · items, payload, cache, conflicts, force", async (t) => {
  const index = makeIndex();
  const snapshot = snapshotFor(index);
  const host = makeHost({snapshot, index, health: {capabilities: ["annotations"]}});
  host.annotationAvailable = true;
  const target = targetFor("k1");
  const items = [
    {revision: 2, action: "update", snapshot: record("k1", {revision: 2}), actor: "alice", recorded_at: 2},
    {revision: 1, action: "create", snapshot: record("k1"), actor: "local", recorded_at: 1},
  ];
  let revisionsReply = [200, {items}];
  let restoreReply = [200, record("k1", {display_name: "旧版本", revision: 3})];
  let workspaceReply = [200, snapshot];
  const calls = mockFetch(t, (path, {method}) => {
    if (path === "workspace" && method === "GET") return workspaceReply;
    if (path === `annotations/${BUILD}/k1/revisions` && method === "GET") return revisionsReply;
    if (path === `annotations/${BUILD}/k1/restore` && method === "POST") return restoreReply;
    throw new Error(`unexpected ${method} ${path}`);
  });

  assert.deepEqual(await host.getAnnotationRevisions(target), items);
  revisionsReply = [500, {detail: "boom"}];
  await errorWith(host.getAnnotationRevisions(target), {status: 500, detail: "boom"});
  revisionsReply = [200, {wrong: true}];
  await errorWith(host.getAnnotationRevisions(target), {status: 0, code: "annotation_bad_response"});
  revisionsReply = [404, {detail: "标注不存在"}];
  await errorWith(host.getAnnotationRevisions(target), {status: 404, detail: "标注不存在"});

  const restored = await host.restoreAnnotation(target, {
    revision: 1, expected_revision: 2, force: false, index_digest: DIGEST, build_id: BUILD, var_key: "k1",
  });
  const post = calls.find((call) => call.method === "POST");
  assert.equal(post.path, `annotations/${BUILD}/k1/restore`);
  assert.deepEqual(post.body, {revision: 1, expected_revision: 2, force: false});
  assert.equal(restored.revision, 3);
  assert.equal(host.annotationSummary("k1").display_name, "旧版本");
  assert.equal(host.changed.fires, 1);
  assert.equal(host.lenses, 1);

  // Missing revision fails locally; nothing is sent.
  let before = calls.length;
  await errorWith(host.restoreAnnotation(target, {expected_revision: 3}), {status: 422, code: "invalid_argument"});
  assert.equal(calls.length, before);

  // Protected restore conflict preserves code/existing/detail; explicit force
  // from the caller is forwarded untouched.
  restoreReply = [409, {detail: "当前是人工标注（manual），AI 推断不能自动覆盖；如确需覆盖请由用户确认后传 force=true",
    code: "provenance_protected", existing: record("k1", {revision: 3})}];
  await errorWith(host.restoreAnnotation(target, {revision: 1, expected_revision: 3}), {
    status: 409, conflict: true, code: "provenance_protected", existing: record("k1", {revision: 3}),
  });
  restoreReply = [200, record("k1", {provenance: "code-ai", confidence: 0.5, revision: 4})];
  await host.restoreAnnotation(target, {revision: 1, expected_revision: 3, force: true});
  assert.equal(calls.filter((call) => call.method === "POST").at(-1).body.force, true);
  assert.equal(host.annotationSummary("k1").revision, 4);

  // Fresh workspace mismatch: no restore request.
  workspaceReply = [200, {...snapshot, devices: [{...snapshot.devices[0], build_id: OTHER_BUILD}]}];
  const postCount = calls.filter((call) => call.method === "POST").length;
  await errorWith(host.restoreAnnotation(target, {revision: 1, expected_revision: 4}),
    {status: 409, code: "target_mismatch"});
  assert.equal(calls.filter((call) => call.method === "POST").length, postCount);
});

test("openAnnotation + fromEditor('annotate') · editor hook, guard rails, cursor flow", async (t) => {
  const index = makeIndex();
  const snapshot = snapshotFor(index);
  const host = makeHost({snapshot, index, health: {capabilities: ["annotations"]}});
  host.annotationAvailable = true;
  const target = targetFor("k1");
  const seen = [];
  host.view = {openAnnotation: async (value) => {seen.push(value);}};
  assert.deepEqual(await host.openAnnotation(target), target);
  assert.deepEqual(seen, [target]);

  // Frontend editor not ready yet: local error (commands show it), no crash.
  host.view = {};
  await errorWith(host.openAnnotation(target), {status: 0, code: "annotation_editor_unavailable"});
  host.view = {openAnnotation: async () => {}};
  await errorWith(host.openAnnotation({...target, index_digest: OTHER_DIGEST}),
    {status: 409, code: "target_mismatch"});
  await errorWith(host.openAnnotation({...target, var_key: "missing"}), {status: 409, code: "target_mismatch"});
  host.annotationAvailable = false;
  await errorWith(host.openAnnotation(target), {status: 404, code: "annotations_unavailable"});

  // "annotateAtCursor" path: resolve the editor variable against the current
  // index, validate, then delegate to view.openAnnotation(target).
  host.annotationAvailable = true;
  host.health = {mode: "host", capabilities: ["annotations"]};
  host.view = {openAnnotation: async (value) => {seen.push(value);}};
  seen.length = 0;
  mockFetch(t, (path, {method}) => {
    if (path === "health") {
      return [200, {service: "smartcar-debug", api_version: 1, mode: "host", mcu_handshake: "v2-direct"}];
    }
    throw new Error(`unexpected ${method} ${path}`);
  });
  await host.fromEditor("annotate", index.variables[0]);
  assert.deepEqual(seen, [{build_id: BUILD, index_digest: DIGEST, var_key: "k1"}]);
});

test("refreshState · automatic capability/cache refresh, current value, legacy gateway fallback", async (t) => {
  const index = makeIndex();
  const snapshot = snapshotFor(index);
  const host = makeHost({snapshot: undefined, index: undefined, health: undefined});
  host.statusBar = {text: "", tooltip: ""};
  host.connecting = false;
  host.onIndex = async () => {};
  let healthReply = {service: "smartcar-debug", api_version: 1, mode: "host",
    mcu_handshake: "v2-direct", capabilities: ["workbench", "annotations"]};
  let annotationCalls = 0;
  mockFetch(t, (path) => {
    if (path === "health") return [200, healthReply];
    if (path === "workspace") return [200, snapshot];
    if (path === "latest") return [200, {dev: {session_id: "s1", values: {k1: 12.5}}}];
    if (path === `indexes/${DIGEST}`) return [200, index];
    if (path.startsWith("annotations?")) {
      annotationCalls += 1;
      return [200, {items: [{annotation: record("k1"), variable: null}], total: 1, limit: 500, offset: 0, has_more: false}];
    }
    throw new Error(`unexpected ${path}`);
  });

  await host.refreshState(false);
  assert.equal(host.annotationAvailable, true);
  assert.equal(host.annotationBuildId, BUILD);
  assert.equal(host.annotationIndexDigest, DIGEST);
  assert.equal(host.index.digest, DIGEST);
  assert.equal(annotationCalls, 1);
  await host.annotationCache.loading;
  assert.equal(host.annotationSummary("k1").display_name, "左轮速度");
  assert.equal(host.currentValue("k1"), 12.5);
  assert.equal(host.changed.fires >= 1, true);

  // Periodic refresh must not re-fetch a loaded cache for the same context.
  await host.refreshState(false);
  assert.equal(annotationCalls, 1);

  // Old gateway without the annotations capability: existing data keeps
  // working, annotation cache is cleared, and no annotations HTTP is sent.
  healthReply = {service: "smartcar-debug", api_version: 1, mode: "host",
    mcu_handshake: "v2-direct", capabilities: ["workbench"]};
  await host.refreshState(false);
  assert.equal(host.annotationAvailable, false);
  assert.equal(host.annotationSummary("k1"), null);
  assert.equal(host.annotationTarget("k1"), null);
  assert.equal(host.annotationCache, null);
  assert.equal(annotationCalls, 1);
  assert.equal(host.index.digest, DIGEST);
  assert.equal(host.currentValue("k1"), 12.5);
});

test("a delayed annotation list cannot overwrite a newer save or restore a deleted annotation",async t=>{
  const index=makeIndex();
  const host=makeHost({index,snapshot:snapshotFor(index),health:{capabilities:["annotations"]}});
  let finish;
  const calls=[];
  host.annotations.request=async(route,options={})=>{
    calls.push([route,options.method]);
    if(route==="workspace")return host.snapshot;
    if(route.startsWith("annotations?"))return new Promise(resolve=>{finish=resolve;});
    if(options.method==="PUT")return record("k1",{display_name:"新名称",revision:9});
    if(options.method==="DELETE")return {deleted:true};
    throw new Error(route);
  };
  host.syncAnnotationState();
  const load=host.annotationCache.loading;
  await host.saveAnnotation(targetFor("k1"),{display_name:"新名称",expected_revision:8});
  await host.deleteAnnotation(targetFor("k2"),2);
  finish({items:[{annotation:record("k1",{revision:8})},{annotation:record("k2",{revision:2})}],has_more:false});
  await load;
  assert.equal(host.annotationSummary("k1").display_name,"新名称");
  assert.equal(host.annotationSummary("k2"),null);
  assert.equal(calls.filter(([,method])=>method==="PUT").length,1);
});

test("identical firmware on different vehicles isolates annotation caches, drafts and delayed responses",async()=>{
  const index=makeIndex(), first=snapshotFor(index), second=structuredClone(first);
  first.instance_id=second.instance_id="local-host";
  first.devices[0].source="remote";
  second.selected=second.devices[0].device_id="edge-B";
  second.devices[0].source="remote";
  const host=makeHost({index,snapshot:first,health:{capabilities:["annotations"]}});
  const panels=host.view.annotations=new AnnotationPanels(host,()=>{},()=>{});
  const target=targetFor(),owner=annotationOwner(host);
  let finishList,finishGet;
  host.annotations.request=async route=>{
    if (route.startsWith("annotations?")) return new Promise(resolve=>{finishList=resolve;});
    return new Promise(resolve=>{finishGet=resolve;});
  };
  host.syncAnnotationState();
  const pendingList=host.annotationCache.loading;
  const pendingGet=host.getAnnotation(target);
  const session={owner,key:panels.draftKey(target,"k1"),target,panel:{title:"A",webview:{postMessage(){}}}};
  await panels.annotationMessage(session,{action:"annotationDraft",draft:{expected:0,values:{display_name:"A 的草稿"}}});
  assert(panels.hasDraft(target,"k1"));
  host.adoptSnapshot(second);
  assert.equal(host.annotationSummary("k1"),null);
  assert.equal(panels.hasDraft(target,"k1"),false);
  assert.throws(()=>panels.annotationVariable(target,owner),/会话已切换/);
  host.annotations.request=async()=>({items:[{annotation:record("k1",{display_name:"B 的速度"})}],has_more:false});
  host.syncAnnotationState();
  await host.annotationCache.loading;
  finishList({items:[{annotation:record("k1",{display_name:"A 的速度"})}],has_more:false});
  finishGet(record("k1",{display_name:"过期的响应"}));
  assert.equal((await pendingList).stale,true);
  await assert.rejects(pendingGet,{status:409,code:"target_mismatch"});
  assert.equal(host.annotationSummary("k1").display_name,"B 的速度");
  host.adoptSnapshot(first);
  assert.equal(host.annotationSummary("k1"),null);
  assert(panels.hasDraft(target,"k1"));
  panels.dispose();
});

test("annotation writes reject a restarted Host or device session even when firmware and index are identical",async()=>{
  const index=makeIndex();
  const snapshot=snapshotFor(index);
  snapshot.instance_id="host-1";
  const host=makeHost({snapshot,index,health:{capabilities:["annotations"]}});
  host.annotationAvailable=true;
  const calls=[];
  for (const update of [s=>{s.instance_id="host-2";},s=>{s.devices[0].session_id="session-2";}]) {
    const changed=structuredClone(snapshot);update(changed);
    host.annotations.request=async(route,options={})=>{calls.push([route,options.method]);return changed;};
    await assert.rejects(host.saveAnnotation(targetFor(),{display_name:"人工结果",expected_revision:0}),
      {status:409,code:"target_mismatch"});
  }
  assert.equal(calls.length,2);
  assert(calls.every(([route])=>route==="workspace"));
});

test("all annotation reads, pages, revision and mutation requests pin the URL-encoded Host, device and session",async t=>{
  const old=global.fetch;
  t.after(()=>{global.fetch=old;});
  const index=makeIndex(), snapshot=snapshotFor(index), device=snapshot.devices[0];
  snapshot.instance_id="Host 实例/%";
  snapshot.selected=device.device_id="Edge 一/MCU";
  device.session_id="会话 a/b";
  const host=makeHost({snapshot,index,health:{capabilities:["annotations"]}});
  const seen=[];
  global.fetch=async(url,options={})=>{
    const route=url.split("/api/v1/")[1];
    const method=options.method||"GET";
    let data;
    if(route==="workspace") {
      assert.deepEqual(options.headers,{});
      data=snapshot;
    }else{
      assert.deepEqual(options.headers,{
        "X-SmartCar-Device":encodeURIComponent(device.device_id),
        "X-SmartCar-Session":encodeURIComponent(device.session_id),
        "X-SmartCar-Instance":encodeURIComponent(snapshot.instance_id),
        ...(options.body?{"Content-Type":"application/json"}:{}),
      });
      seen.push(method+" "+route);
      if(route.startsWith("annotations?")) {
        const first=route.endsWith("offset=0");
        data={items:[{annotation:record(first?"k1":"k2")}],has_more:first};
      }else if(route.endsWith("/revisions"))data={items:[]};
      else data=method==="DELETE"?{deleted:true}:record();
    }
    return {ok:true,status:200,json:async()=>structuredClone(data)};
  };
  host.syncAnnotationState();await host.annotationCache.loading;
  await host.getAnnotation(targetFor());
  await host.getAnnotationRevisions(targetFor());
  await host.saveAnnotation(targetFor(),{display_name:"变更",expected_revision:1});
  await host.restoreAnnotation(targetFor(),{revision:1,expected_revision:2});
  await host.deleteAnnotation(targetFor(),1);
  assert.equal(seen.length,7);
  assert.equal(seen.filter(x=>x.startsWith("GET annotations?")).length,2);
});
