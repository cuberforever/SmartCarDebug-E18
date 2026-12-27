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
  const source=()=>prefs.get("smartcar.mcp.source","") || "";
  const audit=process.env.SMARTCAR_MCP_AUDIT_LOG || path.join(os.homedir(),".smartcar-debug","mcp-audit.jsonl");
  const stopFile=path.join(storage,"mcp.disabled");
  const events=new vscode.EventEmitter();
  const native=!!(vscode.lm?.registerMcpServerDefinitionProvider && vscode.McpStdioServerDefinition);
  const trust=()=>{if(vscode.workspace.isTrusted!==true)throw new Error("仅在受信任工作区管理 MCP");};
  let discoveryError="";
  const changed=()=>{discoveryError="";events.fire();host.changed.fire();};
  const summary=()=>({
    enabled:enabled(),configured:!discoveryError,
    note:!enabled()?"本插件的 MCP 已停用":discoveryError ||
      (source()?"指定的网关源码":"已安装的网关")+" · "+(native?"VS Code 按需启动":"请复制 Codex 命令")+
      " · 通过变量表的“AI 授权”管理写入权限",
  });

  async function interpreter(root) {
    trust();
    if(root){
      const pkg=path.join(root,"gateway","smartcar_debug");
      try{
        if(!path.isAbsolute(root))throw new Error();
        await fs.access(path.join(pkg,"__init__.py"));
        await fs.access(path.join(pkg,"mcp_server.py"));
      }catch{throw new Error("未找到已指定的网关源码。请重新选择源码目录或改用已安装的网关。");}
    }
    const python=await gatewayPython(vscode.workspace.getConfiguration("elfAddress").get("agentPythonPath","python"),
      {mcp:true,source:root});
    trust();
    return python;
  }
  async function configure() {
    trust();
    const mode=await ui.showQuickPick([
      {label:"使用已安装的网关（推荐）",description:"发行包的 .venv 或已配置的 Python",installed:true},
      {label:"指定网关源码目录…",description:"仅供开发，使用可信目录下的 gateway 模块",installed:false},
    ],{title:"选择 SmartCar MCP 的运行方式"});
    if(!mode)return;
    let root="";
    if(!mode.installed){
      const selected=await ui.showOpenDialog({title:"选择可信的 SmartCarDebug-E18 根目录",canSelectFiles:false,
        canSelectFolders:true,canSelectMany:false,openLabel:"使用此目录中的 MCP"});
      if(!selected?.length)return;
      root=selected[0].fsPath;
    }
    await interpreter(root);
    await prefs.update("smartcar.mcp.source",root||undefined);
    changed();
  }
  async function settings(){
    const root=source();
    const python=await interpreter(root);
    await fs.mkdir(storage,{recursive:true,mode:0o700});
    trust();
    if(root!==source())throw new Error("MCP 来源已更改，请重试。");
    const args=["-I","-B",path.join(__dirname,"mcp-launch.py"),root||"--installed",stopFile,
      "--base-url",endpoint(),"--audit-log",audit];
    return {python,args};
  }
  context.subscriptions.push(events);
  if(native)context.subscriptions.push(vscode.lm.registerMcpServerDefinitionProvider("smartcar.gateway",{
    onDidChangeMcpServerDefinitions:events.event,
    async provideMcpServerDefinitions(){
      if(!enabled()||vscode.workspace.isTrusted!==true)return [];
      let cfg;
      try{
        cfg=await settings();
        if(discoveryError){discoveryError="";host.changed.fire();}
      }catch(error){
        if(discoveryError!==error.message){discoveryError=error.message;host.changed.fire();}
        return [];
      }
      return enabled() && vscode.workspace.isTrusted===true ?
        [new vscode.McpStdioServerDefinition("SmartCar",cfg.python,cfg.args,{},context.extension.packageJSON.version)]:[];
    }
  }));
  if(vscode.workspace.onDidGrantWorkspaceTrust)context.subscriptions.push(vscode.workspace.onDidGrantWorkspaceTrust(changed));
  if(vscode.workspace.onDidChangeWorkspaceFolders)context.subscriptions.push(vscode.workspace.onDidChangeWorkspaceFolders(changed));
  context.subscriptions.push(vscode.workspace.onDidChangeConfiguration(e=>{
    if(e.affectsConfiguration("elfAddress.gatewayPort")||e.affectsConfiguration("elfAddress.agentPythonPath"))changed();
  }));
  const actions={
    mcpConfigure:configure,
    async mcpStart(){
      await settings();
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
      await vscode.env.clipboard.writeText(codexCommand([cfg.python,...cfg.args]));
      const shell=process.platform==="win32"?"PowerShell":"终端";
      await ui.showInformationMessage("已复制 "+shell+" 接入命令。运行后新开 Codex 会话。");
    },
  };
  return {summary,actions};
}
module.exports={install,codexCommand};
