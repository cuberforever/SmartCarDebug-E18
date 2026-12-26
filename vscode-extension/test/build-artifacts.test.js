"use strict";

const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs/promises");
const path = require("node:path");
const os = require("node:os");
const {createHash} = require("node:crypto");
const {
  isArtifact, isLog, ignored, key, signature, artifactsForLog, readArtifact, isProjectArtifact,
} = require("../build-artifacts");

const hash = bytes => createHash("sha256").update(bytes).digest("hex");
const retry = e => e.retryable === true && /[\u4e00-\u9fff]/.test(e.message);

function executable(bits = 32, little = true) {
  const bytes = Buffer.alloc(bits === 32 ? 52 : 64);
  bytes.set([0x7f, 69, 76, 70, bits === 32 ? 1 : 2, little ? 1 : 2, 1]);
  const put = little ? bytes.writeUInt16LE.bind(bytes) : bytes.writeUInt16BE.bind(bytes);
  put(2, 16);
  put(bits === 32 ? 40 : 62, 18);
  put(bytes.length, bits === 32 ? 40 : 52);
  return bytes;
}

async function workspace(t) {
  const folder = await fs.mkdtemp(path.join(os.tmpdir(), "smartcar-build-"));
  t.after(() => fs.rm(folder, {recursive:true, force:true}));
  const root = path.join(folder, "嵌套 工程");
  await fs.mkdir(root);
  async function write(rel, bytes = executable()) {
    const file = path.join(root, rel);
    await fs.mkdir(path.dirname(file), {recursive:true});
    await fs.writeFile(file, bytes);
    return file;
  }
  return {root, folder, write};
}

test("extension matching excludes temporary files, archives and workspace escapes", () => {
  assert(isArtifact("Target.AXF") && isArtifact("Device.ElF"));
  assert(!isArtifact("out/target.axf.map") && !isArtifact("app.hex") && !isArtifact(".elf"));
  assert(isLog("out/demo-LOG-index.JSON") && !isLog("demo-log-index.json.120.tmp"));
  const root = path.resolve("repo");
  for (const file of ["../repo2/out/p.axf", "_local/sample.axf", "foo/dist/firmware.elf",
                       "a/node_modules/demo.axf", ".git/demo.axf", "nested/.venv/lib.elf"]) {
    assert(ignored(root, path.resolve(root, file)), file);
  }
  for (const file of ["E18/out/E18/test/E18.axf", "MDK/Objects/test.elf", "project/build/app.elf"]) {
    assert(!ignored(root, file), file);
    assert.equal(key(path.resolve(root, file)), key(path.join(root, "sub", "..", file)));
  }
  assert.equal(key("MAIN.elf") === key("main.elf"), process.platform === "win32");
});

test("nested CMSIS and Keil projects are detected independently, including uppercase outputs", async t => {
  const {root, write} = await workspace(t);
  await write("car/E18/E18.csolution.yml", "solution:\n");
  await write("car/E18/mdk/board.uvprojx", "<Project/>");
  await write("v4/legacy.uvproj", "<Project/>");
  await write("cmsis/stm.cproject.yml", "project:\n");
  for (const file of ["car/E18/out/E18/debug/E18.axf", "car/E18/mdk/Objects/board.AXF",
                       "v4/build/legacy.elf", "cmsis/out/empty.ElF"]) {
    assert(await isProjectArtifact(root, await write(file)), file);
  }
  assert(!await isProjectArtifact(root, await write("unrelated/build/main.elf")));
  assert(!await isProjectArtifact(root, await write("car/E18/out/E18.axf.map")));
  assert(!await isProjectArtifact(root, await write("car/E18/_local/temp.axf")));
  const directory = path.join(root, "car/E18/out/looks-like.axf");
  await fs.mkdir(directory);
  assert(!await isProjectArtifact(root, directory));
});

test("a LOG update finds only matching adjacent ELF/AXF files when no linker event occurs", async t => {
  const {root, write} = await workspace(t);
  const axf = await write("out/car.v1.AXF");
  const elf = await write("out/car.v1.elf");
  await write("out/car.v1.elf.tmp");
  await write("out/car.axf");
  await write("out/sub/car.v1.axf");
  const log = await write("out/car.v1-log-index.json", "{}");
  assert.deepEqual(await artifactsForLog(log), [axf, elf].sort());
  assert.deepEqual(await artifactsForLog(log + ".123.tmp"), []);
  assert.deepEqual(await artifactsForLog(path.join(root, "removed", "car-log-index.json")), []);
});

test("E18 GenerateLogIndex blocks incomplete, malformed and stale catalogs until a matching build arrives", async t => {
  const {root, write} = await workspace(t);
  const output = "out/E18/e18_freertos_debug/";
  await write("E18/E18.csolution.yml", [
    "solution:", "  executes:", "  - execute: GenerateBuildId", "  - execute: GenerateLogIndex",
    "    always:", "    input:", "    - $elf(E18+e18_freertos_debug)$", "    output:",
    "    - $SolutionDir()$/" + output + "E18-log-index.json",
  ].join("\r\n"));
  const bytes = executable();
  const file = await write("E18/" + output + "E18.axf", bytes);
  const log = path.join(path.dirname(file), "E18-log-index.json");
  const before = await signature(file);
  await assert.rejects(readArtifact(root, file), retry);
  for (const data of ["", "{", "null", "{}", JSON.stringify({artifact_sha256:"f".repeat(64)})]) {
    await fs.writeFile(log, data);
    await assert.rejects(readArtifact(root, file), retry);
  }
  await fs.writeFile(log, "\ufeff" + JSON.stringify({artifact_sha256:hash(bytes)}));
  assert.deepEqual(await readArtifact(root, file), {file, bytes, hash:hash(bytes), signature:before});
  assert.equal(await signature(file), before);
  await fs.writeFile(file, executable(64));
  await assert.rejects(readArtifact(root, file), retry);
});

test("an expanded index only gates its own output, not a parallel uVision or second CMSIS build", async t => {
  const {root, write} = await workspace(t);
  await write("E18/E18.cbuild-idx.yml", [
    "build-idx:", "  executes:", "    - execute: GenerateLogIndex", "      output:",
    '        - "out/app debug/E18-log-index.json" # post-link',
  ].join("\n"));
  const required = await write("E18/out/app debug/E18.axf");
  await assert.rejects(readArtifact(root, required), retry);
  await write("E18/mdk/keil.uvprojx", "<Project/>");
  for (const rel of ["E18/mdk/Objects/rt1064.axf", "E18/out/other/E18.axf"]) {
    const file = await write(rel, executable(64, false));
    assert.equal((await readArtifact(root, file)).hash, hash(executable(64, false)));
  }
});

test("broken, oversized, partial and non-executable images are rejected before upload", async t => {
  const {root, write} = await workspace(t);
  const file = path.join(root, "build/main.elf");
  assert.equal(await signature(file), "");
  await assert.rejects(readArtifact(root, file), retry);
  for (const image of [Buffer.alloc(0), Buffer.alloc(64), executable().subarray(0, 34)]) {
    await write("build/main.elf", image);
    await assert.rejects(readArtifact(root, file), retry);
  }
  const obj = executable();
  obj.writeUInt16LE(1, 16);
  await fs.writeFile(file, obj);
  await assert.rejects(readArtifact(root, file), /已链接/);
  await fs.truncate(file, 32 * 1024 * 1024 + 1);
  await assert.rejects(readArtifact(root, file), e => !e.retryable && /32 MiB/.test(e.message));
  await assert.rejects(readArtifact(root, await write("dist/old.axf")), /工作区/);
  await assert.rejects(readArtifact(root, await write("not-firmware.bin")), /工作区/);
});

test("read detects a linker write between stat and the first read", async t => {
  const {root, write} = await workspace(t);
  const file = await write("main.axf");
  const open = fs.open;
  t.mock.method(fs, "open", async (...args) => {
    const handle = await open(...args);
    await fs.appendFile(file, "linker");
    return handle;
  });
  await assert.rejects(readArtifact(root, file), retry);
});

test("a complete ELF header does not imply that the section table is on disk yet", async t => {
  const {root, write} = await workspace(t);
  for (const bits of [32, 64]) for (const little of [true, false]) {
    const bytes = executable(bits, little);
    const header = new DataView(bytes.buffer, bytes.byteOffset, bytes.length);
    const sectionSize = bits === 32 ? 40 : 64;
    if (bits === 32) header.setUint32(32, bytes.length, little);
    else header.setBigUint64(40, BigInt(bytes.length), little);
    header.setUint16(bytes.length - 6, sectionSize, little);
    header.setUint16(bytes.length - 4, 1, little);
    const file = await write("out/build.elf", bytes);
    await assert.rejects(readArtifact(root, file), retry);
    await fs.appendFile(file, Buffer.alloc(sectionSize));
    assert.equal((await readArtifact(root, file)).bytes.length, bytes.length + sectionSize);
  }
});

test("a real E18 solution keeps the post-link check when opened below a workspace root", async t => {
  const {root, write} = await workspace(t);
  const source = path.resolve(__dirname, "../../E18/E18.csolution.yml");
  const solution = await fs.readFile(source, "utf8");
  await write("car/E18/E18.csolution.yml", solution);
  const bytes = executable();
  const file = await write("car/E18/out/E18/e18_freertos_debug/E18.axf", bytes);
  await assert.rejects(readArtifact(root, file), retry);
  const log = path.join(path.dirname(file), "E18-log-index.json");
  await fs.writeFile(log, JSON.stringify({artifact_sha256:hash(bytes)}));
  assert.equal((await readArtifact(root, file)).hash, hash(bytes));
});

test("workspace boundaries also apply to symlinks and directory junctions", async t => {
  const {root, folder, write} = await workspace(t);
  const outside = path.join(folder, "other");
  await fs.mkdir(outside);
  await fs.writeFile(path.join(outside, "app.axf"), executable());
  await write("board.uvprojx", "<Project/>");
  const link = path.join(root, "out");
  await fs.symlink(outside, link, process.platform === "win32" ? "junction" : "dir");
  const file = path.join(link, "app.axf");
  assert(!await isProjectArtifact(root, file));
  await assert.rejects(readArtifact(root, file), /工作区/);
});
