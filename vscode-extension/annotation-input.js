"use strict";

const {matchesSource} = require("./source-paths");

const FILL = "自动补全空白";
const PREVIEW = "先预览再选择";
const SOURCE = "选择源码片段…";

function sourceDocument(vscode) {
  const {activeTextEditor, visibleTextEditors = []} = vscode.window;
  const visible = [...new Set(visibleTextEditors.map(editor => editor.document))];
  const doc = activeTextEditor?.document ?? (visible.length === 1 ? visible[0] : null);
  return doc?.uri?.scheme === "file" && ["c", "cpp"].includes(doc.languageId) ? doc : null;
}

function inputChoices(host, document, variables) {
  const file = document && variables.filter(v => matchesSource(document.fileName, v.file));
  const watched = new Set(host.rows().filter(v => v.persistent != null || v.temporary != null).map(v => v.key));
  const choices = [];
  if (file?.length) choices.push({label: "当前文件", detail: document.fileName, variables: file});
  if (watched.size) choices.push({label: "正在监听", variables: variables.filter(v => watched.has(v.key))});
  choices.push({label: "全部未标注变量", variables});
  return choices.filter(choice => choice.variables.length).map(choice => ({
    ...choice, description: choice.variables.length + " 项",
  }));
}

function modelLabel(config) {
  return [config.local ? "本机模型" : "外部模型", config.endpoint_host, config.model].join(" · ");
}

function budget(count, config) {
  // One request per batch. Avoid guessing token counts or provider pricing.
  const batch = Number.isSafeInteger(config.batch_size) && config.batch_size > 0 ? config.batch_size : 1;
  const maximum = Math.ceil(count / batch);
  return "每批最多 " + batch + " 项，最多调用模型 " + maximum + " 次。" +
    (config.local ? "预览同样会调用模型。" : "预览也可能计费，取消后已发出的请求仍可能收费。");
}

// A filename in an index can come from a remote device. Never open paths on
// its behalf. Only offer the user's visible, saved C/C++ workspace document.
function mayShare(vscode, doc, variables, config) {
  return !!(config.allow_source === true && config.max_snippets > 0 && doc && !doc.isClosed && !doc.isDirty &&
    vscode.workspace.isTrusted && vscode.workspace.getWorkspaceFolder(doc.uri) &&
    variables.some(v => matchesSource(doc.fileName, v.file) && v.line > 0 && v.line <= doc.lineCount));
}

function snippetChoices(doc, variables) {
  const choices = [];
  for (const v of variables) {
    if (!matchesSource(doc.fileName, v.file) || !Number.isInteger(v.line) || v.line < 1 || v.line > doc.lineCount) continue;
    const line = v.line - 1;
    const root = v.name.split(/[.\[]/, 1)[0];
    if (!root || !doc.lineAt(line).text.includes(root)) continue;
    const parts = [];
    for (let n = Math.max(0, line - 1); n <= Math.min(doc.lineCount - 1, line + 1); n++) {
      parts.push(doc.lineAt(n).text);
    }
    const excerpt = parts.join("\n").trim();
    if (!excerpt || excerpt.length > 1500) continue;
    choices.push({label: v.name, description: "第 " + v.line + " 行", detail: excerpt.replace(/\s+/g, " "),
      key: v.key, excerpt});
  }
  return choices;
}

async function confirmInput(vscode, doc, variables, config, scope) {
  const ui = vscode.window;
  const provider = modelLabel(config);
  const count = variables.length;
  const prompt = "为「" + scope + "」的 " + count + " 个变量生成标注？";
  const detail = provider + "\n将发送变量名、类型、源文件名和行号，不发送实时值、地址、完整路径或源码。" +
    "\n已有标注和本地草稿会跳过。\n" + budget(count, config);
  const options = mayShare(vscode, doc, variables, config) ? [FILL, PREVIEW, SOURCE] : [FILL, PREVIEW];
  let choice = await ui.showInformationMessage(prompt, {modal: true, detail}, ...options);
  let snippets;
  if (choice === SOURCE && options.includes(SOURCE)) {
    if (!mayShare(vscode, doc, variables, config)) throw new Error("源码文件已更改，请保存后重试。");
    const version = doc.version;
    const candidates = snippetChoices(doc, variables);
    if (!candidates.length) throw new Error("当前文件没有可核对的声明行。可仅使用变量信息生成标注。");
    const limit = Math.min(64, config.max_snippets);
    const selected = await ui.showQuickPick(candidates, {
      title: "选择要额外发送的源码片段（最多 " + limit + " 项）",
      placeHolder: "仅勾选可共享的内容。每项含声明和前后各一行，请排除密钥及敏感信息。",
      canPickMany: true, matchOnDetail: true, ignoreFocusOut: true,
    });
    if (!selected?.length) return;
    if (selected.length > limit) throw new Error("最多可发送 " + limit + " 个源码片段，请减少选择。");
    choice = await ui.showWarningMessage(prompt, {modal: true, detail: provider +
      "\n除这 " + count + " 个变量的名称、类型、源文件名和行号，还将发送你勾选的 " +
      selected.length + " 个源码片段。请确认已获授权，且内容不含敏感信息。\n" + budget(count, config)}, FILL, PREVIEW);
    if (!mayShare(vscode, doc, variables, config) || doc.version !== version)
      throw new Error("源码文件已更改，请重新核对片段。");
    snippets = Object.fromEntries(selected.map(item => [item.key, item.excerpt]));
  }
  if (choice !== FILL && choice !== PREVIEW) return;
  return {mode: choice === FILL ? "fill" : "preview", ...(snippets && {source_snippets: snippets})};
}

module.exports = {sourceDocument, inputChoices, modelLabel, budget, confirmInput};
