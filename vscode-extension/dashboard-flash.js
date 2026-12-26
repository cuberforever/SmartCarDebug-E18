"use strict";

const {registeredDevice} = require("./index-locations");

// GET /flash may take the device lock and read actual MCU parameter storage.
// Fetch only for expanded foreground views. Refreshing the ordinary workspace,
// changing a watch period or renewing LOG subscriptions must not touch Flash.
class DashboardFlash {
  constructor(host, request, bootList, notify) {
    Object.assign(this, {host, request, bootList, notify});
    this.views = new Set();
    this.state = {};
    this.epoch = 0;
    this.saved = new Map();
  }

  target() {
    const d = this.host.selected();
    if (!d?.online || !d.session_id || registeredDevice(d, this.host.index)) return;
    return JSON.stringify([this.host.snapshot?.instance_id, d.device_id, d.session_id,
      d.build_id, d.active_index, d.param_flash]);
  }

  expand(view, on) {
    if (on) this.views.add(view);
    else this.views.delete(view);
  }

  invalidate() {
    ++this.epoch;
    this.state = {};
    this.loaded = false;
  }

  observeSave(key, result) {
    if (!this.active || result?.flash !== "saved") return;
    const revision = result.request_id ?? result.version;
    if (revision != null && this.saved.get(key) === revision) return;
    this.saved.set(key, revision);
    this.invalidate();
  }

  sync(foreground) {
    const visible = foreground && [...this.views].some(view => view.visible);
    const target = visible ? this.target() : undefined;
    if (this.active !== target) {
      this.active = target;
      this.saved.clear();
      this.invalidate();
    }
    if (!target) return;
    for (const [key, result] of Object.entries(this.host.selected().writes || {})) {
      if (result?.request_id != null || result?.version != null) this.observeSave(key, result);
    }
    if (this.loaded || this.pending || this.verifying) return this.pending;
    const epoch = this.epoch;
    const publish = state => {
      if (epoch !== this.epoch || this.target() !== target) return;
      this.state = state;
      this.loaded = true;
    };
    this.pending = this.read(this.host.selected())
      .then(publish, error => publish({flashError: error.message || "Flash 读取失败"}))
      .finally(() => {
        this.pending = undefined;
        // A new device may have become visible while the last query was in flight.
        this.notify();
      });
    return this.pending;
  }

  async read(d) {
    const ledger = await this.request("flash?" + new URLSearchParams({device_id: d.device_id}));
    if (!Array.isArray(ledger?.records) || ledger.device_id !== d.device_id ||
        (d.build_id && ledger.build_id !== d.build_id)) throw new Error("Flash 记录与当前设备或固件不匹配");
    return {ledger, bootList: this.bootList(ledger, d)};
  }

  // Removal always needs an independent readback, even after losing focus.
  // Drain any earlier query and reuse the verified response for the display.
  async verifyRemoval(target) {
    this.verifying = true;
    this.invalidate();
    try {
      await this.pending;
      if (!target || this.target() !== target) throw new Error("设备或会话已切换");
      const state = await this.read(this.host.selected());
      if (this.target() !== target) throw new Error("设备或会话已切换");
      if (this.active === target) {
        this.state = state;
        this.loaded = true;
      }
      return state.bootList;
    } finally {
      this.verifying = false;
      this.notify();
    }
  }
}

module.exports = {DashboardFlash};
