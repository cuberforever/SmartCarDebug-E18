"use strict";

const fs = require("node:fs");
const path = require("node:path");

// Source checkouts share the web model in the gateway. The release script
// stages those exact bytes beside this module so the VSIX stands on its own.
module.exports = fs.existsSync(path.join(__dirname, "watch-plans.js"))
  ? require("./watch-plans") : require("../gateway/smartcar_debug/web/watch-plans");
