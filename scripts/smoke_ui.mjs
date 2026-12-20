import { spawn } from "node:child_process";
import fs from "node:fs";
import path from "node:path";
import { chromium } from "playwright";

const rootDir = path.resolve(import.meta.dirname, "..");
const outDir = path.join(rootDir, "03_验证证据");
fs.mkdirSync(outDir, { recursive: true });
const shotPath = path.join(outDir, "smoke-verify.png");

function resolvePython() {
	const candidates = [
		process.env.LIVEPAIR_PYTHON,
		path.join(rootDir, "01_项目源码", ".venv", "Scripts", "python.exe"),
		path.join(rootDir, ".venv", "Scripts", "python.exe"),
	].filter(Boolean);
	for (const p of candidates) {
		if (fs.existsSync(p)) return p;
	}
	return "python";
}

function startSmokeServer() {
	return new Promise((resolve, reject) => {
		const pythonExe = resolvePython();
		const child = spawn(pythonExe, [path.join(rootDir, "scripts", "smoke_server.py")], {
			cwd: rootDir,
			stdio: ["ignore", "pipe", "pipe"],
		});
		let stderr = "";
		const timer = setTimeout(() => {
			child.kill();
			reject(new Error(`启动临时服务超时: ${stderr}`));
		}, 20_000);

		child.stdout.on("data", (chunk) => {
			const text = chunk.toString("utf-8");
			for (const line of text.split(/\r?\n/)) {
				if (line.startsWith("LP_SMOKE_READY:")) {
					clearTimeout(timer);
					const info = JSON.parse(line.slice("LP_SMOKE_READY:".length));
					resolve({ child, info });
				}
			}
		});
		child.stderr.on("data", (chunk) => {
			stderr += chunk.toString("utf-8");
		});
		child.on("exit", (code) => {
			clearTimeout(timer);
			reject(new Error(`临时服务提前退出 (code=${code}): ${stderr}`));
		});
	});
}

async function run() {
	const { child, info } = await startSmokeServer();
	const pageErrors = [];
	const consoleErrors = [];
	const failedRequests = [];

	const browser = await chromium.launch({ headless: true });
	try {
		const context = await browser.newContext({ viewport: { width: 1366, height: 860 } });
		const page = await context.newPage();

		page.on("pageerror", (err) => pageErrors.push(err.message));
		page.on("console", (msg) => {
			if (msg.type() === "error") consoleErrors.push(msg.text());
		});
		page.on("requestfailed", (req) => {
			failedRequests.push(`${req.method()} ${req.url()}`);
		});
		page.on("response", (res) => {
			if (res.status() >= 400 && !res.url().includes("favicon")) {
				failedRequests.push(`${res.status()} ${res.url()}`);
			}
		});

		await page.goto(`${info.url}/?token=${encodeURIComponent(info.token)}`, {
			waitUntil: "networkidle",
		});
		await page.waitForTimeout(800);

		// 依次点击侧边栏可见导航项验证无报错
		const navItems = page.locator("nav button, .nav-item, [data-view]");
		const navCount = await navItems.count();
		let clickedCount = 0;
		for (let i = 0; i < Math.min(navCount, 5); i += 1) {
			const item = navItems.nth(i);
			if (await item.isVisible()) {
				await item.click({ timeout: 3000 }).catch(() => {});
				await page.waitForTimeout(250);
				clickedCount += 1;
			}
		}

		// 切回首个首页视图并保存浅色概览截图
		if (navCount > 0 && (await navItems.first().isVisible())) {
			await navItems.first().click({ timeout: 3000 }).catch(() => {});
			await page.waitForTimeout(400);
		}
		await page.screenshot({ path: shotPath, fullPage: false });

		// 验证 Ctrl+K 全能命令面板与 Esc 关闭
		await page.keyboard.press("Control+k");
		await page.waitForTimeout(200);
		const cmdOpen = await page.locator("#cmdMask.open").count();
		if (cmdOpen !== 1) throw new Error("Ctrl+K 命令面板未能正常打开");
		await page.keyboard.press("Escape");
		await page.waitForTimeout(150);

		// 验证 ? 快捷键指南弹窗与 Esc 关闭
		await page.keyboard.press("?");
		await page.waitForTimeout(200);
		const kbdOpen = await page.locator("#modalMask.open .kbd-grid").count();
		if (kbdOpen !== 1) throw new Error("? 快捷键指南弹窗未能正常打开");
		await page.keyboard.press("Escape");
		await page.waitForTimeout(150);

		// 切到照片画布验证空库筛选浮层防塌缩并保存截图
		await page.locator('[data-view="photos"]').click();
		await page.waitForTimeout(350);
		await page.locator("#photoFilterBtn").click();
		await page.waitForTimeout(200);
		const facetRects = await page.evaluate(() =>
			["photoYearSel", "photoDeviceSel", "photoExtSel"].map((id) => {
				const el = document.getElementById(id);
				const r = el ? el.getBoundingClientRect() : { width: 0, height: 0 };
				return { id, w: Math.round(r.width), h: Math.round(r.height) };
			}),
		);
		for (const f of facetRects) {
			if (f.w < 160 || f.h < 24) {
				throw new Error(`空库筛选下拉框塌缩: ${JSON.stringify(f)}`);
			}
		}
		await page.keyboard.press("Escape");
		await page.waitForTimeout(150);
		const photosShot = path.join(outDir, "smoke-photos.png");
		await page.screenshot({ path: photosShot, fullPage: false });

		// 验证 960x700 窄屏照片顶栏单行不折行、零水平溢出、左上角版本号防重叠
		await page.setViewportSize({ width: 960, height: 700 });
		await page.waitForTimeout(250);
		const narrowCheck = await page.evaluate(() => {
			const bar = document.querySelector(".photos-topbar");
			const br = bar.getBoundingClientRect();
			const wrapped = [...bar.children]
				.filter((el) => getComputedStyle(el).display !== "none")
				.filter((el) => el.getBoundingClientRect().height > 34)
				.map((el) => el.id || el.className);
			return {
				barH: Math.round(br.height),
				barOverflow: bar.scrollWidth > bar.clientWidth + 1,
				bodyOverflow: document.documentElement.scrollWidth > document.documentElement.clientWidth,
				wrapped,
				brandVerHidden: getComputedStyle(document.getElementById("appVer")).display === "none",
			};
		});
		if (narrowCheck.barH > 46 || narrowCheck.barOverflow || narrowCheck.bodyOverflow || narrowCheck.wrapped.length > 0 || !narrowCheck.brandVerHidden) {
			throw new Error(`960x700 窄屏照片顶栏检查失败: ${JSON.stringify(narrowCheck)}`);
		}
		await page.setViewportSize({ width: 1366, height: 860 });
		await page.waitForTimeout(200);

		// 切换深色暗房主题并切回概览验证 color-scheme 与激活态，保存暗房截图
		await page.locator("#themeToggleBtn").click();
		await page.locator('[data-view="overview"]').click();
		await page.waitForTimeout(350);
		const darkCheck = await page.evaluate(() => ({
			theme: document.documentElement.getAttribute("data-theme"),
			colorScheme: getComputedStyle(document.documentElement).colorScheme,
			activeViews: [...document.querySelectorAll(".nav-btn.active")].map((b) => b.dataset.view),
		}));
		if (darkCheck.theme !== "dark" || darkCheck.colorScheme !== "dark" || darkCheck.activeViews.join(",") !== "overview") {
			throw new Error(`暗色模式校验失败: ${JSON.stringify(darkCheck)}`);
		}
		const darkShot = path.join(outDir, "smoke-dark.png");
		await page.screenshot({ path: darkShot, fullPage: false });

		if (pageErrors.length > 0 || consoleErrors.length > 0 || failedRequests.length > 0) {
			throw new Error(
				JSON.stringify({ pageErrors, consoleErrors, failedRequests }, null, 2),
			);
		}
		console.log(
			`[PASS] 界面打开与自动点击通过（点击 ${clickedCount} 个导航项，零报错），截图已保存至: ${shotPath}`,
		);
	} finally {
		await browser.close();
		child.kill();
	}
}

run().catch((err) => {
	console.error("[FAIL] Livepair 界面冒烟失败:", err);
	process.exit(1);
});
