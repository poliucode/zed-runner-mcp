import { App } from "@modelcontextprotocol/ext-apps";
import type { MessageKey } from "./i18n";
import type { LogMode, LogReadResult, PanelScope, PanelSnapshot, ServiceAction, ServiceStatus } from "./types";

export interface SnapshotParams {
  scope: PanelScope;
  workspace_path?: string;
}

interface ServiceTarget {
  workspace_path: string;
  service_id: string;
}

interface LogParams extends ServiceTarget {
  run_id?: string;
  cursor?: number;
  tail_lines?: number;
  mode?: LogMode;
}

interface PanelHandlers {
  onInput(params: SnapshotParams): void;
  onSnapshot(snapshot: PanelSnapshot): void;
  onChange(): void;
  onError(error: unknown): void;
  onTeardown(): void;
}

export interface PanelTransport {
  readonly mode: "mcp-app" | "web" | "dsh";
  readonly canSendToChat: boolean;
  readonly canOpenLinks: boolean;
  readonly themeControlledByHost: boolean;
  readonly sessionExpired: boolean;
  connect(handlers: PanelHandlers): Promise<void>;
  getSnapshot(params: SnapshotParams): Promise<PanelSnapshot>;
  serviceAction(params: ServiceTarget & { action: ServiceAction; force?: boolean }):
    Promise<{ status: ServiceStatus }>;
  readLogs(params: LogParams): Promise<LogReadResult>;
  openInZed(path: string, line?: number): Promise<void>;
  openUrl(url: string): Promise<void>;
  sendToChat(text: string): Promise<boolean>;
}

type Translate = (key: MessageKey, values?: Record<string, string | number>) => string;
type HostContext = ReturnType<App["getHostContext"]>;

const routes = {
  snapshot: ["app_panel_snapshot", "snapshot"],
  action: ["app_service_action", "action"],
  logs: ["app_read_logs", "logs"],
  zed: ["app_open_in_zed", "open-zed"],
  url: ["app_open_url", "open-url"],
} as const;

function record(value: unknown): Record<string, unknown> | undefined {
  return value && typeof value === "object" && !Array.isArray(value)
    ? value as Record<string, unknown> : undefined;
}

function snapshotParams(scope: unknown, workspace: unknown): SnapshotParams {
  return {
    scope: scope === "all" ? "all" : "focused",
    ...(typeof workspace === "string" && workspace ? { workspace_path: workspace } : {}),
  };
}

function resultData(result: unknown, t: Translate): unknown {
  const response = record(result);
  const content = Array.isArray(response?.content) ? response.content : [];
  const texts = content.flatMap((block: unknown) => {
    const item = record(block);
    return item?.type === "text" && typeof item.text === "string" ? [item.text] : [];
  });
  if (response?.isError) throw new Error(texts.join("\n") || t("requestFailed"));
  if (response?.structuredContent !== undefined) return response.structuredContent;
  for (const text of texts) {
    try {
      return JSON.parse(text) as unknown;
    } catch {
      // Hosts may forward a human-readable summary without structured content.
    }
  }
}

function parseSnapshot(data: unknown): PanelSnapshot | undefined {
  const view = record(data);
  return typeof record(view?.daemon)?.pid === "number" && record(view?.summary) &&
    Array.isArray(view?.workspaces) ? data as PanelSnapshot : undefined;
}

export function setDocumentTheme(theme: "light" | "dark"): void {
  const root = document.documentElement;
  root.classList.toggle("light", theme === "light");
  root.classList.toggle("dark", theme === "dark");
  root.dataset.theme = theme;
}

abstract class RunnerTransport implements PanelTransport {
  abstract readonly mode: PanelTransport["mode"];
  abstract readonly canSendToChat: boolean;
  abstract readonly canOpenLinks: boolean;
  abstract readonly themeControlledByHost: boolean;
  sessionExpired = false;

  constructor(protected readonly t: Translate) {}

  abstract connect(handlers: PanelHandlers): Promise<void>;
  abstract openUrl(url: string): Promise<void>;
  abstract sendToChat(text: string): Promise<boolean>;

  protected abstract request<T>(route: keyof typeof routes, params: object): Promise<T>;

  async getSnapshot(params: SnapshotParams): Promise<PanelSnapshot> {
    const snapshot = parseSnapshot(await this.request("snapshot", params));
    if (!snapshot) throw new Error(this.t("invalidSnapshot"));
    return snapshot;
  }

  serviceAction(params: ServiceTarget & { action: ServiceAction; force?: boolean }):
    Promise<{ status: ServiceStatus }> {
    return this.request("action", params);
  }

  readLogs(params: LogParams): Promise<LogReadResult> {
    return this.request("logs", params);
  }

  async openInZed(path: string, line?: number): Promise<void> {
    await this.request("zed", { target_path: path, line });
  }

  protected validateUrl(url: string): void {
    if (/^https?:\/\//i.test(url) && !/[\s\p{Cc}\p{Cf}]/u.test(url) && URL.canParse(url)) {
      const parsed = new URL(url);
      if (parsed.hostname && parsed.port !== "0") return;
    }
    throw new Error(this.t("invalidUrl"));
  }
}

export class McpApp extends RunnerTransport {
  readonly mode = "mcp-app";
  readonly themeControlledByHost = true;
  canSendToChat = false;
  canOpenLinks = false;
  private readonly app = new App({ name: "Zed Runner", version: "0.2.0" }, {}, { autoResize: false });
  private resizeObserver?: ResizeObserver;

  async connect(handlers: PanelHandlers): Promise<void> {
    document.documentElement.dataset.transport = this.mode;
    this.app.ontoolinput = ({ arguments: args }) => {
      handlers.onInput(snapshotParams(args?.scope, args?.workspace_path));
    };
    this.app.ontoolresult = (result) => {
      try {
        const snapshot = parseSnapshot(resultData(result, this.t));
        if (snapshot) handlers.onSnapshot(snapshot);
      } catch (error) {
        handlers.onError(error);
      }
    };
    this.app.onhostcontextchanged = () => {
      this.applyHostContext(this.app.getHostContext());
      handlers.onChange();
    };
    this.app.onteardown = async () => {
      this.resizeObserver?.disconnect();
      handlers.onTeardown();
      return {};
    };
    await this.app.connect();
    this.applyHostContext(this.app.getHostContext());
    this.observeSize();
    handlers.onChange();
  }

  private observeSize(): void {
    // The SDK's default observer measures height by setting the root element's inline style.
    let lastWidth = 0;
    let lastHeight = 0;
    this.resizeObserver = new ResizeObserver(() => {
      const width = window.innerWidth;
      const height = Math.ceil(document.body.getBoundingClientRect().height);
      if (width === lastWidth && height === lastHeight) return;
      lastWidth = width;
      lastHeight = height;
      void this.app.sendSizeChanged({ width, height }).catch(() => {});
    });
    this.resizeObserver.observe(document.body);
  }

  private applyHostContext(context: HostContext): void {
    if (context?.theme) setDocumentTheme(context.theme);
    const sheet = document.querySelector("style")?.sheet;
    const rule = Array.from(sheet?.cssRules ?? []).find(
      (rule): rule is CSSStyleRule =>
        rule instanceof CSSStyleRule && rule.selectorText === ":root[data-host-context]",
    );
    if (rule) {
      // Use the bundled stylesheet for host variables and insets.
      document.documentElement.setAttribute("data-host-context", "");
      rule.style.cssText = "";
      for (const [name, value] of Object.entries(context?.styles?.variables ?? {})) {
        if (name.startsWith("--") && typeof value === "string") rule.style.setProperty(name, value);
      }
      for (const side of ["top", "right", "bottom", "left"] as const) {
        rule.style.setProperty("--safe-" + side, Math.max(0, context?.safeAreaInsets?.[side] ?? 0) + "px");
      }
    }
    const capabilities = this.app.getHostCapabilities();
    this.canOpenLinks = Boolean(capabilities?.openLinks);
    this.canSendToChat = Boolean(capabilities?.message);
  }

  protected async request<T>(route: keyof typeof routes, params: object): Promise<T> {
    const [name] = routes[route];
    const data = resultData(await this.app.callServerTool({ name, arguments: { ...params } }), this.t);
    if (data === undefined) throw new Error(this.t("missingData", { tool: name }));
    return data as T;
  }

  async openUrl(url: string): Promise<void> {
    this.validateUrl(url);
    if (this.canOpenLinks) {
      try {
        const result = await this.app.openLink({ url });
        if (!result.isError) return;
      } catch {
        // The runner can open the link when the host rejects the request.
      }
    }
    await this.request("url", { url });
  }

  async sendToChat(text: string): Promise<boolean> {
    if (!this.canSendToChat) return false;
    const result = await this.app.sendMessage({ role: "user", content: [{ type: "text", text }] });
    if (result.isError) throw new Error(this.t("messageRejected"));
    return true;
  }
}

export class HttpWeb extends RunnerTransport {
  readonly mode: "web" | "dsh";
  readonly canSendToChat: boolean;
  readonly themeControlledByHost: boolean;
  readonly canOpenLinks = true;
  private readonly apiBase = location.pathname.startsWith("/dsh-zed-runner/")
    ? "/dsh-zed-runner/api/" : "/ui/api/";
  private onChange?: () => void;
  private nextRequestId = 0;
  private readonly pendingMessages = new Map<string, (result?: Record<string, unknown>) => void>();

  constructor(t: Translate, bridge?: "dsh") {
    super(t);
    const embedded = bridge === "dsh" && window.parent !== window;
    this.mode = embedded ? "dsh" : "web";
    this.canSendToChat = embedded;
    this.themeControlledByHost = embedded;
  }

  async connect(handlers: PanelHandlers): Promise<void> {
    this.onChange = handlers.onChange;
    const params = new URLSearchParams(location.search);
    handlers.onInput(snapshotParams(params.get("scope"), params.get("workspace")));
    if (this.mode !== "dsh") return;

    window.addEventListener("message", (event: MessageEvent<unknown>) => {
      if (event.origin !== location.origin || event.source !== window.parent) return;
      const data = record(event.data);
      if (data?.type === "dsh-zed-runner:context") {
        if (data.theme === "light" || data.theme === "dark") setDocumentTheme(data.theme);
        if (typeof data.workspacePath === "string" && data.workspacePath.length > 0) {
          handlers.onInput({ scope: "focused", workspace_path: data.workspacePath });
        }
        handlers.onChange();
      } else if (data?.type === "dsh-zed-runner:send-message-result" && typeof data.requestId === "string") {
        this.pendingMessages.get(data.requestId)?.(data);
      }
    });
    window.parent.postMessage({ type: "dsh-zed-runner:ready" }, location.origin);
  }

  async getSnapshot(params: SnapshotParams): Promise<PanelSnapshot> {
    const url = new URL(location.href);
    const query = new URLSearchParams({ scope: params.scope });
    if (url.searchParams.get("bridge") === "dsh") query.set("bridge", "dsh");
    if (params.workspace_path) query.set("workspace", params.workspace_path);
    url.search = query.toString();
    if (url.search !== location.search) history.replaceState(history.state, "", url);
    return super.getSnapshot(params);
  }

  protected async request<T>(route: keyof typeof routes, params: object): Promise<T> {
    const response = await fetch(this.apiBase + routes[route][1], {
      method: "POST",
      credentials: "same-origin",
      headers: { "Content-Type": "application/json", "X-Zed-Runner-UI": "1" },
      body: JSON.stringify(params),
    });
    if (response.status === 401 && this.apiBase === "/ui/api/") {
      this.sessionExpired = true;
      this.onChange?.();
      throw new Error(this.t("sessionExpired"));
    }
    const data: unknown = await response.json();
    if (!response.ok) {
      const detail = record(data)?.detail;
      throw new Error(typeof detail === "string" ? detail : this.t("requestFailed"));
    }
    this.sessionExpired = false;
    return data as T;
  }

  async openUrl(url: string): Promise<void> {
    this.validateUrl(url);
    if (this.mode === "dsh") {
      await this.request("url", { url });
      return;
    }
    let tab: Window | null = null;
    try {
      // A noopener window.open returns null even when a tab opens successfully.
      tab = window.open("about:blank", "_blank");
      if (tab) {
        tab.opener = null;
        const link = tab.document.createElement("a");
        link.href = url;
        link.referrerPolicy = "no-referrer";
        link.rel = "noreferrer";
        tab.document.body.append(link);
        link.click();
        return;
      }
    } catch {
      tab?.close();
    }
    await this.request("url", { url });
  }

  async sendToChat(text: string): Promise<boolean> {
    if (!this.canSendToChat) return false;
    const requestId = crypto.randomUUID?.() ?? `${performance.timeOrigin}-${++this.nextRequestId}`;
    return new Promise<boolean>((resolve, reject) => {
      const complete = (result?: Record<string, unknown>) => {
        window.clearTimeout(timeout);
        this.pendingMessages.delete(requestId);
        if (result?.ok === true) resolve(true);
        else reject(new Error(typeof result?.error === "string" && result.error || this.t("messageRejected")));
      };
      const timeout = window.setTimeout(complete, 15_000);
      this.pendingMessages.set(requestId, complete);
      try {
        window.parent.postMessage({ type: "dsh-zed-runner:send-message", requestId, text }, location.origin);
      } catch {
        complete();
      }
    });
  }
}

export function createPanelTransport(t: Translate): PanelTransport {
  const loopback = /^127(?:\.\d{1,3}){3}$/.test(location.hostname) ||
    ["localhost", "[::1]"].includes(location.hostname);
  const loopbackHttp = loopback && (location.protocol === "http:" || location.protocol === "https:");
  const wantsDsh = new URLSearchParams(location.search).get("bridge") === "dsh";
  const isDsh = location.pathname.endsWith("/dsh-zed-runner/panel") || (loopbackHttp && wantsDsh);
  if (isDsh) return new HttpWeb(t, "dsh");
  const isWeb = location.protocol === "http:" && location.pathname === "/ui" &&
    ["127.0.0.1", "localhost"].includes(location.hostname);
  return isWeb ? new HttpWeb(t) : new McpApp(t);
}
