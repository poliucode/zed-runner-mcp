(function() {
	// src/shared/types.ts
	const PLUGIN_ID = "dsh-zed-runner";
	const TAB_KIND = "zed-runner";
	const MESSAGE = {
		ready: "dsh-zed-runner:ready",
		context: "dsh-zed-runner:context",
		send: "dsh-zed-runner:send-message",
		result: "dsh-zed-runner:send-message-result"
	};
	function asRecord(value) {
		return value !== null && typeof value === "object" && !Array.isArray(value) ? value : void 0;
	}
	// src/client/locales.ts
	const namespace = "dshZedRunner";
	const en = {
		"tab.title": "Zed Runner",
		"guide.title": "Zed Service Monitor",
		"guide.description": "Monitor current project services, listening ports, URLs, and live logs",
		"shortcut.error": "Open a session before opening Zed Runner",
		"message.rejected": "The session could not queue the message"
	};
	const zh = {
		"tab.title": "Zed Runner",
		"guide.title": "Zed 服务监控",
		"guide.description": "查看当前项目运行状态、监听端口、服务链接与实时日志",
		"shortcut.error": "请在会话内打开 Zed Runner 面板",
		"message.rejected": "会话无法将消息加入队列"
	};
	// src/client/panel-tab.ts
	const frameClass = "dsh-zed-runner-frame";
	function panelUrl(workspacePath) {
		const query = new URLSearchParams({
			bridge: "dsh",
			scope: "focused"
		});
		if (workspacePath) query.set("workspace", workspacePath);
		return "/dsh-zed-runner/panel?" + query.toString();
	}
	function domTheme() {
		const root = document.documentElement;
		const theme = root.dataset.theme;
		if (theme === "light" || theme === "dark") return theme;
		return document.body.hasAttribute("data-ds-dark-theme") || root.classList.contains("dark") ? "dark" : "light";
	}
	function subscribeDomTheme(listener) {
		const observer = new MutationObserver(listener);
		observer.observe(document.documentElement, {
			attributes: true,
			attributeFilter: ["data-theme", "class"]
		});
		observer.observe(document.body, {
			attributes: true,
			attributeFilter: ["data-ds-dark-theme"]
		});
		return () => observer.disconnect();
	}
	function sendFrameContext(frame, origin, context) {
		const message = {
			type: MESSAGE.context,
			...context
		};
		frame?.postMessage(message, origin);
	}
	async function handleFrameMessage(event, frame, origin, context, sendToSession, messageRejected) {
		if (!frame || event.origin !== origin || event.source !== frame) return;
		const data = asRecord(event.data);
		if (data?.type === MESSAGE.ready) {
			sendFrameContext(frame, origin, context);
			return;
		}
		if (data?.type !== MESSAGE.send || typeof data.requestId !== "string" || !data.requestId) return;
		const result = {
			type: MESSAGE.result,
			requestId: data.requestId,
			ok: false
		};
		try {
			if (typeof data.text !== "string" || !data.text.trim()) throw new Error(messageRejected());
			await sendToSession(data.text);
			result.ok = true;
		} catch (error) {
			result.error = error instanceof Error && error.message ? error.message : messageRejected();
		}
		frame.postMessage(result, origin);
	}
	function createRunnerTabBody({ React }) {
		function RunnerFrame(props) {
			const frame = React.useRef(null);
			const workspacePath = React.useSyncExternalStore(props.subscribeWorkspace, props.getWorkspacePath);
			const fallbackTheme = React.useSyncExternalStore(subscribeDomTheme, domTheme);
			const hostTheme = props.useTheme?.((state) => state?.active?.colorScheme);
			const theme = hostTheme === "dark" || hostTheme === "light" ? hostTheme : fallbackTheme;
			const [src] = React.useState(() => panelUrl(workspacePath));
			const origin = window.location.origin;
			React.useLayoutEffect(() => {
				const onMessage = (event) => {
					handleFrameMessage(event, frame.current?.contentWindow, origin, {
						theme,
						workspacePath
					}, props.sendToSession, props.messageRejected);
				};
				window.addEventListener("message", onMessage);
				sendFrameContext(frame.current?.contentWindow, origin, {
					theme,
					workspacePath
				});
				return () => window.removeEventListener("message", onMessage);
			}, [
				origin,
				theme,
				workspacePath,
				props.sendToSession,
				props.messageRejected
			]);
			return React.createElement("iframe", {
				ref: frame,
				className: frameClass,
				src,
				title: "Zed Runner",
				referrerPolicy: "same-origin",
				onLoad: () => sendFrameContext(frame.current?.contentWindow, origin, {
					theme,
					workspacePath
				})
			});
		}
		return function RunnerTabBody(props) {
			return React.createElement(RunnerFrame, {
				...props,
				key: props.tab?.sessionId ?? props.sessionId
			});
		};
	}
	// src/client/app.ts
	const slotName = "sidebar.right.pane.tab";
	function sessionProps(ctx, sessionId, t) {
		return {
			sessionId,
			getWorkspacePath: () => ctx.get("workspaces", false)?.list.getSnapshot().items.find((item) => item.sessionIds?.includes(sessionId))?.path || ctx.get("sessions", false)?.list.getSnapshot().byId[sessionId]?.cwd,
			subscribeWorkspace: (listener) => {
				const workspaces = ctx.get("workspaces", false)?.list.subscribe(listener);
				const sessions = ctx.get("sessions", false)?.list.subscribe(listener);
				return () => {
					workspaces?.();
					sessions?.();
				};
			},
			async sendToSession(text) {
				const sessions = ctx.get("sessions", false);
				if (!sessions) throw new Error(t("message.rejected"));
				const result = asRecord(await sessions.using(sessionId, { source: "controllerOperation" }, (ref) => ref.binding.session.prompt([{
					type: "text",
					text
				}], "queue")));
				if (result?.ok === false) {
					const error = result.error;
					const message = typeof error === "string" ? error : asRecord(error)?.message;
					throw new Error(typeof message === "string" && message ? message : t("message.rejected"));
				}
			},
			messageRejected: () => t("message.rejected")
		};
	}
	function makeFactory() {
		return (require) => {
			const React = require("react");
			const RunnerTabBody = createRunnerTabBody({ React });
			function GuideIcon() {
				return React.createElement("svg", {
					width: 20,
					height: 20,
					viewBox: "0 0 24 24",
					fill: "none",
					stroke: "currentColor",
					strokeWidth: 1.7,
					strokeLinecap: "round",
					strokeLinejoin: "round",
					"aria-hidden": true
				}, React.createElement("rect", {
					x: 3,
					y: 4,
					width: 18,
					height: 13,
					rx: 2
				}), React.createElement("path", { d: "M8 21h8m-4-4v4M7 11h3l2-3 2 5 2-2h1" }));
			}
			return {
				name: PLUGIN_ID,
				inject: [
					"locale",
					"slots",
					"sidebarRightTabs",
					"sidebarRight"
				],
				apply(ctx) {
					const t = ctx.locale.bind(namespace);
					ctx.effect(() => ctx.locale.register(namespace, {
						zh,
						en
					}), "Zed Runner copy");
					ctx.effect(() => ctx.sidebarRightTabs.register({
						id: PLUGIN_ID,
						kind: TAB_KIND,
						multiple: false,
						keepMounted: true,
						priority: "extension",
						title: () => t("tab.title"),
						guide: [{
							id: "open",
							order: 35,
							title: () => t("guide.title"),
							description: () => t("guide.description"),
							icon: GuideIcon
						}]
					}), "Zed Runner tab");
					ctx.effect(() => {
						const style = document.createElement("style");
						style.textContent = `.${frameClass} { width: 100%; height: 100%; border: 0; display: block; }`;
						document.head.append(style);
						return () => style.remove();
					}, "Zed Runner iframe stylesheet");
					ctx.effect(() => ctx.slots.inject(slotName, () => ctx.slots.register({
						name: slotName,
						key: PLUGIN_ID,
						locale: namespace,
						inject: (sessionId) => sessionProps(ctx, sessionId, t)
					}, RunnerTabBody)), "Zed Runner tab body");
					ctx.inject?.(["shortcuts"], (scope) => {
						const shortcuts = scope.shortcuts;
						if (!shortcuts) return;
						const binding = {
							code: "KeyU",
							modifiers: ["primary", "shift"]
						};
						scope.effect(() => shortcuts.register({
							id: "zed-runner.open",
							label: () => t("guide.title"),
							defaults: {
								"web:macos": binding,
								"web:windows": binding,
								"web:linux": binding
							},
							regions: [
								"page",
								"editable",
								"terminal"
							],
							modals: [],
							resolve: ({ target: element }) => {
								const target = scope.sidebarRight.commandTarget(element);
								if (target === void 0) return {
									status: "blocked",
									reason: t("shortcut.error")
								};
								return {
									status: "handled",
									run: () => scope.sidebarRight.openTabFromTarget(TAB_KIND, target)
								};
							}
						}), "Zed Runner shortcut");
					});
				}
			};
		};
	}
	// src/client/index.ts
	window.__ModuleLoader__.load({
		id: PLUGIN_ID,
		factory: makeFactory()
	});
})();
