"use strict";
const fs=require("node:fs/promises");
const path=require("node:path");
const os=require("node:os");
// PowerShell escapes a quote by doubling it. POSIX sh must close the
// single-quoted word, insert an escaped single quote, then open it again.
function codexCommand(args, platform=process.platform) {
  const escaped=platform==="win32"?"''":"'\\''";
  return "codex mcp add smartcar -- "+args.map(value=>"'"+value.replaceAll("'",escaped)+"'").join(" ");
}

function install(context,host,endpoint,gatewayPython) {
  const vscode=require("vscode"), ui=vscode.window;
  const prefs=context.globalState, storage=context.globalStorageUri.fsPath;
  const enabled=()=>prefs.get("smartcar.mcp.enabled",true);
  const source=()=>prefs.get("smartcar.mcp.source");
  const audit=process.env.SMARTCAR_MCP_AUDIT_LOG || path.join(os.homedir(),".smartcar-debug","mcp-audit.jsonl");
  const stopFile=path.join(storage,"mcp.disabled");
  const events=new vscode.EventEmitter();
  const native=!!(vscode.lm?.registerMcpServerDefinitionProvider && vscode.McpStdioServerDefinition);
  const changed=()=>{events.fire();host.changed.fire();};
  const summary=()=>({enabled:enabled(),configured:!!source(),note:!enabled()?"本插件的 MCP 已停用":!source()?
    "首次使用先配置 SmartCarDebug-E18 目录":(native?"VS Code 按需启动":"请复制 Codex 命令")+" · 通过变量表的“AI 授权”管理写入权限"});
  const trust=()=>{if(!vscode.workspace.isTrusted)throw new Error("仅在受信任工作区管理 MCP");};
  const configure=async()=>{
    trust();
    const selected=await ui.showOpenDialog({title:"选择可信的 SmartCarDebug-E18 根目录",canSelectFiles:false,
      canSelectFolders:true,canSelectMany:false,openLabel:"使用此目录中的 MCP "});
    if(!selected?.length)return;
    const root=selected[0].fsPath;
    try{
      await fs.access(path.join(root,"gateway/smartcar_debug/mcp_server.py"));
    }catch{throw new Error("目录中缺少 gateway/smartcar_debug/mcp_server.py");}
    await prefs.update("smartcar.mcp.source",root);
    changed();
    return root;
  };
  async function settings(interactive=true){
    trust();
    const root=source() || (interactive && await configure());
    if(!root)return;
    const python=await gatewayPython(vscode.workspace.getConfiguration("elfAddress").get("agentPythonPath","python"));
    await fs.mkdir(storage,{recursive:true,mode:0o700});
    const args=["-I","-B",path.join(__dirname,"mcp-launch.py"),root,stopFile,
      "--base-url",endpoint(),"--audit-log",audit];
    return {root,python,args};
  }
  context.subscriptions.push(events);
  if(native)context.subscriptions.push(vscode.lm.registerMcpServerDefinitionProvider("smartcar.gateway",{
    onDidChangeMcpServerDefinitions:events.event,
    async provideMcpServerDefinitions(){
      if(!enabled()||!source()||!vscode.workspace.isTrusted)return [];
      const cfg=await settings(false);
      return cfg&&enabled()?[new vscode.McpStdioServerDefinition("SmartCar",cfg.python,cfg.args,{},context.extension.packageJSON.version)]:[];
    }
  }));
  context.subscriptions.push(vscode.workspace.onDidChangeConfiguration(e=>{
    if(e.affectsConfiguration("elfAddress.gatewayPort")||e.affectsConfiguration("elfAddress.agentPythonPath"))changed();
  }));
  const actions={
    mcpConfigure:configure,
    async mcpStart(){
      if(!await settings())return;
      await fs.rm(stopFile,{force:true});
      await prefs.update("smartcar.mcp.enabled",true);
      changed();
      await ui.showInformationMessage("SmartCar MCP 已启用。由 AI 客户端按需启动，新会话可重新发现工具。");
    },
    async mcpStop(){
      trust();
      await fs.mkdir(storage,{recursive:true,mode:0o700});
      await fs.writeFile(stopFile,"disabled\n");
      await prefs.update("smartcar.mcp.enabled",false);
      changed();
      await ui.showInformationMessage("已停用插件提供的 MCP。独立配置的服务、变量权限保持原状。");
    },
    async mcpCopy(){
      const cfg=await settings();
      if(!cfg)return;
      await vscode.env.clipboard.writeText(codexCommand([cfg.python,...cfg.args]));
      const shell=process.platform==="win32"?"PowerShell":"终端";
      await ui.showInformationMessage("已复制 "+shell+" 接入命令。运行后新开 Codex 会话。");
    },
  };
  return {summary,actions};
}
module.exports={install,codexCommand};
