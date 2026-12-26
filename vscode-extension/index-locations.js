"use strict";

// The Linux in-process Agent exports slot numbers. The numeric field in its
// portable index is a wire offset (4 * id), never a process pointer.
const LOGICAL_ARCH = "EM_SMARTCAR";
function registeredDevice(device, index) {
  return device?.transport === "local_socket" || device?.source_transport === "local_socket" ||
    (!!device?.active_index && index?.digest === device.active_index && index.arch === LOGICAL_ARCH);
}
function registeredVariable(row) {
  return row?.section === ".registered" || row?.registered === true;
}

function formatAddress(value) {
  if (typeof value !== "number" &&
      (typeof value !== "string" || !/^(?:0x[0-9a-f]+|[0-9]+)$/i.test(value.trim()))) return;
  const address = Number(value);
  if (!Number.isSafeInteger(address) || address < 0) {
    return undefined;
  }
  return `0x${address.toString(16).toUpperCase().padStart(8, "0")}`;
}

function locationLabel(variable) {
  if (!registeredVariable(variable)) return formatAddress(variable.address);
  const id = Number(variable.address) / 4;
  return Number.isInteger(id) && id >= 1 && id <= 65535 ? "注册槽位 #" + id : undefined;
}

function entriesForIndex(document, rows) {
  const registered = document?.arch === LOGICAL_ARCH;
  return rows.flatMap(row=>{
    if (!row || typeof row.name !== "string" || typeof row.file !== "string" ||
        !Number.isInteger(Number(row.line)) || Number(row.line) < 1) return [];
    const variable = {...row, read_only:row.read_only ?? (row.writable === false)};
    if (registered) variable.registered = true;
    return locationLabel(variable) ? [variable] : [];
  });
}

module.exports = {LOGICAL_ARCH, registeredDevice, registeredVariable, locationLabel, entriesForIndex};
