"use strict";

// Stable IDs keep existing keybindings, CodeLens actions and old workspace
// commands working. The command palette is the public subset in package.json.
function registerGatewayCommands(vscode, context, host, runtime) {
  const {ready, openWorkbench} = runtime;
  const actions = {
    ...host.mcp.actions,
    device: () => host.deviceAction(),
    quickWatch: variable => host.fromEditor("quick", variable),
    quickLog: (file, line) => host.view.quickLog(file, line),
    open: () => openWorkbench(),
    openDrive: () => openWorkbench(true),
    connect: () => host.connect(),
    portMenu: () => host.portMenu(),
    disconnect: async () => {
      await ready();
      await host.refresh();
      if (host.selected()?.online) await host.change("disconnect");
    },
    select: () => host.select(),
    joinEdge: () => host.joinEdge(),
    import: () => host.importArtifact(),
    importLatest: () => host.buildImport.importLatest(),
    configureBuildImport: () => host.buildImport.configure(),
    bindIndex: () => host.bindIndex(),
    add: () => host.chooseWatch(),
    schemes: () => host.view.manage(),
    generateAnnotation: target => target?.var_key ? host.annotationAI.run("single", target) : host.fromEditor("generate"),
    generateAnnotations: () => host.annotationAI.run("batch"),
    annotationJobs: () => host.annotationAI.run("recent"),
    annotateAtCursor: () => host.fromEditor("annotate"),
    annotate: target => target === undefined ? host.fromEditor("annotate") : host.openAnnotation(target),
    refreshAnnotations: () => host.refreshAnnotationsCommand(),
    addAtCursor: () => host.fromEditor("watch"),
    plotAtCursor: () => host.fromEditor("plot"),
    plot: row => host.togglePlot(row),
    vofa: () => host.configureVofa(),
    remove: row => row.plotOnly ? host.change("plot", {key: row.key, period: null}) :
      host.changeWatch(row.key, null, row.temporary, row.scheme),
    period: row => host.changePeriod(row),
    write: row => host.write(row),
  };
  for (const [name, run] of Object.entries(actions)) {
    const command = vscode.commands.registerCommand("rt1064Agent.gateway." + name, async (...args) => {
      try { return await run(...args); }
      catch (error) { await vscode.window.showErrorMessage(error.message || "SmartCar 操作失败"); }
    });
    context.subscriptions.push(command);
  }
}

module.exports = {registerGatewayCommands};
