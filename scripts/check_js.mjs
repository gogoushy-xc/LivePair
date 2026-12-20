import { execFileSync } from "node:child_process";
import fs from "node:fs";
import path from "node:path";

const webDir = path.resolve(import.meta.dirname, "..", "01_项目源码", "app", "web");

function collectJs(dir, list = []) {
	for (const entry of fs.readdirSync(dir, { withFileTypes: true })) {
		const full = path.join(dir, entry.name);
		if (entry.isDirectory()) collectJs(full, list);
		else if (entry.isFile() && entry.name.endsWith(".js")) list.push(full);
	}
	return list;
}

const files = collectJs(webDir);
for (const file of files) {
	execFileSync(process.execPath, ["--check", file], { stdio: "inherit" });
}
console.log(`[PASS] JS 语法检查通过（共 ${files.length} 个文件）`);
