// Validate what electron-builder actually collected, before signing or creating installers.
const { listPackage } = require("@electron/asar");
const { readdirSync } = require("node:fs");
const path = require("node:path");
const { packages } = require("../package-lock.json");

function checkContents(app, runtime, platform) {
  const required = ["dist/index.html", "dist-electron/main.js", "dist-electron/preload.js",
    "node_modules/electron-updater/package.json"];
  for (const file of required) {
    if (!app.includes(file)) throw new Error("Missing app file: " + file);
  }
  // Builder may hoist nested production dependencies into the ASAR root.
  const production = new Set(Object.keys(packages).filter(key => key && !packages[key].dev)
    .map(key => key.split("node_modules/").pop()));
  for (const file of app) {
    for (const match of file.matchAll(/(?:^|\/)node_modules\/((?:@[^/]+\/)?[^/]+)(?=\/)/g)) {
      if (!production.has(match[1])) throw new Error("Unexpected packaged dependency: " + file);
    }
  }
  const target = { win32: "windows/selenium-manager.exe", darwin: "macos/selenium-manager",
    linux: "linux/selenium-manager" }[platform];
  const managers = runtime.filter(file => /(^|\/)selenium-manager(\.exe)?$/.test(file));
  if (managers.length !== 1 || managers[0] !== "selenium/webdriver/common/" + target) {
    throw new Error("Invalid Selenium Manager selection: " + managers.join(", "));
  }
  const resources = ["LICENSE.chromedriver", "THIRD_PARTY_NOTICES.chromedriver",
    ...["query_strategies", "date_strategies", "order_policies", "notification_channels", "train_codes", "idle_policies"]
      .map(name => "railwatch_policies/" + name + ".json")];
  if (platform === "win32") resources.push("win32/win32crypt.pyd");
  for (const file of resources) {
    if (!runtime.includes(file)) throw new Error("Missing runtime resource: " + file);
  }
}

module.exports = async function afterPack({ appOutDir, packager, electronPlatformName }) {
  const root = electronPlatformName === "darwin"
    ? path.join(appOutDir, packager.appInfo.productFilename + ".app", "Contents", "Resources")
    : path.join(appOutDir, "resources");
  const app = listPackage(path.join(root, "app.asar")).map(file => file.slice(1).replaceAll("\\", "/"));
  const internal = path.join(root, "railwatch-runtime", "railwatch_runtime", "_internal");
  const runtime = readdirSync(internal, { recursive: true }).map(file => file.replaceAll("\\", "/"));
  checkContents(app, runtime, electronPlatformName);
};
module.exports.checkContents = checkContents;
