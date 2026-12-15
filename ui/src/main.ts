import { App, applyDocumentTheme, applyHostStyleVariables } from "@modelcontextprotocol/ext-apps";
import { createIcon, type IconName } from "./icons";
import { defaultLocale, setDocumentLanguage, translate, type Locale, type MessageKey } from "./i18n";
import type {
  LogMode, LogReadResult, PanelSnapshot, PanelWorkspaceSnapshot, ServiceAction,
  ServiceRuntimeState, ServiceStatus,
} from "./types";
import "./styles.css";

const app = new App({ name: "Zed Runner", version: "0.2.0" }, {});
type HostContext = NonNullable<ReturnType<App["getHostContext"]>>;
type QuickFilter = "running" | "starting" | "failed" | "stopped";

function byId<T extends HTMLElement>(id: string): T {
  const element = document.getElementById(id);
  if (!element) throw new Error("Missing panel element " + id);
  return element as T;
}

const daemonBadge = byId("daemon-status");
const daemonLabel = byId("daemon-label");
const localeButton = byId<HTMLButtonElement>("locale-toggle");
const workspaceSelect = byId<HTMLSelectElement>("workspace");
const serviceSearch = byId<HTMLInputElement>("search");
const refreshButton = byId<HTMLButtonElement>("refresh");
const workspacesView = byId("workspaces");
const portCount = byId("port-count");
const chips = Array.from(document.querySelectorAll<HTMLButtonElement>("[data-filter]"));
const drawerView = byId("logs");
const logTitle = byId("log-title");
const logOutput = byId("log-output");
const logFilter = byId<HTMLInputElement>("log-filter");
const expandButton = byId<HTMLButtonElement>("expand-logs");
const rawButton = byId<HTMLButtonElement>("raw-logs");
const errorsButton = byId<HTMLButtonElement>("error-logs");
const openLogButton = byId<HTMLButtonElement>("open-log");
const chatButton = byId<HTMLButtonElement>("chat-errors");
const toastView = byId("toast");

const activeStatuses = new Set<ServiceStatus>(["starting", "running", "ready", "stopping"]);
const statusGroups: Record<QuickFilter, ServiceStatus[]> = {
  running: ["ready", "running"], starting: ["starting"], failed: ["failed"], stopped: ["stopped"],
};
const pulseStatuses = new Set<ServiceStatus>(["ready", "running", "starting"]);
const actionIcons: Record<ServiceAction, IconName> = {
  start: "play", debug: "bug", restart: "rotateCw", stop: "square",
};
const pendingLabels: Record<ServiceAction, MessageKey> = {
  start: "pendingStart", debug: "pendingDebug", restart: "pendingRestart", stop: "pendingStop",
};
const pending = new Map<string, ServiceAction>();
const copied = new Map<string, number>();

interface Selection {
  workspacePath: string;
  serviceId: string;
  label: string;
}
interface LogDrawer extends Selection {
  mode: LogMode;
  runId?: string;
  cursor?: number;
  path?: string;
  lines: string[];
  error?: string;
  loading: boolean;
}

let locale = defaultLocale;
let connectionError: string | undefined;
let refreshing = false;
let logExpanded = false;
let previousLogLines: string[] | undefined;
let previousLogQuery = "";
let previousLogMessage = "";
let snapshot: PanelSnapshot | undefined;
let workspaceScope: string | undefined;
let selectedWorkspace = "";
let quickFilter: QuickFilter | undefined;
let drawer: LogDrawer | undefined;
let canOpenLinks = false;
let canMessage = false;
let connected = false;
let disposed = false;
let sending = false;
let fastUntil = 0;
let timer: number | undefined;
let toastTimer: number | undefined;
let refreshTask: Promise<void> | undefined;
let workspaceOptionsKey = "";
let serviceViewKey = "";

function element<K extends keyof HTMLElementTagNameMap>(
  tag: K, className = "", text = "",
): HTMLElementTagNameMap[K] {
  const node = document.createElement(tag);
  node.className = className;
  node.textContent = text;
  return node;
}

function t(key: MessageKey, values?: Record<string, string | number>): string {
  return translate(locale, key, values);
}

function button(
  label: string, onClick: () => void, className = "", icon?: IconName,
): HTMLButtonElement {
  const node = element("button", className);
  node.type = "button";
  buttonContent(node, label, icon);
  node.addEventListener("click", onClick);
  return node;
}

function buttonContent(node: HTMLButtonElement, label: string, icon?: IconName): void {
  if (node.dataset.buttonLabel === label && node.dataset.buttonIcon === icon) return;
  node.dataset.buttonLabel = label;
  if (icon) {
    node.dataset.buttonIcon = icon;
    node.replaceChildren(createIcon(icon), element("span", "", label));
  } else {
    delete node.dataset.buttonIcon;
    node.textContent = label;
  }
}

function badge(label: string, classes = "", title = ""): HTMLElement {
  const node = element("span", "badge " + classes, label);
  if (title) node.title = title;
  return node;
}

function errorText(error: unknown): string {
  return error instanceof Error ? error.message : String(error);
}

function toast(message: string, error = false): void {
  if (disposed) return;
  window.clearTimeout(toastTimer);
  toastView.replaceChildren(createIcon(error ? "alertTriangle" : "check"), element("span", "", message));
  toastView.classList.toggle("is-error", error);
  toastView.hidden = false;
  toastTimer = window.setTimeout(() => { toastView.hidden = true; }, 3600);
}

function report(error: unknown): void {
  toast(errorText(error), true);
}

function record(value: unknown): Record<string, unknown> | undefined {
  return value && typeof value === "object" && !Array.isArray(value)
    ? value as Record<string, unknown> : undefined;
}

function resultData(result: unknown): unknown {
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

async function callTool<T>(
  name: string, args: Record<string, unknown> = {},
): Promise<T> {
  const data = resultData(await app.callServerTool({ name, arguments: args }));
  if (data === undefined) throw new Error(t("missingData", { tool: name }));
  return data as T;
}

function acceptSnapshot(data: unknown): boolean {
  const view = record(data);
  const daemon = record(view?.daemon);
  if (typeof daemon?.pid !== "number" || !record(view?.summary) ||
      !Array.isArray(view?.workspaces)) return false;
  snapshot = data as PanelSnapshot;
  connectionError = undefined;
  renderPanel();
  return true;
}

function showConnectionError(error: unknown): void {
  connectionError = errorText(error);
  renderPanel();
}

function renderTopBar(): void {
  const state = connectionError !== undefined ? "unavailable" : snapshot ? "online" : "connecting";
  daemonBadge.className = "daemon-status is-" + state;
  daemonLabel.textContent = connectionError !== undefined ? t("unavailable")
    : snapshot ? t("online", { pid: snapshot.daemon.pid }) : t("connecting");
  if (connectionError !== undefined) daemonBadge.title = connectionError;
  else daemonBadge.removeAttribute("title");
  const ports = snapshot?.summary.listening_ports_total ?? "—";
  portCount.textContent = t(ports === 1 ? "singlePort" : "portSummary", { n: ports });

  const refreshLabel = t(refreshing ? "refreshing" : "refresh");
  refreshButton.disabled = !connected || refreshing;
  refreshButton.classList.toggle("is-spinning", refreshing);
  refreshButton.title = refreshLabel;
  refreshButton.setAttribute("aria-label", refreshLabel);
  refreshButton.setAttribute("aria-busy", String(refreshing));
}

function localizeChrome(newLocale: Locale): void {
  locale = newLocale;
  setDocumentLanguage(locale);
  for (const element of Array.from(document.querySelectorAll<HTMLElement>("[data-i18n]"))) {
    element.textContent = t(element.dataset.i18n as MessageKey);
  }
  for (const [marker, attribute] of [
    ["data-aria", "aria-label"], ["data-title", "title"], ["data-placeholder", "placeholder"],
  ]) {
    for (const element of Array.from(document.querySelectorAll("[" + marker + "]"))) {
      element.setAttribute(attribute, t(element.getAttribute(marker) as MessageKey));
    }
  }
  localeButton.textContent = t("localeToggle");
  localeButton.title = t("switchLanguage");
  localeButton.setAttribute("aria-label", t("switchLanguage"));
  localeButton.setAttribute("lang", locale === "zh" ? "en" : "zh-CN");
  renderPanel();
}

function serviceKey(workspacePath: string, serviceId: string): string {
  return JSON.stringify([workspacePath, serviceId]);
}

function describePort(port: ServiceRuntimeState["listening_ports"][number]): string {
  const address = port.host.includes(":") ? "[" + port.host + "]" : port.host;
  return [address + ":" + port.port, port.pid != null ? t("pid", { pid: port.pid }) : "",
    port.process_name].filter(Boolean).join(" · ");
}

function portRow(service: ServiceRuntimeState): HTMLElement {
  const row = element("div", "pills");
  const observed = new Set<number>();
  for (const port of service.listening_ports) {
    observed.add(port.port);
    const debug = port.role === "debug";
    const item = badge(":" + port.port + " " + t(debug ? "debugPort" : "listening"),
      debug ? "port-debug" : "port-live", describePort(port));
    item.prepend(element("span", "status-dot"));
    row.append(item);
  }
  const configured = new Set(service.spec.ports);
  const readyPort = service.spec.ready_check?.tcp_port;
  if (readyPort != null) configured.add(readyPort);
  for (const port of configured) {
    if (!observed.has(port)) row.append(badge(":" + port + " " + t("configured"), "port-configured"));
  }
  if (service.port_conflicts.length) {
    const details = service.port_conflicts.map((conflict) => [
      ":" + conflict.port, conflict.host, conflict.pid != null ? t("pid", { pid: conflict.pid }) : "",
      conflict.name,
    ].filter(Boolean).join(" · "));
    const conflict = badge(t("portConflict"), "status-failed", details.join("\n"));
    conflict.prepend(createIcon("alertTriangle"));
    row.append(conflict);
  }
  return row;
}

function copyButtonLabel(control: HTMLButtonElement, url: string, confirmed: boolean): void {
  buttonContent(control, t(confirmed ? "copied" : "copy"), confirmed ? "check" : "copy");
  control.classList.toggle("is-copied", confirmed);
  control.setAttribute("aria-label", confirmed ? t("copied") : t("copyUrl", { url }));
}

function endpointRows(selection: Selection, service: ServiceRuntimeState): HTMLElement {
  const list = element("ul", "urls");
  for (const endpoint of service.endpoints) {
    const row = element("li", "url-row");
    const label = endpoint.label === "Service" ? t("serviceAddress")
      : endpoint.label === "Health" ? t("healthAddress")
      : endpoint.label === "Detected" ? t("detectedAddress") : endpoint.label;
    const href = button(endpoint.url, () => { void openUrl(endpoint.url).catch(report); },
      endpoint.live ? "url" : "url is-idle", "globe");
    href.lastElementChild?.classList.add("url-text");
    href.append(createIcon("externalLink", "url-arrow"));
    href.title = t("openUrl", { label });
    const key = JSON.stringify([selection.workspacePath, selection.serviceId, endpoint.url]);
    const copy = button("", () => { void copyUrl(endpoint.url, key).catch(report); }, "copy");
    copy.dataset.copyKey = key;
    copyButtonLabel(copy, endpoint.url, copied.has(key));
    row.append(href, copy);
    list.append(row);
  }
  return list;
}

function serviceCard(
  workspace: PanelWorkspaceSnapshot, service: ServiceRuntimeState,
): HTMLElement {
  const { spec, status } = service;
  const selection = {
    workspacePath: workspace.workspace_path, serviceId: spec.id, label: spec.label,
  };
  const key = serviceKey(selection.workspacePath, selection.serviceId);
  const drawerOpen = drawer !== undefined && serviceKey(drawer.workspacePath, drawer.serviceId) === key;
  const run = service.current_run ?? service.last_run;

  const card = element("article", "service-card card-" + status);
  card.classList.toggle("card-view-only", status === "stopped" && !spec.allow_agent_control);
  card.dataset.serviceKey = key;

  const header = element("div", "service-header");
  const identity = element("div", "service-identity");
  const title = element("div", "service-title");
  const dotClasses = "status-dot" + (pulseStatuses.has(status) ? " pulse-dot" : "");
  title.append(element("span", dotClasses), element("h3", "", spec.label));
  identity.append(title, element("code", "service-id", spec.id));
  header.append(identity, badge(t(status), "service-state status-" + status));
  card.append(header);

  if (run) {
    const info = element("div", "run-details");
    info.append(element("span", run.mode === "debug" ? "mode-debug" : "",
      t(run.mode === "debug" ? "debugMode" : "runMode")));
    if (service.current_run && run.pid != null) {
      info.append(element("span", "", t("pid", { pid: run.pid })));
    }
    if (service.current_run) {
      const uptime = element("span");
      uptime.dataset.startedAt = run.started_at;
      info.append(uptime);
    }
    info.append(element("span", "", t("caller", { caller: run.caller })));
    card.append(info);
  }

  if (status === "failed" || run?.error) {
    const error = run?.error || (run?.exit_code != null
      ? t("promptExit", { value: run.exit_code }) : t("serviceError"));
    const callout = element("div", "error-callout");
    const summary = element("p", "error-summary", error);
    summary.title = error;
    callout.append(createIcon("alertTriangle"), summary,
      button(t("seeError"), () => openDrawer(selection, "errors"), "error-link"));
    card.append(callout);
  }

  const ports = portRow(service);
  if (ports.childElementCount || service.endpoints.length) {
    const inset = element("div", "service-inset");
    if (ports.childElementCount) {
      const portGroup = element("div", "port-group");
      portGroup.append(element("span", "port-label", t("portsLabel")), ports);
      inset.append(portGroup);
    }
    if (service.endpoints.length) inset.append(endpointRows(selection, service));
    card.append(inset);
  }

  const controls = element("div", "service-actions");
  const inFlight = pending.get(key);
  const restricted = snapshot?.read_only ? "readOnly" : !spec.allow_agent_control ? "viewOnly" : null;
  if (restricted) {
    const lock = badge(t(restricted), "restriction", t(restricted === "readOnly" ? "readOnlyHint" : "viewOnlyHint"));
    lock.prepend(createIcon("lock"));
    controls.append(lock);
  } else if (inFlight) {
    const progress = badge(t(pendingLabels[inFlight]), "status-starting action-pending");
    progress.prepend(createIcon("refresh", "spin-icon"));
    controls.append(progress);
  } else {
    const mutations: ServiceAction[] = [];
    if (status === "stopped" || status === "failed") {
      mutations.push("start");
      if (spec.debug) mutations.push("debug");
    } else if (status !== "stopping") {
      mutations.push("restart", "stop");
      if (spec.debug && service.current_run?.mode === "run") mutations.push("debug");
    }
    for (const action of mutations) {
      controls.append(button(t(action), () => { void serviceAction(selection, action); },
        "action-button action-" + action, actionIcons[action]));
    }
  }

  const logs = button(t("logs"), () => {
    if (drawerOpen) closeDrawer();
    else openDrawer(selection, "raw");
  }, "logs-button" + (drawerOpen ? " is-active" : ""), "terminal");
  logs.setAttribute("aria-controls", "logs");
  logs.setAttribute("aria-expanded", String(drawerOpen));
  controls.append(logs);
  card.append(controls);
  return card;
}

function updateUptimes(): void {
  const now = Date.now();
  for (const node of Array.from(workspacesView.querySelectorAll<HTMLElement>("[data-started-at]"))) {
    const start = Date.parse(node.dataset.startedAt ?? "");
    if (!Number.isFinite(start)) continue;
    const seconds = Math.max(0, Math.floor((now - start) / 1000));
    const hours = Math.floor(seconds / 3600);
    const minutes = Math.floor(seconds / 60) % 60;
    const time = hours ? hours + "h " + minutes + "m" :
      minutes ? minutes + "m " + seconds % 60 + "s" : seconds + "s";
    node.textContent = t("uptime", { uptime: time });
  }
}

function renderPanel(): void {
  renderTopBar();
  if (!snapshot) {
    const state = connectionError !== undefined ? "unavailable" : "loading";
    const message = element("p", "empty", t(state));
    if (connectionError !== undefined) message.title = connectionError;
    message.prepend(createIcon(state === "loading" ? "activity" : "alertTriangle"));
    workspacesView.replaceChildren(message);
    return;
  }
  const current = snapshot;
  const choices = current.workspaces.map((ws) => [ws.workspace_path, ws.name]);
  const optionsKey = JSON.stringify([locale, choices]);
  if (optionsKey !== workspaceOptionsKey) {
    workspaceOptionsKey = optionsKey;
    workspaceSelect.replaceChildren(new Option(t("allWorkspaces"), ""));
    for (const [path, name] of choices) {
      const option = new Option(name, path);
      option.title = path;
      workspaceSelect.add(option);
    }
  }
  workspaceSelect.value = choices.some(([path]) => path === selectedWorkspace)
    ? selectedWorkspace : "";

  for (const chip of chips) {
    const filter = chip.dataset.filter as QuickFilter;
    const count = statusGroups[filter].reduce((sum, status) => sum + current.summary[status], 0);
    const number = chip.querySelector("strong");
    if (number) number.textContent = String(count);
    chip.setAttribute("aria-pressed", String(quickFilter === filter));
  }

  const query = serviceSearch.value.trim().toLowerCase();
  const visible = current.workspaces.flatMap((workspace) => {
    if (workspaceSelect.value && workspace.workspace_path !== workspaceSelect.value) return [];
    const services = workspace.services.filter((service) =>
      (!quickFilter || statusGroups[quickFilter].includes(service.status)) &&
      (!query || [service.spec.label, service.spec.id, workspace.name, workspace.workspace_path,
        ...service.endpoints.map(({ url }) => url)].some((value) => value.toLowerCase().includes(query))),
    );
    const active = workspace.services.filter(({ status }) => statusGroups.running.includes(status)).length;
    return services.length ? [{ ...workspace, services, total: workspace.services.length, active }] : [];
  });
  const openKey = drawer && serviceKey(drawer.workspacePath, drawer.serviceId);
  const viewKey = JSON.stringify([
    locale, visible, current.read_only, [...pending], openKey, query, quickFilter, workspaceSelect.value,
  ]);
  if (viewKey !== serviceViewKey) {
    serviceViewKey = viewKey;
    const fragments = visible.map((workspace) => {
      const section = element("section", "workspace");
      const header = element("div", "workspace-header");
      const identity = element("div", "workspace-identity");
      const name = element("h2", "", workspace.name);
      name.title = workspace.workspace_path;
      const counts = element("div", "workspace-counts");
      counts.append(badge(t(workspace.total === 1 ? "workspaceService" : "workspaceServices",
        { total: workspace.total }), "workspace-count"));
      if (workspace.active) {
        counts.append(badge(t("workspaceActive", { active: workspace.active }), "workspace-live"));
      }
      const nameAndCounts = element("div", "workspace-title");
      nameAndCounts.append(name, counts);
      identity.append(createIcon("folder", "workspace-icon"), nameAndCounts);
      header.append(identity, button(t("openZed"), () => { void openInZed(workspace.workspace_path); },
        "workspace-open", "externalLink"));
      const grid = element("div", "service-grid");
      grid.append(...workspace.services.map((service) => serviceCard(workspace, service)));
      section.append(header, grid);
      return section;
    });
    if (fragments.length) {
      workspacesView.replaceChildren(...fragments);
    } else {
      const filtered = Boolean(query || quickFilter || workspaceSelect.value);
      const empty = element("p", "empty", t(filtered ? "noMatches" : "noServices"));
      empty.prepend(createIcon(filtered ? "search" : "layers"));
      workspacesView.replaceChildren(empty);
    }
  }

  updateUptimes();
  syncDrawer();
  renderDrawer();
}

async function openUrl(url: string): Promise<void> {
  if (!/^https?:\/\//i.test(url) || !URL.canParse(url)) {
    throw new Error(t("invalidUrl"));
  }
  if (canOpenLinks) {
    try {
      const result = await app.openLink({ url });
      if (!result.isError) return;
    } catch {
      // The desktop runner can open the link when the host rejects this request.
    }
  }
  await callTool("app_open_url", { url });
}

async function openInZed(path: string): Promise<void> {
  try {
    await callTool("app_open_in_zed", { target_path: path });
  } catch (error) {
    report(error);
  }
}

async function copyUrl(url: string, key: string): Promise<void> {
  try {
    await navigator.clipboard.writeText(url);
  } catch {
    const input = element("textarea", "clipboard-copy");
    input.value = url;
    const focused = document.activeElement;
    document.body.append(input);
    input.select();
    try {
      if (!document.execCommand("copy")) throw new Error(t("clipboardUnavailable"));
    } finally {
      input.remove();
      if (focused instanceof HTMLElement) focused.focus();
    }
  }
  if (disposed) return;
  const updateCopyButton = (confirmed: boolean) => {
    const controls = Array.from(workspacesView.querySelectorAll<HTMLButtonElement>("[data-copy-key]"));
    const control = controls.find((item) => item.dataset.copyKey === key);
    if (control) copyButtonLabel(control, url, confirmed);
  };
  window.clearTimeout(copied.get(key));
  copied.set(key, window.setTimeout(() => {
    copied.delete(key);
    updateCopyButton(false);
  }, 1500));
  updateCopyButton(true);
  toast(t("urlCopied"));
}

function serviceArguments(selection: Selection): Record<string, string> {
  return { workspace_path: selection.workspacePath, service_id: selection.serviceId };
}

async function serviceAction(selection: Selection, action: ServiceAction): Promise<void> {
  const key = serviceKey(selection.workspacePath, selection.serviceId);
  if (pending.has(key)) return;
  pending.set(key, action);
  renderPanel();
  schedulePoll();
  try {
    const result = await callTool<{ status: ServiceStatus }>(
      "app_service_action", { ...serviceArguments(selection), action },
    );
    if (result.status === "failed") toast(t("serviceFailed", { label: selection.label }), true);
  } catch (error) {
    report(error);
  } finally {
    fastUntil = Date.now() + 6000;
    if (refreshTask) await refreshTask;
    await refresh();
    pending.delete(key);
    renderPanel();
  }
}

function selectedService(selection: Selection): ServiceRuntimeState | undefined {
  return snapshot?.workspaces.find((ws) => ws.workspace_path === selection.workspacePath)
    ?.services.find((service) => service.spec.id === selection.serviceId);
}

function resetDrawer(selection: Selection, mode: LogMode, runId?: string): LogDrawer {
  return { workspacePath: selection.workspacePath, serviceId: selection.serviceId,
    label: selection.label, mode, runId, lines: [], loading: false };
}

function openDrawer(selection: Selection, mode: LogMode): void {
  if (drawer?.workspacePath !== selection.workspacePath || drawer.serviceId !== selection.serviceId) {
    logFilter.value = "";
  }
  const service = selectedService(selection);
  drawer = resetDrawer(selection, mode, (service?.current_run ?? service?.last_run)?.run_id);
  renderPanel();
  logTitle.focus();
  void readDrawer();
  schedulePoll();
}

function closeDrawer(): void {
  if (!drawer) return;
  const key = serviceKey(drawer.workspacePath, drawer.serviceId);
  drawer = undefined;
  renderPanel();
  const cards = Array.from(workspacesView.querySelectorAll<HTMLElement>("[data-service-key]"));
  const card = cards.find((item) => item.dataset.serviceKey === key);
  (card?.querySelector<HTMLButtonElement>(".logs-button") ?? serviceSearch).focus();
  schedulePoll();
}

function syncDrawer(): void {
  if (!drawer) return;
  const service = selectedService(drawer);
  const runId = (service?.current_run ?? service?.last_run)?.run_id;
  if (runId && runId !== drawer.runId) drawer = resetDrawer(drawer, drawer.mode, runId);
}

const errorLine = /\b(?:ERROR|FATAL|\w*Exception|Traceback|FAILED|BUILD FAILURE)\b|\bCaused by:/i;
const warnLine = /\bWARN(?:ING)?\b/i;

function renderLogLine(text: string, pattern: RegExp | undefined): HTMLElement {
  const severity = errorLine.test(text) ? " log-line-error" : warnLine.test(text) ? " log-line-warn" : "";
  const line = element("div", "log-line" + severity);
  if (!pattern) {
    line.textContent = text;
    return line;
  }
  let offset = 0;
  for (const match of text.matchAll(pattern)) {
    line.append(text.slice(offset, match.index), element("mark", "", match[0]));
    offset = match.index + match[0].length;
  }
  line.append(text.slice(offset));
  return line;
}

function renderDrawer(): void {
  drawerView.hidden = !drawer;
  chatButton.hidden = !canMessage;
  chatButton.disabled = sending;
  buttonContent(chatButton, t(sending ? "sending" : "sendErrors"), "sparkles");
  if (!drawer) return;
  const service = selectedService(drawer);
  const run = service?.current_run ?? service?.last_run;
  logTitle.textContent = drawer.label;
  logTitle.title = drawer.label;
  drawerView.classList.toggle("is-expanded", logExpanded);
  expandButton.setAttribute("aria-pressed", String(logExpanded));
  const heightLabel = t(logExpanded ? "collapse" : "expand");
  buttonContent(expandButton, heightLabel, logExpanded ? "minimize" : "maximize");
  expandButton.title = heightLabel;
  expandButton.setAttribute("aria-label", heightLabel);
  rawButton.setAttribute("aria-pressed", String(drawer.mode === "raw"));
  errorsButton.setAttribute("aria-pressed", String(drawer.mode === "errors"));
  openLogButton.disabled = !(run?.mirror_log_path || run?.log_path || drawer.path);

  const query = logFilter.value.trim();
  const escaped = query.replace(/[.*+?^$(){}|[\]\\]/g, "\\$&");
  const matcher = query ? new RegExp(escaped, "iu") : undefined;
  const visible = matcher ? drawer.lines.filter((line) => matcher.test(line)) : drawer.lines;
  const message = drawer.error || (visible.length ? "" :
    drawer.loading && !drawer.lines.length ? t("readingLogs") :
    query ? t("noLogMatches") : t(drawer.mode === "errors" ? "emptyErrors" : "emptyLogs"));
  if (previousLogLines === drawer.lines && previousLogQuery === query && previousLogMessage === message) return;

  const follow = logOutput.scrollHeight - logOutput.scrollTop - logOutput.clientHeight < 24;
  if (message) {
    logOutput.replaceChildren(element("div", drawer.error ? "log-message is-error" : "log-message", message));
  } else {
    const pattern = query ? new RegExp(escaped, "giu") : undefined;
    logOutput.replaceChildren(...visible.map((line) => renderLogLine(line, pattern)));
  }
  previousLogLines = drawer.lines;
  previousLogQuery = query;
  previousLogMessage = message;
  if (follow) logOutput.scrollTop = logOutput.scrollHeight;
}

async function readDrawer(): Promise<void> {
  const target = drawer;
  if (!target || target.loading || !connected || document.hidden || disposed) return;
  target.loading = true;
  renderDrawer();
  try {
    const page = await callTool<LogReadResult>("app_read_logs", {
      ...serviceArguments(target), run_id: target.runId ?? "current",
      cursor: target.cursor, mode: target.mode,
    });
    if (target !== drawer || disposed) return;
    const runChanged = target.runId !== undefined && target.runId !== page.run_id;
    if (runChanged || page.lines.length) {
      const previous = runChanged ? [] : target.lines;
      target.lines = previous.concat(page.lines).slice(-1500);
    }
    target.runId = page.run_id;
    target.cursor = page.next_cursor;
    target.path = page.log_path;
    delete target.error;
  } catch (error) {
    target.error = errorText(error);
  } finally {
    target.loading = false;
    if (target === drawer && !disposed) renderDrawer();
  }
}

function setLogMode(mode: LogMode): void {
  if (!drawer || drawer.mode === mode) return;
  drawer = resetDrawer(drawer, mode, drawer.runId);
  renderDrawer();
  void readDrawer();
}

async function sendErrors(): Promise<void> {
  if (!drawer || !canMessage || sending) return;
  const service = selectedService(drawer);
  const run = service?.current_run ?? service?.last_run;
  const args = { ...serviceArguments(drawer), run_id: run?.run_id ?? drawer.runId ?? "current" };
  const workspacePath = drawer.workspacePath;
  const label = drawer.label;
  const serviceId = drawer.serviceId;
  const promptLocale = locale;
  const prompt = (key: MessageKey, value?: string | number) =>
    translate(promptLocale, key, value === undefined ? undefined : { value });
  sending = true;
  renderDrawer();
  try {
    let logs = await callTool<LogReadResult>("app_read_logs", { ...args, mode: "errors", tail_lines: 80 });
    if (!logs.text.trim()) {
      logs = await callTool<LogReadResult>("app_read_logs", { ...args, mode: "raw", tail_lines: 60 });
    }
    if (disposed || !canMessage) return;
    const ports = service?.listening_ports.map(describePort).join(", ");
    const urls = service?.endpoints.map((endpoint) => endpoint.url).join(", ");
    const text = [
      prompt("promptIntro"),
      "",
      prompt("promptWorkspace", workspacePath),
      prompt("promptService", label + " (" + serviceId + ")"),
      prompt("promptStatus", prompt(service?.status ?? "unknown")),
      prompt("promptExit", run?.exit_code ?? prompt("notAvailable")),
      prompt("promptError", run?.error ?? prompt("noneReported")),
      prompt("promptPorts", ports || prompt("noneDetected")),
      prompt("promptUrls", urls || prompt("noneDetected")),
      "",
      prompt("promptLogs"),
      ...(logs.text.trim() ? logs.text.split("\n").map((line) => "    " + line) : ["    " + prompt("emptyLogs")]),
    ].join("\n");
    const result = await app.sendMessage({ role: "user", content: [{ type: "text", text }] });
    if (result.isError) throw new Error(t("messageRejected"));
    toast(t("sent"));
  } catch (error) {
    report(error);
  } finally {
    sending = false;
    if (!disposed) renderDrawer();
  }
}

function applyHostContext(ctx?: HostContext): void {
  if (ctx?.theme) {
    applyDocumentTheme(ctx.theme);
    document.documentElement.classList.toggle("dark", ctx.theme === "dark");
    document.documentElement.classList.toggle("light", ctx.theme === "light");
  }
  if (ctx?.styles?.variables) applyHostStyleVariables(ctx.styles.variables);
  const insets = ctx?.safeAreaInsets;
  if (insets) {
    for (const side of ["top", "right", "bottom", "left"] as const) {
      document.documentElement.style.setProperty("--safe-" + side, Math.max(0, insets[side] ?? 0) + "px");
    }
  }
  const capabilities = app.getHostCapabilities();
  canOpenLinks = Boolean(capabilities?.openLinks);
  canMessage = Boolean(capabilities?.message);
  renderDrawer();
}

function schedulePoll(): void {
  window.clearTimeout(timer);
  if (!connected || document.hidden || disposed) return;
  const transitioning = snapshot?.workspaces.some((workspace) => workspace.services.some(
    (service) => service.status === "starting" || service.status === "stopping",
  ));
  const drawerStatus = drawer ? selectedService(drawer)?.status : undefined;
  const fast = transitioning || pending.size > 0 || Date.now() < fastUntil ||
    (drawerStatus !== undefined && activeStatuses.has(drawerStatus));
  timer = window.setTimeout(() => { void refresh(); }, fast ? 1500 : 4000);
}

function refresh(): Promise<void> {
  if (!connected || document.hidden || disposed) return Promise.resolve();
  if (refreshTask) return refreshTask;
  window.clearTimeout(timer);
  refreshing = true;
  renderTopBar();
  refreshTask = (async () => {
    try {
      const data = await callTool("app_panel_snapshot", workspaceScope ? { workspace_path: workspaceScope } : {});
      if (!disposed && !acceptSnapshot(data)) throw new Error(t("invalidSnapshot"));
    } catch (error) {
      if (!disposed) showConnectionError(error);
    }
    await readDrawer();
  })().finally(() => {
    refreshTask = undefined;
    refreshing = false;
    if (!disposed) renderTopBar();
    schedulePoll();
  });
  return refreshTask;
}

function visibilityChanged(): void {
  if (document.hidden) window.clearTimeout(timer);
  else void refresh();
}

for (const placeholder of Array.from(document.querySelectorAll<HTMLElement>("[data-icon]"))) {
  const icon = createIcon(placeholder.dataset.icon as IconName);
  if (placeholder.classList.length) placeholder.replaceChildren(icon);
  else placeholder.replaceWith(icon);
}
localizeChrome(defaultLocale);
localeButton.addEventListener("click", () => {
  toastView.hidden = true;
  localizeChrome(locale === "zh" ? "en" : "zh");
});
refreshButton.addEventListener("click", () => { void refresh(); });
workspaceSelect.addEventListener("change", () => {
  selectedWorkspace = workspaceSelect.value;
  renderPanel();
});
serviceSearch.addEventListener("input", renderPanel);
for (const chip of chips) {
  chip.addEventListener("click", () => {
    const filter = chip.dataset.filter as QuickFilter;
    quickFilter = quickFilter === filter ? undefined : filter;
    renderPanel();
  });
}
byId("close-logs").addEventListener("click", closeDrawer);
expandButton.addEventListener("click", () => {
  logExpanded = !logExpanded;
  renderDrawer();
});
rawButton.addEventListener("click", () => setLogMode("raw"));
errorsButton.addEventListener("click", () => setLogMode("errors"));
logFilter.addEventListener("input", renderDrawer);
openLogButton.addEventListener("click", () => {
  const service = drawer && selectedService(drawer);
  const run = service && (service.current_run ?? service.last_run);
  const path = run?.mirror_log_path || run?.log_path || drawer?.path;
  if (path) void openInZed(path);
});
chatButton.addEventListener("click", () => { void sendErrors(); });
document.addEventListener("visibilitychange", visibilityChanged);

app.ontoolinput = ({ arguments: args }) => {
  if (typeof args?.workspace_path === "string" && args.workspace_path) {
    workspaceScope = args.workspace_path;
    selectedWorkspace = workspaceScope;
    renderPanel();
  }
};
app.ontoolresult = (result) => {
  if (disposed) return;
  try {
    acceptSnapshot(resultData(result));
  } catch (error) {
    showConnectionError(error);
  }
};
app.onhostcontextchanged = (ctx) => { applyHostContext(ctx); };
app.onteardown = async () => {
  disposed = true;
  window.clearTimeout(timer);
  window.clearTimeout(toastTimer);
  for (const timeout of copied.values()) window.clearTimeout(timeout);
  copied.clear();
  document.removeEventListener("visibilitychange", visibilityChanged);
  return {};
};

try {
  await app.connect();
  if (!disposed) {
    connected = true;
    renderTopBar();
    applyHostContext(app.getHostContext());
    if (!snapshot) await refresh();
    else schedulePoll();
  }
} catch (error) {
  if (!disposed) showConnectionError(error);
}
