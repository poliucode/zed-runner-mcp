import { randomUUID } from "node:crypto";
import { isIP } from "node:net";
import { homedir } from "node:os";
import { basename, dirname, isAbsolute, join, resolve } from "node:path";
import { spawn } from "node:child_process";
import { constants } from "node:fs";
import { access, readFile, stat } from "node:fs/promises";
import { request } from "node:http";
import { setTimeout } from "node:timers/promises";
import { fileURLToPath } from "node:url";
// src/shared/types.ts
const PLUGIN_ID = "dsh-zed-runner";
const ROUTE_PREFIX = "/dsh-zed-runner";
function asRecord(value) {
	return value !== null && typeof value === "object" && !Array.isArray(value) ? value : void 0;
}
// src/host/config.ts
function nonempty(value) {
	return typeof value === "string" && value.trim() ? value.trim() : void 0;
}
function resolvePath(path, home = homedir()) {
	return resolve(path === "~" ? home : /^~[/\\]/.test(path) ? join(home, path.slice(2)) : path);
}
function executable(value) {
	const command = nonempty(value);
	return command && (isAbsolute(command) || /[/\\]/.test(command)) ? resolvePath(command) : command;
}
function defaultStateDir(env = process.env, platform = process.platform, home = homedir()) {
	const override = nonempty(env.ZED_RUNNER_HOME);
	if (override) return resolvePath(override, home);
	let base;
	if (platform === "win32") base = env.LOCALAPPDATA || join(home, "AppData", "Local");
	else if (platform === "darwin") base = join(home, "Library", "Application Support");
	else base = env.XDG_STATE_HOME || join(home, ".local", "state");
	return join(resolvePath(base, home), "zed-runner-mcp");
}
function normalizeConfig(rawConfig) {
	const raw = asRecord(rawConfig);
	const stateDir = nonempty(raw?.stateDir);
	const panelHtmlPath = nonempty(raw?.panelHtmlPath);
	return {
		stateDir: stateDir ? resolvePath(stateDir) : defaultStateDir(),
		pythonExecutable: executable(raw?.pythonExecutable),
		runnerCommand: executable(raw?.runnerCommand),
		panelHtmlPath: panelHtmlPath ? resolvePath(panelHtmlPath) : void 0,
		autoStartDaemon: raw?.autoStartDaemon !== false,
		defaultScope: raw?.defaultScope === "all" ? "all" : "focused"
	};
}
// src/host/daemon-bridge.ts
const moduleDir = dirname(fileURLToPath(import.meta.url));
const repoRoot = join(moduleDir, basename(moduleDir) === "lib" ? "../../.." : "../../../..");
const launchOptions = {
	detached: true,
	stdio: "ignore",
	windowsHide: true
};
const startupTimeout = 1e4;
const healthTimeout = 500;
const requestTimeout = 3e4;
const retryCodes = /* @__PURE__ */ new Set(["ECONNREFUSED", "ECONNRESET"]);
var BridgeError = class extends Error {
	status;
	constructor(status, message) {
		super(message);
		this.status = status;
	}
};
async function readEndpoint(stateDir) {
	try {
		const data = asRecord(JSON.parse(await readFile(join(stateDir, "daemon.json"), "utf8")));
		if (!data || data.host !== "127.0.0.1" || typeof data.port !== "number" || !Number.isInteger(data.port) || data.port < 1 || data.port > 65535 || typeof data.pid !== "number" || !Number.isInteger(data.pid) || data.pid < 1 || typeof data.token !== "string" || !/^[\x21-\x7e]+$/.test(data.token) || typeof data.started_at !== "string" || !data.started_at) return;
		return {
			host: data.host,
			port: data.port,
			pid: data.pid,
			token: data.token,
			started_at: data.started_at
		};
	} catch {
		return;
	}
}
function requestEndpoint(endpoint, method, path, timeout, params) {
	const body = params === void 0 ? void 0 : JSON.stringify(params);
	const headers = { Authorization: `Bearer ${endpoint.token}` };
	if (body !== void 0) {
		headers["Content-Type"] = "application/json";
		headers["Content-Length"] = Buffer.byteLength(body);
	}
	return new Promise((resolve, reject) => {
		const req = request({
			hostname: endpoint.host,
			port: endpoint.port,
			path,
			method,
			headers,
			agent: false,
			signal: AbortSignal.timeout(timeout)
		}, (res) => {
			const chunks = [];
			res.on("data", (chunk) => chunks.push(chunk));
			res.on("error", reject);
			res.on("end", () => resolve({
				status: res.statusCode ?? 502,
				body: Buffer.concat(chunks).toString("utf8")
			}));
		});
		req.on("error", reject);
		req.end(body);
	});
}
async function healthyEndpoint(stateDir, timeout = healthTimeout) {
	const endpoint = await readEndpoint(stateDir);
	if (!endpoint) return;
	try {
		if ((await requestEndpoint(endpoint, "GET", "/health", timeout)).status === 200) return endpoint;
	} catch {}
}
async function* daemonCommands(config) {
	const stateArgs = ["--state-dir", config.stateDir];
	const pythonArgs = [
		"-m",
		"zed_runner_mcp.daemon",
		...stateArgs
	];
	const runnerArgs = [
		"daemon",
		"start",
		...stateArgs
	];
	if (config.pythonExecutable) {
		yield {
			executable: config.pythonExecutable,
			args: pythonArgs
		};
		return;
	}
	if (config.runnerCommand) {
		yield {
			executable: config.runnerCommand,
			args: runnerArgs
		};
		return;
	}
	const windows = process.platform === "win32";
	const venv = join(repoRoot, ".venv", windows ? "Scripts" : "bin");
	for (const name of windows ? ["pythonw.exe", "python.exe"] : ["python3", "python"]) {
		const executable = join(venv, name);
		try {
			await access(executable, constants.X_OK);
			yield {
				executable,
				args: pythonArgs
			};
		} catch {}
	}
	yield {
		executable: "zed-runner",
		args: [
			...stateArgs,
			"daemon",
			"start"
		]
	};
	for (const executable of windows ? ["pythonw", "python"] : ["python3", "python"]) yield {
		executable,
		args: pythonArgs
	};
}
function launch(command) {
	const child = spawn(command.executable, command.args, launchOptions);
	child.unref();
	return child;
}
async function readPanelFile(path) {
	try {
		if ((await stat(path)).isFile()) return await readFile(path, "utf8");
	} catch {}
}
function preparePanelHtml(html) {
	let csp = "default-src 'none'; connect-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'self'";
	for (const meta of html.matchAll(/<meta\b(?:[^>'"]|'[^']*'|"[^"]*")*>/gi)) {
		const attributes = [...meta[0].matchAll(/\s+([\w:-]+)\s*=\s*(['"])(.*?)\2/dgs)];
		const policy = attributes.find((attr) => attr[1].toLowerCase() === "http-equiv");
		const content = attributes.find((attr) => attr[1].toLowerCase() === "content");
		const span = content?.indices?.[3];
		if (policy?.[3].toLowerCase() !== "content-security-policy" || !content || !span) continue;
		const directives = content[3].replace(/&(?:quot|apos|#39|#34|amp);/g, (entity) => ({
			"&quot;": "\"",
			"&apos;": "'",
			"&#39;": "'",
			"&#34;": "\"",
			"&amp;": "&"
		})[entity] ?? entity).split(";").map((part) => part.trim()).filter((part) => part && !/^(?:connect-src|frame-ancestors)(?:\s|$)/i.test(part));
		directives.push("connect-src 'self'");
		const metaCsp = directives.join("; ");
		directives.push("frame-ancestors 'self'");
		csp = directives.join("; ");
		const encoded = metaCsp.replaceAll("&", "&amp;").replaceAll(content[2], content[2] === "\"" ? "&quot;" : "&#39;");
		const start = meta.index + span[0];
		const end = meta.index + span[1];
		return {
			html: html.slice(0, start) + encoded + html.slice(end),
			csp
		};
	}
	return {
		html,
		csp
	};
}
var DaemonBridge = class {
	config;
	startup;
	constructor(config) {
		this.config = config;
	}
	async start() {
		const deadline = Date.now() + startupTimeout;
		for await (const command of daemonCommands(this.config)) {
			if (Date.now() >= deadline) break;
			const child = launch(command);
			let failed = false;
			child.on("error", () => {
				failed = true;
			});
			child.on("exit", (code) => {
				failed = code !== 0;
			});
			while (Date.now() < deadline) {
				const endpoint = await healthyEndpoint(this.config.stateDir, Math.max(1, Math.min(healthTimeout, deadline - Date.now())));
				if (endpoint) return endpoint;
				if (failed) break;
				const remaining = deadline - Date.now();
				if (remaining > 0) await setTimeout(Math.min(150, remaining));
			}
		}
		throw new BridgeError(503, "Zed Runner did not start. Check the daemon installation and plugin configuration.");
	}
	async endpoint() {
		const endpoint = await healthyEndpoint(this.config.stateDir);
		if (endpoint) return endpoint;
		if (!this.config.autoStartDaemon) throw new BridgeError(503, "The Zed Runner daemon is unavailable.");
		this.startup ??= this.start().finally(() => {
			this.startup = void 0;
		});
		return this.startup;
	}
	async request(method, path, params) {
		const endpoint = await this.endpoint();
		try {
			return await requestEndpoint(endpoint, method, path, requestTimeout, params);
		} catch (error) {
			const code = asRecord(error)?.code;
			if (typeof code !== "string" || !retryCodes.has(code)) throw new BridgeError(502, "The Zed Runner daemon did not respond.");
			const refreshed = await this.endpoint();
			try {
				return await requestEndpoint(refreshed, method, path, requestTimeout, params);
			} catch {
				throw new BridgeError(502, "The Zed Runner daemon did not respond.");
			}
		}
	}
	async post(path, params) {
		const { status, body } = await this.request("POST", path, params);
		try {
			return {
				status,
				data: JSON.parse(body)
			};
		} catch {
			throw new BridgeError(502, "The Zed Runner daemon returned invalid JSON.");
		}
	}
	async loadPanelHtml() {
		for (const path of [this.config.panelHtmlPath, join(repoRoot, "src", "zed_runner_mcp", "assets", "panel.html")]) {
			if (!path) continue;
			const html = await readPanelFile(path);
			if (html) return preparePanelHtml(html);
		}
		const response = await this.request("GET", "/ui");
		if (response.status !== 200) throw new BridgeError(502, "The Zed Runner daemon could not serve the panel.");
		return preparePanelHtml(response.body);
	}
};
async function openExternalUrl(url) {
	const parsed = typeof url === "string" && /^https?:\/\//i.test(url) && !/[\s\p{Cc}\p{Cf}]/u.test(url) ? URL.parse(url) : null;
	if (!parsed?.hostname || parsed.port === "0") throw new BridgeError(400, "Expected an HTTP or HTTPS URL with a host and no whitespace or controls.");
	const command = process.platform === "win32" ? {
		executable: "rundll32.exe",
		args: ["url.dll,FileProtocolHandler", parsed.href]
	} : {
		executable: process.platform === "darwin" ? "open" : "xdg-open",
		args: [parsed.href]
	};
	await new Promise((resolve, reject) => {
		const child = launch(command);
		child.once("spawn", resolve);
		child.once("error", () => reject(new BridgeError(502, "The default browser could not be launched.")));
	});
}
// src/host/index.ts
const name = PLUGIN_ID;
const inject = ["webServer"];
const panelPath = ROUTE_PREFIX + "/panel";
const apiPrefix = ROUTE_PREFIX + "/api/";
const apiRoutes = /* @__PURE__ */ new Set([
	"snapshot",
	"action",
	"logs",
	"open-zed",
	"open-url"
]);
const maxBodyBytes = 1048576;
function header(req, name) {
	const values = req.headersDistinct?.[name];
	if (values) return values.length === 1 ? values[0] : void 0;
	const value = req.headers[name];
	return typeof value === "string" ? value : void 0;
}
function loopbackAddress(address) {
	const host = address.replace(/^\[(.*)\]$/, "$1").replace(/^::ffff:/i, "");
	return host === "::1" || isIP(host) === 4 && host.startsWith("127.");
}
function loopbackHost(host) {
	const authority = /^(localhost|127(?:\.\d{1,3}){3}|\[::1\])(?::(\d{1,5}))?$/i.exec(host);
	return !!authority && (!authority[2] || Number(authority[2]) > 0 && Number(authority[2]) <= 65535) && (authority[1].toLowerCase() === "localhost" || loopbackAddress(authority[1]));
}
function json(res, status, data) {
	res.writeHead(status, {
		"content-type": "application/json; charset=utf-8",
		"cache-control": "no-store"
	});
	res.end(JSON.stringify(data));
}
async function requestBody(req) {
	if (Number(header(req, "content-length")) > maxBodyBytes) throw new BridgeError(413, "Request body exceeds 1 MiB.");
	const chunks = [];
	let length = 0;
	for await (const chunk of req.iterator({ destroyOnReturn: false })) {
		length += chunk.length;
		if (length > maxBodyBytes) throw new BridgeError(413, "Request body exceeds 1 MiB.");
		chunks.push(chunk);
	}
	try {
		const data = asRecord(JSON.parse(Buffer.concat(chunks).toString("utf8")));
		if (data) return data;
	} catch {}
	throw new BridgeError(400, "Expected a JSON object.");
}
function serviceAction(value) {
	if (value === "start" || value === "debug" || value === "restart" || value === "stop") return value;
	throw new BridgeError(400, "Expected action start, debug, restart or stop.");
}
function apply(ctx, rawConfig) {
	const config = normalizeConfig(rawConfig);
	const bridge = new DaemonBridge(config);
	async function handleApi(route, params, res) {
		const { workspace_path, service_id } = params;
		const target = {
			workspace_path,
			service_id
		};
		let result;
		switch (route) {
			case "snapshot": {
				const snapshot = { scope: config.defaultScope };
				if (params.scope === "all" || params.scope === "focused") snapshot.scope = params.scope;
				if (typeof workspace_path === "string") snapshot.workspace_path = workspace_path;
				if (Array.isArray(params.context_paths) && params.context_paths.every((path) => typeof path === "string")) snapshot.context_paths = params.context_paths;
				else if (snapshot.workspace_path) snapshot.context_paths = [snapshot.workspace_path];
				if (typeof params.include_zed === "boolean") snapshot.include_zed = params.include_zed;
				result = await bridge.post("/panel/snapshot", snapshot);
				break;
			}
			case "action": {
				const action = serviceAction(params.action);
				const control = {
					...target,
					caller: "dsh-panel",
					agent_control: true,
					idempotency_key: randomUUID()
				};
				if (action === "stop") {
					result = await bridge.post("/services/stop", {
						...control,
						force: params.force === true
					});
					break;
				}
				let operation = action === "restart" ? "restart" : "start";
				if (action === "debug") {
					const status = await bridge.post("/services/status", target);
					if (status.status !== 200) {
						json(res, status.status, status.data);
						return;
					}
					if (asRecord(status.data)?.current_run != null) operation = "restart";
				}
				const mode = action === "restart" ? void 0 : action === "debug" ? "debug" : "run";
				result = await bridge.post("/services/" + operation, {
					...control,
					mode,
					wait_timeout_sec: 2
				});
				break;
			}
			case "logs": {
				const { run_id, cursor, tail_lines, mode } = params;
				result = await bridge.post("/logs/read", {
					...target,
					run_id,
					cursor,
					tail_lines,
					mode
				});
				break;
			}
			case "open-zed":
				result = await bridge.post("/zed/open", {
					target_path: params.target_path,
					line: params.line
				});
				break;
			case "open-url":
				await openExternalUrl(params.url);
				result = {
					status: 200,
					data: {
						opened: true,
						url: params.url
					}
				};
				break;
			default: return json(res, 404, { detail: "Not Found" });
		}
		json(res, result.status, result.data);
	}
	async function handler(req, res) {
		try {
			const path = req.url?.split("?", 1)[0] ?? "";
			const isPanel = path === panelPath;
			const route = path.startsWith(apiPrefix) ? path.slice(20) : "";
			const isApi = path.startsWith(apiPrefix);
			if (!isPanel && !isApi) return json(res, 404, { detail: "Not Found" });
			const method = isPanel ? "GET" : "POST";
			if (req.method !== method) {
				res.setHeader("allow", method);
				return json(res, 405, { detail: "Method Not Allowed" });
			}
			const host = header(req, "host");
			if (!host || !loopbackHost(host) || !loopbackAddress(req.socket.remoteAddress ?? "")) return json(res, 403, { detail: "Invalid Host" });
			if (isPanel) {
				const { html, csp } = await bridge.loadPanelHtml();
				res.writeHead(200, {
					"content-type": "text/html; charset=utf-8",
					"content-security-policy": csp,
					"cache-control": "no-store",
					"referrer-policy": "same-origin"
				});
				res.end(html);
				return;
			}
			const origin = header(req, "origin");
			if (header(req, "x-zed-runner-ui") !== "1" || origin !== `http://${host}` && origin !== `https://${host}`) return json(res, 403, { detail: "Invalid UI request" });
			if (!apiRoutes.has(route)) return json(res, 404, { detail: "Not Found" });
			await handleApi(route, await requestBody(req), res);
		} catch (error) {
			if (res.destroyed) return;
			if (error instanceof BridgeError) {
				if (error.status === 413) {
					res.setHeader("connection", "close");
					req.resume();
				}
				return json(res, error.status, { detail: error.message });
			}
			json(res, 500, { detail: "Zed Runner could not complete the request." });
		}
	}
	const register = () => ctx.webServer.register({
		kind: "prefix",
		path: ROUTE_PREFIX,
		handler
	});
	if (ctx.effect) ctx.effect(register, "Zed Runner panel routes");
	else register();
}
export { apply, inject, name };
