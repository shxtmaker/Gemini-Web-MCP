import fs from "node:fs";
import os from "node:os";
import path from "node:path";

const PLUGIN_NAME = "antigravity-gemini-chat";
const TARGET_DIR = path.join(os.homedir(), ".gemini", "config", "plugins", PLUGIN_NAME);
const DATA_DIR = path.join(os.homedir(), ".gemini", "antigravity", "plugin_data", PLUGIN_NAME);

function main() {
  if (fs.existsSync(TARGET_DIR)) {
    fs.rmSync(TARGET_DIR, { recursive: true, force: true });
    console.log(`[uninstall] 已卸载 Antigravity 插件目录: ${TARGET_DIR}`);
  } else {
    console.log(`[uninstall] 未发现已安装插件目录: ${TARGET_DIR}`);
  }
  console.log(`[uninstall] 源码目录与本地数据 (${DATA_DIR}) 已保留；如需彻底清除配置可手动删除数据目录。`);
}

main();
