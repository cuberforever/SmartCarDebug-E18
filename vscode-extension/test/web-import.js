// The gateway serves native ES modules. Load the same module source in Node
// without changing the extension's CommonJS package mode or extracting methods.
const fs = require("node:fs");
const path = require("node:path");

module.exports = name => {
  const file = path.join(__dirname, "../../gateway/smartcar_debug/web", name + ".js");
  return import("data:text/javascript;base64," + fs.readFileSync(file).toString("base64"));
};
