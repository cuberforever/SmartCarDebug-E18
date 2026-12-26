const fs = require("node:fs");
const path = require("node:path");
const vscode = require("vscode");

let variables = [];
let loadedDigest;
let readSequence = 0;
let variablesByFile = new Map();
let codeLensChanged;
let statusBar;
let gatewayWatch;

const {sourcePath: normalizedPath, matchesSource} = require("./source-paths");

function entriesForFile(filePath, byFile = variablesByFile) {
  let key = normalizedPath(filePath);
  while (key) {
    const entries = byFile.get(key);
    if (entries) return entries;
    const slash = key.indexOf("/");
    if (slash === -1) break;
    key = key.slice(slash + 1);
  }
  return [];
}

const {LOGICAL_ARCH, registeredVariable, locationLabel, entriesForIndex} = require("./index-locations");

// -- variable annotations (VS Code data/command layer) ----------------------
// Everything below reads the annotation cache synchronously from GatewayWatch
// (annotationSummary/currentValue never issue HTTP).  Writes and refreshes
// stay in gateway-watch.js; hover never adds a Watch subscription.

function annotationLabel(annotation) {
  if (!annotation || typeof annotation !== "object") return "";
  const parts = [];
  if (typeof annotation.display_name === "string" && annotation.display_name.trim()) {
    parts.push(annotation.display_name.trim());
  }
  if (typeof annotation.unit === "string" && annotation.unit.trim()) {
    parts.push(annotation.unit.trim());
  }
  if (!parts.length && Array.isArray(annotation.tags)) {
    const tags = annotation.tags
      .filter((tag) => typeof tag === "string" && tag.trim())
      .map((tag) => `#${tag.trim()}`);
    if (tags.length) parts.push(...tags);
  }
  return parts.join(" · ") || "已标注";
}

function escapeMarkdown(value) {
  return String(value)
    .replace(/[\\`*_{}\[\]()#+\-!|<>]/g, "\\$&")
    .replace(/\r\n?/g, "\n")
    .replace(/\n/g, "  \n");
}

function annotationSummaryFor(variable) {
  if (!gatewayWatch || typeof gatewayWatch.annotationSummary !== "function" || !variable?.key) return null;
  if (loadedDigest && gatewayWatch.index?.digest !== loadedDigest) return null;
  return gatewayWatch.annotationSummary(variable.key) || null;
}

function annotationTargetFor(variable) {
  if (!gatewayWatch || gatewayWatch.annotationAvailable !== true ||
      typeof gatewayWatch.annotationTarget !== "function" || !variable?.key) return null;
  if (loadedDigest && gatewayWatch.index?.digest !== loadedDigest) return null;
  return gatewayWatch.annotationTarget(variable.key) || null;
}

function sourceNameAt(document, line, character) {
  const token = /[A-Za-z_$][\w$]*(?:[ \t]*(?:\.[ \t]*[A-Za-z_$][\w$]*|\[[ \t]*\d+[ \t]*\]))*/g;
  const sourceLine = document.lineAt(line).text;
  const match = Array.from(sourceLine.matchAll(token)).find((item) =>
    item.index <= character && character <= item.index + item[0].length);
  return match?.[0]?.replace(/[ \t]/g, "");
}

function hoverVariablesAt(document, position) {
  const name = sourceNameAt(document, position.line, position.character);
  if (!name) return [];
  const fileVariables = entriesForFile(document.fileName);
  const exact = fileVariables.filter((variable) => variable.name === name &&
    findDeclarationLine(document, variable) === position.line);
  if (exact.length) return exact;
  return fileVariables.filter((variable) => variable.name === name ||
    variable.name.startsWith(`${name}.`) || variable.name.startsWith(`${name}[`));
}

// Hover: annotated variables only; cached annotations and current sample
// values are read locally.  No HTTP, no subscription change, and all text
// from annotations is escaped before it becomes Markdown.
function createHover(document, position) {
  if (!gatewayWatch || gatewayWatch.annotationAvailable !== true ||
      typeof gatewayWatch.annotationSummary !== "function") return undefined;
  const variable = hoverVariablesAt(document, position).find((item) => annotationSummaryFor(item));
  if (!variable) return undefined;
  const annotation = annotationSummaryFor(variable);
  if (!annotation) return undefined;
  if (typeof vscode.MarkdownString !== "function" || typeof vscode.Hover !== "function") return undefined;

  const lines = [];
  const title = `**${escapeMarkdown(annotation.display_name || variable.name)}**`;
  lines.push(annotation.display_name && annotation.display_name !== variable.name
    ? `${title} · 原始符号 \`${escapeMarkdown(variable.name)}\``
    : title);
  if (typeof annotation.description === "string" && annotation.description.trim()) {
    lines.push(escapeMarkdown(annotation.description.trim()));
  }
  if (typeof annotation.unit === "string" && annotation.unit.trim()) {
    lines.push(`单位：${escapeMarkdown(annotation.unit.trim())}`);
  }
  const range = annotation.range && typeof annotation.range === "object" ? annotation.range : null;
  const minimum = range && Number.isFinite(range.min) ? range.min : null;
  const maximum = range && Number.isFinite(range.max) ? range.max : null;
  if (minimum !== null || maximum !== null) {
    const bounds = [];
    if (minimum !== null) bounds.push(`最小 ${minimum}`);
    if (maximum !== null) bounds.push(`最大 ${maximum}`);
    lines.push(`参考范围：${escapeMarkdown(bounds.join("，"))}（仅显示/期望参考）`);
  }
  const tags = Array.isArray(annotation.tags)
    ? annotation.tags.filter((tag) => typeof tag === "string" && tag.trim()) : [];
  if (tags.length) lines.push(`标签：${tags.map((tag) => `#${escapeMarkdown(tag.trim())}`).join(" ")}`);
  const enums = annotation.enum_labels && typeof annotation.enum_labels === "object" &&
    !Array.isArray(annotation.enum_labels) ? Object.entries(annotation.enum_labels)
    .filter(([, label]) => typeof label === "string" && label) : [];
  if (enums.length) {
    lines.push(`枚举含义：${enums.map(([key, label]) =>
      `${escapeMarkdown(key)} → ${escapeMarkdown(label)}`).join("；")}`);
  }
  const value = typeof gatewayWatch.currentValue === "function" ? gatewayWatch.currentValue(variable.key) : undefined;
  if (value !== undefined) lines.push(`当前值：${escapeMarkdown(String(value))}`);

  const markdown = new vscode.MarkdownString(lines.join("\n\n"));
  const hoverRange = typeof vscode.Range === "function"
    ? new vscode.Range(position.line, 0, position.line, 0) : undefined;
  return new vscode.Hover(markdown, hoverRange);
}

function variableScopeLabel(variable) {
  if (registeredVariable(variable)) return "车控程序注册";
  return variable.scope === "global" ? "文件作用域" : "函数作用域固定地址";
}

function findDeclarationLine(document, variable) {
  const firstLine = Math.max(0, Number(variable.line) - 1);
  const lastLine = Math.min(document.lineCount, firstLine + 8);
  const escapedName = variable.name.split(/[.\[]/)[0].replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
  const namePattern = new RegExp(`(^|[^A-Za-z0-9_$])${escapedName}($|[^A-Za-z0-9_$])`);
  for (let line = firstLine; line < lastLine; line += 1) {
    if (namePattern.test(document.lineAt(line).text)) {
      return line;
    }
  }
  return firstLine;
}

function indexByFile(entries) {
  const byFile = new Map();
  for (const variable of entries) {
    const key = normalizedPath(variable.file);
    const fileVariables = byFile.get(key) ?? [];
    fileVariables.push(variable);
    byFile.set(key, fileVariables);
  }
  return byFile;
}

async function loadIndexFrom(indexPath, context, showNotice = true) {
  const sequence = ++readSequence;
  let parsed;
  try {
    parsed = JSON.parse((await fs.promises.readFile(indexPath, "utf8")).replace(/^\uFEFF/, ""));
  } catch (error) {
    vscode.window.showErrorMessage(`无法读取 ELF 地址索引。${error.message}`);
    return false;
  }

  const entries = Array.isArray(parsed)
    ? parsed
    : parsed && Array.isArray(parsed.variables)
      ? parsed.variables
      : undefined;
  if (!Array.isArray(entries)) {
    vscode.window.showErrorMessage("索引格式不正确，顶层应为变量数组。");
    return false;
  }

  if (sequence !== readSequence) return false;
  loadedDigest = parsed?.digest;
  variables = entriesForIndex(parsed,entries);
  variablesByFile = indexByFile(variables);
  await context.workspaceState.update("elfAddress.indexPath", indexPath);
  if (sequence !== readSequence) return false;
  const registered = parsed?.arch === LOGICAL_ARCH;
  statusBar.text = (registered ? "注册变量 " : "ELF ") + variables.length;
  const artifactName = registered ? "Linux 车控程序" : parsed?.display_file || (parsed && typeof parsed.artifact === "string"
    ? path.basename(parsed.artifact)
    : path.basename(indexPath));
  const sha = parsed?.artifact_sha256 ?? (parsed?.digest ? parsed.artifact : undefined);
  const artifactHash = typeof sha === "string" ? sha.slice(0, 12) : "";
  statusBar.tooltip = `索引 ${path.basename(indexPath)}\n来源 ${artifactName}\nSHA-256 ${artifactHash}\n点击重新选择索引。`;
  codeLensChanged.fire();

  if (showNotice) {
    vscode.window.showInformationMessage(
      `已加载 ${variables.length} 个${registered ? "注册变量" : " ELF 地址项"}，来源 ${artifactName}。`,
    );
  }
  return true;
}

async function cacheGatewayIndex(index, context, artifactPath, {quiet = false} = {}) {
  if (!/^[a-f0-9]{64}$/.test(index.digest)) throw new Error("网关索引标识无效。");
  const directory = path.join(context.globalStorageUri.fsPath, "elf-address-index");
  const indexPath = path.join(directory, `${index.digest}.json`);
  if (!artifactPath && loadedDigest === index.digest && variables.length) return;
  await fs.promises.mkdir(directory, { recursive: true });
  if (artifactPath || !fs.existsSync(indexPath)) {
    await fs.promises.writeFile(indexPath, JSON.stringify({...index, display_file: artifactPath && path.basename(artifactPath)}));
  }
  await loadIndexFrom(indexPath, context, !!artifactPath && !quiet);
}

async function chooseInput(context, offline = false) {
  const selected = await vscode.window.showOpenDialog({
    canSelectMany: false,
    openLabel: offline ? "离线查看，不导入网关" : "选择 ELF、AXF 或地址索引",
    filters: {
      "ELF/AXF": ["axf", "elf"],
      "地址索引": ["json"],
    },
  });
  if (!selected?.length) {
    return;
  }

  const inputPath = selected[0].fsPath;
  if (path.extname(inputPath).toLowerCase() === ".json") {
    await loadIndexFrom(inputPath, context);
    return;
  }

  try {
    if (offline) await gatewayWatch.inspectArtifact(inputPath);
    else await gatewayWatch.importArtifact(inputPath);
  } catch (error) {
    vscode.window.showErrorMessage((offline ? "本机解析失败。" : "ELF 导入失败。") + error.message);
  }
}

function createCodeLens(document) {
  const byLine = new Map();
  const declarationLines = new Map();
  for (const variable of entriesForFile(document.fileName)) {
    if (Number(variable.line) > document.lineCount) continue;
    const root = variable.name.split(/[.\[]/, 1)[0];
    const key = `${variable.line}:${root}`;
    if (!declarationLines.has(key)) declarationLines.set(key, findDeclarationLine(document, variable));
    const line = declarationLines.get(key);
    if (!byLine.has(line)) byLine.set(line, []);
    byLine.get(line).push(variable);
  }
  const matchesActive = !loadedDigest || loadedDigest === gatewayWatch?.index?.digest;
  const watched = new Set(matchesActive ? gatewayWatch?.rows().filter(v => v.temporary != null).map(v => v.key) : []);
  const lenses = [];
  for (const [line, entries] of byLine) {
    const single = entries.length === 1 ? entries[0] : null;
    const range = new vscode.Range(line, 0, line, 0);
    const annotation = single ? annotationSummaryFor(single) : null;
    const target = single ? annotationTargetFor(single) : null;
    const annotated = Boolean(annotation && target);
    const label = annotated ? annotationLabel(annotation) : "";
    const title = single
      ? [locationLabel(single), label, label && annotation.display_name === single.name ? "" : single.name].filter(Boolean).join("  ")
      : `查看 ${entries.length} 个${entries.every(registeredVariable) ? "注册变量" : "地址"}…`;
    lenses.push(new vscode.CodeLens(range, {
      title: `$(symbol-field) ${title}`,
      tooltip: entries.every(registeredVariable) ? "查看程序注册的槽位或添加到监听" : "查看 ELF 地址、复制或添加到监听",
      command: "elfAddress.openDeclaration",
      arguments: [entries],
    }));
    const usable = entries.filter(v => v.readable ?? (v.fully_resolved && [1,2,4].includes(Number(v.size))));
    if (usable.length && matchesActive) {
      const n = usable.filter(v => watched.has(v.key)).length;
      lenses.push(new vscode.CodeLens(range, {
        title: usable.length > 1 ? (n ? "✓ 手动监看 " + n + " 项 · 选成员" : "＋ 手动监看成员") : n ? "✓ 手动监看中" : "＋ 手动监看",
        tooltip: "点击添加或取消手动监看，不改变方案和分组",
        command: "elfAddress.watchDeclaration", arguments:[usable],
      }));
    }
    if (matchesActive && target && !annotation && gatewayWatch?.annotationAI?.available &&
        gatewayWatch.annotationCache?.loaded && !gatewayWatch.annotationError && vscode.workspace.isTrusted) {
      lenses.push(new vscode.CodeLens(range, {
        title: "$(sparkle) AI 标注",
        tooltip: "确认模型和发送内容后，为此变量补全标注",
        command: "rt1064Agent.gateway.generateAnnotation", arguments: [target],
      }));
    }
  }
  const file = normalizedPath(document.fileName);
  const logs = gatewayWatch?.view.log;
  for (const site of logs?.sites || []) {
    const name = normalizedPath(site.source);
    const line = site.line - 1;
    if (!matchesSource(file, name) || line < 0 || line >= document.lineCount ||
        !/\bLOG\s*\(/.test(document.lineAt(line).text)) continue;
    const on = logs.temporary.includes(site.id);
    lenses.push(new vscode.CodeLens(new vscode.Range(line,0,line,0), {
      title:on ? "✓ 已订阅 LOG" : "＋ 订阅 LOG",
      tooltip:on ? "点击取消该 LOG 调用点的监听" : "点击手动监听该 LOG 调用点",
      command:"rt1064Agent.gateway.quickLog", arguments:[site.source,site.line],
    }));
  }
  return lenses;
}

async function openDeclaration(entries) {
  const variable = entries.length === 1 ? entries[0] : (await vscode.window.showQuickPick(
    entries.map((item) => ({label: item.name, description: locationLabel(item), variable: item})),
    {placeHolder: "搜索数组元素或结构体成员", matchOnDescription: true},
  ))?.variable;
  if (!variable) return;

  const address = locationLabel(variable);
  const readable = variable.readable ?? (variable.fully_resolved && [1, 2, 4].includes(Number(variable.size)));
  if (registeredVariable(variable)) {
    const actions = readable && (!loadedDigest || gatewayWatch?.index?.digest === loadedDigest) ? ["添加到临时监听", "复制变量名"] : ["复制变量名"];
    const action = await vscode.window.showQuickPick(actions,{placeHolder: variable.name + " · " + address});
    if (action === "复制变量名") return vscode.env.clipboard.writeText(variable.name);
    if (action === "添加到临时监听") return watchVariable(variable);
    return;
  }
  if (!readable || (loadedDigest && loadedDigest !== gatewayWatch?.index?.digest)) return copyAddress(address, variable.name);
  const action = await vscode.window.showQuickPick(["添加到网关 Watch", "复制地址"], {
    placeHolder: `${variable.name}  ${address}`,
  });
  if (action === "复制地址") return copyAddress(address, variable.name);
  if (action === "添加到网关 Watch") return watchVariable(variable);
}

async function copyAddress(address, name) {
  if (!address) {
    return;
  }
  await vscode.env.clipboard.writeText(address);
  vscode.window.setStatusBarMessage(`${name}: ${address} 已复制`, 3000);
}

function sourceNameAtCursor(editor) {
  const token = /[A-Za-z_$][\w$]*(?:[ \t]*(?:\.[ \t]*[A-Za-z_$][\w$]*|\[[ \t]*\d+[ \t]*\]))*/g;
  const {active} = editor.selection;
  const sourceLine = editor.document.lineAt(active.line).text;
  const underCursor = Array.from(sourceLine.matchAll(token)).find((match) =>
    match.index <= active.character && active.character <= match.index + match[0].length)?.[0];
  const selected = editor.document.getText(editor.selection).trim();
  if (selected && selected.match(token)?.[0] === selected && /[.\[]/.test(selected)) {
    return selected.replace(/[ \t]/g, "");
  }
  return (underCursor || (selected.match(token)?.[0] === selected ? selected : ""))?.replace(/[ \t]/g, "");
}

async function variableAtCursor(activeVariables) {
  const editor = vscode.window.activeTextEditor;
  if (!editor) {
    return undefined;
  }

  const name = sourceNameAtCursor(editor);
  if (!name) {
    vscode.window.showInformationMessage("光标处没有可识别的变量或成员。");
    return undefined;
  }

  const byFile = activeVariables ? indexByFile(activeVariables) : variablesByFile;
  const fileVariables = entriesForFile(editor.document.fileName, byFile);
  const exactLineMatches = fileVariables.filter(
    (variable) => variable.name === name &&
      findDeclarationLine(editor.document, variable) === editor.selection.active.line,
  );
  const matches = exactLineMatches.length
    ? exactLineMatches
    : fileVariables.filter((variable) => variable.name === name || variable.name.startsWith(`${name}.`) ||
      variable.name.startsWith(`${name}[`));

  if (!matches.length) {
    vscode.window.showInformationMessage(`当前索引中没有 ${name}。`);
    return undefined;
  }
  if (matches.length === 1) {
    return matches[0];
  }

  const selection = await vscode.window.showQuickPick(
    matches.map((variable) => ({
      label: `${variable.name}  ${locationLabel(variable)}`,
      description: `${variableScopeLabel(variable)}${variable.read_only ? " · 只读" : ""}`,
      detail: `${variable.file}:${variable.line}`,
      variable,
    })),
    { placeHolder: "选择这个源文件中的变量定义" },
  );
  return selection?.variable;
}

async function copyAddressAtCursor() {
  const variable = await variableAtCursor();
  if (variable) {
    if (registeredVariable(variable)) {
      vscode.window.showInformationMessage(variable.name + " 使用" + locationLabel(variable) + "，车控程序不提供原生地址。");
      return;
    }
    await copyAddress(locationLabel(variable), variable.name);
  }
}

async function watchVariable(variable) {
  if (!variable) {
    return;
  }
  if (!gatewayWatch) {
    vscode.window.showErrorMessage("网关 Watch 尚未初始化。");
    return;
  }
  try {
    await gatewayWatch.fromEditor("watch", variable);
  } catch (error) {
    vscode.window.showErrorMessage(error.message);
  }
}

async function watchVariableAtCursor() {
  try {
    await gatewayWatch.fromEditor("watch");
  } catch (error) {
    vscode.window.showErrorMessage(error.message);
  }
}

async function findVariable() {
  if (!variables.length) {
    vscode.window.showInformationMessage("请先加载 ELF 地址索引或连接已注册变量的程序。");
    return;
  }

  const annotationsEnabled = gatewayWatch?.annotationAvailable === true &&
    typeof gatewayWatch.annotationSummary === "function";
  const selection = await vscode.window.showQuickPick(
    variables.map((variable) => {
      const annotation = annotationsEnabled ? annotationSummaryFor(variable) : null;
      const displayName = annotation && typeof annotation.display_name === "string" && annotation.display_name.trim()
        ? annotation.display_name.trim() : "";
      const unit = annotation && typeof annotation.unit === "string" && annotation.unit.trim()
        ? `单位 ${annotation.unit.trim()}` : "";
      const tags = annotation && Array.isArray(annotation.tags)
        ? annotation.tags.filter((tag) => typeof tag === "string" && tag.trim())
          .map((tag) => `#${tag.trim()}`).join(" ") : "";
      const annotationDescription = typeof annotation?.description === "string"
        ? annotation.description.trim() : "";
      const enums = annotation?.enum_labels && typeof annotation.enum_labels === "object" &&
        !Array.isArray(annotation.enum_labels)
        ? Object.entries(annotation.enum_labels).map(([value, label]) => `${value} ${label}`).join(" ")
        : "";
      const description = [
        displayName && displayName !== variable.name ? variable.name : "",
        unit,
        annotationDescription,
        enums,
        locationLabel(variable),
        variableScopeLabel(variable),
        variable.read_only ? "只读" : "",
      ].filter(Boolean).join(" · ");
      return {
        label: displayName || variable.name,
        description,
        detail: [`${variable.file}:${variable.line}`, tags].filter(Boolean).join(" · "),
        variable,
      };
    }),
    {
      matchOnDescription: true,
      matchOnDetail: true,
      placeHolder: "搜索变量名、中文名、标签或文件，选择后跳转到定义",
    },
  );
  if (!selection) {
    return;
  }

  const variable = selection.variable;
  try {
    let file = path.isAbsolute(variable.file) ? vscode.Uri.file(variable.file) : undefined;
    if (!file) {
      const suffix = normalizedPath(variable.file);
      const basename = path.posix.basename(suffix).replace(/[*?\[\]{}]/g, (character) => `[${character}]`);
      const candidates = (await vscode.workspace.findFiles(`**/${basename}`)).filter((uri) =>
        matchesSource(uri.fsPath, suffix));
      if (!candidates.length) throw new Error(`工作区中找不到 ${variable.file}。`);
      if (candidates.length === 1) [file] = candidates;
      else {
        const choice = await vscode.window.showQuickPick(candidates.map((uri) => ({label: uri.fsPath, uri})),
          {placeHolder: "选择对应的源码文件"});
        if (!choice) return;
        file = choice.uri;
      }
    }
    const document = await vscode.workspace.openTextDocument(file);
    const editor = await vscode.window.showTextDocument(document, { preview: false });
    const line = findDeclarationLine(document, variable);
    const position = new vscode.Position(line, 0);
    editor.selection = new vscode.Selection(position, position);
    editor.revealRange(new vscode.Range(position, position), vscode.TextEditorRevealType.InCenter);
  } catch (error) {
    vscode.window.showErrorMessage(`无法打开变量源码。${error.message}`);
  }
}

function activate(context) {
  codeLensChanged = new vscode.EventEmitter();
  const provider = {
    onDidChangeCodeLenses: codeLensChanged.event,
    provideCodeLenses: createCodeLens,
  };
  context.subscriptions.push(
    vscode.languages.registerCodeLensProvider(
      [{ language: "c" }, { language: "cpp" }],
      provider,
    ),
  );
  // Hover is registered defensively: older hosts/tests may not provide it.
  if (typeof vscode.languages.registerHoverProvider === "function") {
    context.subscriptions.push(
      vscode.languages.registerHoverProvider(
        [{ language: "c" }, { language: "cpp" }],
        { provideHover: createHover },
      ),
    );
  }

  statusBar = vscode.window.createStatusBarItem(vscode.StatusBarAlignment.Right, 100);
  statusBar.text = "ELF 选择文件";
  statusBar.tooltip = "选择 .axf、.elf 或已生成的地址索引 JSON";
  statusBar.command = "elfAddress.loadIndex";
  statusBar.show();
  context.subscriptions.push(statusBar, codeLensChanged);
  const { GatewayWatch } = require("./gateway-watch");
  gatewayWatch = new GatewayWatch(context, variableAtCursor, (index, file, options) => cacheGatewayIndex(index, context, file, options), () => codeLensChanged.fire());

  context.subscriptions.push(
    vscode.commands.registerCommand("elfAddress.watchDeclaration", async entries => {
      const v = entries.length === 1 ? entries[0] : (await vscode.window.showQuickPick(
        entries.map(variable => ({label:variable.name, description:locationLabel(variable), variable})),
        {placeHolder:"选择要添加或取消手动监看的成员"}))?.variable;
      if (v) await vscode.commands.executeCommand("rt1064Agent.gateway.quickWatch", v);
    }),
    vscode.commands.registerCommand("elfAddress.loadIndex", () => chooseInput(context)),
    vscode.commands.registerCommand("elfAddress.inspectArtifact", () => chooseInput(context, true)),
    vscode.commands.registerCommand("elfAddress.useDeviceIndex", async () => {
      const index = gatewayWatch.index;
      if (!index || gatewayWatch.selected()?.active_index !== index.digest) {
        return vscode.window.showInformationMessage("请先连接已绑定索引的设备。");
      }
      try { await cacheGatewayIndex(index,context); }
      catch (error) { vscode.window.showErrorMessage("读取设备索引失败。" + error.message); }
    }),
    vscode.commands.registerCommand("elfAddress.selectVariable", findVariable),
    vscode.commands.registerCommand("elfAddress.copyAtCursor", copyAddressAtCursor),
    vscode.commands.registerCommand("elfAddress.copyAddress", copyAddress),
    vscode.commands.registerCommand("elfAddress.openDeclaration", openDeclaration),
    vscode.commands.registerCommand("rt1064Agent.connect", () =>
      vscode.commands.executeCommand("rt1064Agent.gateway.connect")),
    vscode.commands.registerCommand("rt1064Agent.disconnect", () =>
      vscode.commands.executeCommand("rt1064Agent.gateway.disconnect")),
    vscode.commands.registerCommand("rt1064Agent.addVariableAtCursor", watchVariableAtCursor),
    vscode.commands.registerCommand("rt1064Agent.watchVariable", watchVariable),
  );

  const savedIndexPath = context.workspaceState.get("elfAddress.indexPath");
  if (savedIndexPath && fs.existsSync(savedIndexPath)) {
    void loadIndexFrom(savedIndexPath, context, false);
  }
}

function deactivate() {
  gatewayWatch = undefined;
}

module.exports = { activate, deactivate };
