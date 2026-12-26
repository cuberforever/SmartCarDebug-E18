"use strict";

const fs = require("node:fs/promises");
const path = require("node:path");
const {createHash} = require("node:crypto");

const MIB = 1024 * 1024;
const SKIP = /^(?:_local|dist|node_modules|\.git|\.hg|\.svn|\.venv|__pycache__|\.cache)$/i;
const PROJECT = /\.(?:uvprojx?|(?:csolution|cproject|cbuild(?:-idx|-run)?)\.ya?ml)$/i;
const SOLUTION = /\.(?:csolution|cbuild-idx)\.ya?ml$/i;
const LOG = /-log-index\.json$/i;
const missing = error => error.code === "ENOENT" || error.code === "ENOTDIR";

function isArtifact(file) {
  return typeof file === "string" && /^\.(axf|elf)$/i.test(path.extname(file));
}

function isLog(file) {
  return typeof file === "string" && LOG.test(file) && path.basename(file).length > "-log-index.json".length;
}

function key(file) {
  const absolute = path.resolve(file);
  return process.platform === "win32" ? absolute.toLowerCase() : absolute;
}

function ignored(root, file) {
  if (!root || !file) return true;
  const rel = path.relative(root, path.resolve(root, file));
  return path.isAbsolute(rel) || rel.split(/[\\/]/).some(part => part === ".." || SKIP.test(part));
}

function failure(message, retryable = false) {
  return Object.assign(new Error(message), {retryable});
}

function stamp(stat) {
  return [stat.dev, stat.ino, stat.size, stat.mtimeNs, stat.ctimeNs].map(n => n.toString(36)).join(".");
}

async function signature(file) {
  try {
    const stat = await fs.stat(file, {bigint:true});
    return stat.isFile() ? stamp(stat) : "";
  } catch (error) {
    if (missing(error)) return "";
    throw error;
  }
}

async function artifactsForLog(logFile) {
  if (!isLog(logFile)) return [];
  const dir = path.dirname(path.resolve(logFile));
  const stem = key(logFile.replace(LOG, ""));
  try {
    const entries = await fs.readdir(dir, {withFileTypes:true});
    return entries.filter(e => e.isFile() && isArtifact(e.name) &&
      key(path.join(dir, path.parse(e.name).name)) === stem)
      .map(e => path.join(dir, e.name)).sort();
  } catch (error) {
    if (missing(error)) return [];
    throw error;
  }
}

// Check both spellings. A junction under out/ must not expose an external build.
async function checkedLocation(root, file) {
  if (!isArtifact(file) || ignored(root, file)) throw failure("请选择工作区内的 AXF 或 ELF 编译产物。");
  const [base, target] = await Promise.all([fs.realpath(root), fs.realpath(path.resolve(root, file))]);
  if (ignored(base, target) || !isArtifact(target)) throw failure("编译产物指向工作区外或已排除的目录。");
  return {base, target};
}

async function* projectFolders(base, target) {
  for (let dir = path.dirname(target); ; dir = path.dirname(dir)) {
    const entries = await fs.readdir(dir, {withFileTypes:true});
    const files = entries.filter(e => e.isFile() && PROJECT.test(e.name)).map(e => e.name);
    if (files.length) yield {dir, files};
    if (key(dir) === key(base) || path.dirname(dir) === dir) break;
  }
}

async function isProjectArtifact(root, file) {
  try {
    const {base, target} = await checkedLocation(root, file);
    if (!await signature(target)) return false;
    for await (const _ of projectFolders(base, target)) return true;
    return false;
  } catch {
    return false;
  }
}

// Read no more than the initial size even if a linker is still writing the file.
async function snapshot(file, limit, label) {
  const stat = await fs.stat(file, {bigint:true});
  if (!stat.isFile()) throw failure(label + "必须是普通文件。");
  if (stat.size > BigInt(limit)) throw failure(label + "超过 " + limit / MIB + " MiB 的大小限制。");
  if (!stat.size) throw failure(label + "还未写完，请等待编译完成。", true);
  const bytes = Buffer.alloc(Number(stat.size));
  const handle = await fs.open(file, "r");
  try {
    const {bytesRead} = await handle.read(bytes, 0, bytes.length, 0);
    const id = stamp(stat);
    if (bytesRead !== bytes.length || stamp(await handle.stat({bigint:true})) !== id || await signature(file) !== id) {
      throw failure(label + "正在更新，请等待编译完成。", true);
    }
    return {bytes, signature:id};
  } finally {
    await handle.close();
  }
}

// CMSIS declares the post-link step in the solution and also expands it into
// cbuild-idx. Match only its declared outputs, never another target's catalog.
function generatesCatalog(source, dir, logFile) {
  const steps = source.split(/^[ \t]*-[ \t]+execute:[ \t]*/m).slice(1);
  for (const step of steps) {
    if (!/^["']?GenerateLogIndex["']?(?:\s|$)/.test(step)) continue;
    const outputs = [...step.matchAll(/^[ \t]*-[ \t]+["']?([^#"'\r\n]+-log-index\.json)["']?[ \t]*(?:#.*)?$/gim)];
    if (!outputs.length || outputs.some(([, name]) => {
      const relative = name.replace(/^\$SolutionDir\(\)\$[\\/]/i, "").replaceAll("\\", "/");
      return key(path.resolve(dir, relative)) === key(logFile);
    })) return true;
  }
  return false;
}

async function needsCatalog(base, file, logFile) {
  for await (const {dir, files} of projectFolders(base, file)) {
    const solutions = files.filter(name => SOLUTION.test(name));
    for (const name of solutions) {
      const {bytes} = await snapshot(path.join(dir, name), MIB, "CMSIS 构建配置");
      if (generatesCatalog(bytes.toString("utf8"), dir, logFile)) return true;
    }
    if (solutions.length || files.some(name => /\.uvprojx?$/i.test(name))) break;
  }
  return false;
}

function checkElf(bytes) {
  const size = bytes[4] === 1 ? 52 : bytes[4] === 2 ? 64 : 0;
  if (bytes.length < 16 || bytes.readUInt32BE(0) !== 0x7f454c46 || !size ||
      bytes.length < size || ![1, 2].includes(bytes[5]) || bytes[6] !== 1) {
    throw failure("ELF 文件头无效或尚未写完，请检查编译结果。", true);
  }
  const header = new DataView(bytes.buffer, bytes.byteOffset, bytes.byteLength);
  const le = bytes[5] === 1;
  if (header.getUint16(16, le) !== 2) throw failure("请选择已链接的 ELF 或 AXF 可执行文件。");
  // The ELF header may already be visible while the section table at the
  // end of the image is still being written. The gateway validates DWARF.
  const offset = size === 52 ? header.getUint32(32, le) : Number(header.getBigUint64(40, le));
  const entries = header.getUint16(size - 4, le);
  const entrySize = header.getUint16(size - 6, le);
  if (offset + entries * entrySize > bytes.length) {
    throw failure("ELF 节表尚未写完，请等待链接完成。", true);
  }
}

async function checkCatalog(base, file, hash) {
  const log = path.join(path.dirname(file), path.parse(file).name + "-log-index.json");
  if (!await needsCatalog(base, file, log)) return;
  let catalog;
  try {
    const target = await fs.realpath(log);
    if (key(target) !== key(log)) throw failure("LOG 索引不能指向其他文件。");
    const {bytes} = await snapshot(target, MIB, "LOG 索引");
    catalog = JSON.parse(bytes.toString("utf8").replace(/^\uFEFF/, ""));
  } catch (error) {
    if (missing(error) || error instanceof SyntaxError) {
      throw failure("请等待 GenerateLogIndex 生成完整的 LOG 索引，再导入固件。", true);
    }
    throw error;
  }
  if (catalog?.artifact_sha256 !== hash) {
    throw failure("LOG 索引与编译产物的 SHA-256 不一致，请等待编译成功后重试。", true);
  }
}

async function readArtifact(root, file) {
  try {
    const {base, target} = await checkedLocation(root, file);
    const data = await snapshot(target, 32 * MIB, "编译产物");
    checkElf(data.bytes);
    const hash = createHash("sha256").update(data.bytes).digest("hex");
    await checkCatalog(base, target, hash);
    if (await signature(path.resolve(root, file)) !== data.signature) {
      throw failure("导入前编译产物发生变化，请等待编译完成。", true);
    }
    return {file:path.resolve(root, file), hash, ...data};
  } catch (error) {
    if (error.retryable !== undefined) throw error;
    if (missing(error)) throw failure("编译产物不存在，请先完成编译。", true);
    const busy = ["EBUSY", "ETXTBSY", "EACCES", "EPERM"].includes(error.code);
    throw failure(busy ? "编译产物被占用或没有读取权限。" : "无法读取编译产物，请检查文件路径和权限。", busy);
  }
}

module.exports = {
  isArtifact, isLog, ignored, key, signature, artifactsForLog, readArtifact, isProjectArtifact,
};
