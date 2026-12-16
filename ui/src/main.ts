import { createIcon, type IconName } from "./icons";
import { defaultLocale, setDocumentLanguage, translate, type Locale, type MessageKey } from "./i18n";
import { createPanelTransport, setDocumentTheme, type SnapshotParams } from "./transport";
import type {
  LogMode, PanelSnapshot, PanelWorkspaceBrief, PanelWorkspaceSnapshot, ServiceAction,
  ServiceRuntimeState, ServiceStatus,
} from "./types";
import "./styles.css";

const transport = createPanelTransport(t);
const sessionWorkspaces = "@session";
const allWorkspaces = "__ALL__";
type QuickFilter = "running" | "starting" | "failed" | "stopped";

function byId<T extends HTMLElement>(id: string): T {
  const element = document.getElementById(id);
  if (!element) throw new Error("Missing panel element " + id);
  return element as T;
}

const daemonBadge = byId("daemon-status");
const daemonLabel = byId("daemon-label");
const localeButton = byId<HTMLButtonElement>("locale-toggle");
const themeButton = byId<HTMLButtonElement>("theme-toggle");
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
let initialRequest: SnapshotParams = { scope: "focused" };
let selectedWorkspace: string | undefined;
let contextPaths = new Set<string>();
let quickFilter: QuickFilter | undefined;
let drawer: LogDrawer | undefined;
let webTheme: "light" | "dark" = "light";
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

function snapshotParams(): SnapshotParams {
  if (selectedWorkspace === undefined) return initialRequest;
  if (selectedWorkspace === allWorkspaces) return { scope: "all" };
  if (selectedWorkspace === sessionWorkspaces) return { scope: "focused" };
  return { scope: "focused", workspace_path: selectedWorkspace };
}

function acceptSnapshot(data: PanelSnapshot, params = snapshotParams()): void {
  if (transport.mode !== "mcp-app" || !params.workspace_path || selectedWorkspace === undefined) {
    contextPaths = new Set([
      ...(data.context_workspaces ?? []),
      ...(data.workspace_index ?? []).filter((item) => item.in_context)
        .map((item) => item.workspace_path),
    ]);
  }
  snapshot = data;
  connectionError = undefined;
  renderPanel();
}

function showConnectionError(error: unknown): void {
  connectionError = errorText(error);
  renderPanel();
}

function updateThemeButton(): void {
  themeButton.hidden = transport.themeControlledByHost || location.pathname !== "/ui";
  if (themeButton.hidden) return;
  const dark = webTheme === "dark";
  const label = t(dark ? "lightTheme" : "darkTheme");
  themeButton.replaceChildren(createIcon(dark ? "sun" : "moon"));
  themeButton.title = label;
  themeButton.setAttribute("aria-label", label);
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
  updateThemeButton();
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
    const href = button(endpoint.url, () => { void transport.openUrl(endpoint.url).catch(report); },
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

function workspaceChoices(current: PanelSnapshot): PanelWorkspaceBrief[] {
  if (current.workspace_index?.length) return current.workspace_index;
  return current.workspaces.map((ws) => ({
    workspace_path: ws.workspace_path, name: ws.name,
    in_context: false,
    active_count: ws.services.filter((service) => activeStatuses.has(service.status)).length,
  }));
}

function renderWorkspacePicker(current: PanelSnapshot, choices: PanelWorkspaceBrief[]): void {
  const showSession = initialRequest.scope === "focused" || contextPaths.size > 0;
  const active = choices.reduce((total, item) => total + item.active_count, 0);
  const groups: [MessageKey, PanelWorkspaceBrief[]][] = [
    ["sessionGroup", choices.filter((item) => contextPaths.has(item.workspace_path))],
    ["activeGroup", choices.filter((item) => !contextPaths.has(item.workspace_path) && item.active_count > 0)],
    ["configuredGroup", choices.filter((item) => !contextPaths.has(item.workspace_path) && item.active_count === 0)],
  ];
  const optionsKey = JSON.stringify([locale, showSession, active, groups]);
  if (optionsKey !== workspaceOptionsKey) {
    workspaceOptionsKey = optionsKey;
    const options: (HTMLOptionElement | HTMLOptGroupElement)[] = [];
    if (showSession) options.push(new Option(t("sessionWorkspaces"), sessionWorkspaces));
    options.push(new Option(active ? t("allWorkspacesActive", { active }) : t("allWorkspaces"), allWorkspaces));
    for (const [label, entries] of groups) {
      if (!entries.length) continue;
      const group = element("optgroup");
      group.label = t(label);
      for (const item of entries) {
        const text = item.active_count
          ? item.name + " · " + t("workspaceActive", { active: item.active_count }) : item.name;
        const option = new Option(text, item.workspace_path);
        option.title = item.workspace_path;
        group.append(option);
      }
      options.push(group);
    }
    workspaceSelect.replaceChildren(...options);
  }

  let choice = selectedWorkspace;
  if (choice === undefined) {
    const requested = initialRequest.workspace_path;
    choice = initialRequest.scope === "focused" && requested &&
        choices.some((item) => item.workspace_path === requested)
      ? requested : current.scope === "focused" && showSession ? sessionWorkspaces : allWorkspaces;
  }
  workspaceSelect.value = choice;
  if (!workspaceSelect.value) {
    workspaceSelect.value = current.focused_workspace ?? (showSession ? sessionWorkspaces : allWorkspaces);
  }
}

function switchWorkspace(choice: string, focusPicker = false): void {
  selectedWorkspace = choice;
  closeDrawer(false);
  renderPanel();
  if (focusPicker) workspaceSelect.focus();
  if (refreshTask) void refreshTask.then(refresh);
  else void refresh();
}

function workspaceNavigation(current: PanelSnapshot, choices: PanelWorkspaceBrief[]): HTMLButtonElement[] {
  const controls: HTMLButtonElement[] = [];
  const override = snapshotParams().workspace_path;
  const viewingOther = override && contextPaths.size > 0 && !contextPaths.has(override) &&
    current.workspaces.some((item) => !contextPaths.has(item.workspace_path));
  if (viewingOther) {
    controls.push(button(t("returnToSession"), () => switchWorkspace(sessionWorkspaces),
      "return-to-session", "arrowLeft"));
  }
  if (current.scope === "focused" && (current.other_active_workspaces ?? 0) > 0) {
    const visible = new Set(current.workspaces.map((item) => item.workspace_path));
    const others = choices.filter((item) => !visible.has(item.workspace_path) && item.active_count > 0);
    const destination = others.length === 1 ? others[0].workspace_path : allWorkspaces;
    controls.push(button(t("otherRunning", { active: current.other_active_services ?? 0 }),
      () => switchWorkspace(destination), "other-running", "radio"));
  }
  return controls;
}

function onboardingCard(workspace: PanelWorkspaceSnapshot, choices: PanelWorkspaceBrief[]): HTMLElement {
  const card = element("div", "onboarding-card");
  const details = element("div", "onboarding-details");
  const path = element("p", "onboarding-path", workspace.workspace_path);
  const title = element("h3", "", t("unconfiguredTitle", { name: workspace.name }));
  details.append(title, path);
  const actions = element("div", "onboarding-actions");
  if (transport.canSendToChat) {
    actions.append(button(t("initWithAi"), () => {
      void initWithAi(workspace.workspace_path).catch(report);
    }, "ai-button", "sparkles"));
  }
  actions.append(button(t("copyInitCommand"), () => {
    void copyInitCommand(workspace.workspace_path).catch(report);
  }, "init-command", "copy"));
  if (choices.length > 1) {
    actions.append(button(t("switchProject"), () => switchWorkspace(allWorkspaces, true),
      "switch-project", "layers"));
  }
  card.append(createIcon("plusCircle", "onboarding-icon"), details, actions);
  return card;
}

function renderPanel(): void {
  renderTopBar();
  if (transport.sessionExpired) {
    drawerView.hidden = true;
    workspacesView.replaceChildren(element("p", "empty", t("sessionExpired")));
    return;
  }
  if (!snapshot) {
    const state = connectionError !== undefined ? "unavailable" : "loading";
    const message = element("p", "empty", t(state));
    if (connectionError !== undefined) message.title = connectionError;
    message.prepend(createIcon(state === "loading" ? "activity" : "alertTriangle"));
    workspacesView.replaceChildren(message);
    return;
  }
  const current = snapshot;
  const choices = workspaceChoices(current);
  renderWorkspacePicker(current, choices);

  for (const chip of chips) {
    const filter = chip.dataset.filter as QuickFilter;
    const count = statusGroups[filter].reduce((sum, status) => sum + current.summary[status], 0);
    const number = chip.querySelector("strong");
    if (number) number.textContent = String(count);
    chip.setAttribute("aria-pressed", String(quickFilter === filter));
  }

  const query = serviceSearch.value.trim().toLowerCase();
  const filtered = Boolean(query || quickFilter);
  const single = current.scope === "focused" && current.workspaces.length === 1;
  const visible = current.workspaces.flatMap((workspace) => {
    const services = workspace.services.filter((service) =>
      (!quickFilter || statusGroups[quickFilter].includes(service.status)) &&
      (!query || [service.spec.label, service.spec.id, workspace.name, workspace.workspace_path,
        ...service.endpoints.map(({ url }) => url)].some((value) => value.toLowerCase().includes(query))),
    );
    const active = workspace.services.filter(({ status }) => statusGroups.running.includes(status)).length;
    if (!single && !services.length && filtered) return [];
    return [{ ...workspace, services, total: workspace.services.length, active }];
  });
  const openKey = drawer && serviceKey(drawer.workspacePath, drawer.serviceId);
  const viewKey = JSON.stringify([
    locale, visible, current.read_only, [...pending], openKey, query, quickFilter, single,
    choices, [...contextPaths], snapshotParams(), current.scope, current.other_active_workspaces,
    current.other_active_services, transport.canSendToChat,
  ]);
  if (viewKey !== serviceViewKey) {
    serviceViewKey = viewKey;
    const navigation = workspaceNavigation(current, choices);
    const fragments = visible.map((workspace) => {
      const section = element("section", "workspace");
      const header = element("div", single ? "workspace-header context-strip" : "workspace-header");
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
      const actions = element("div", "workspace-header-actions");
      if (single) actions.append(...navigation);
      actions.append(button(t("openZed"), () => {
        void openInZed(workspace.workspace_path);
      }, "workspace-open", "externalLink"));
      header.append(identity, actions);
      const grid = element("div", "service-grid");
      if (workspace.services.length) {
        grid.append(...workspace.services.map((service) => serviceCard(workspace, service)));
      } else if (!filtered && !workspace.has_tasks_json && !workspace.has_runner_toml) {
        section.append(header, onboardingCard(workspace, choices));
        return section;
      } else {
        grid.append(element("p", "empty", t(filtered ? "noMatches" : "noServices")));
      }
      section.append(header, grid);
      return section;
    });
    const content: HTMLElement[] = [...fragments];
    if (!content.length) {
      const empty = element("p", "empty", t(filtered ? "noMatches" : "noServices"));
      empty.prepend(createIcon(filtered ? "search" : "layers"));
      content.push(empty);
    }
    if (!single && navigation.length) {
      const actions = element("div", "workspace-header-actions");
      actions.append(...navigation);
      content.unshift(actions);
    }
    workspacesView.replaceChildren(...content);
  }

  updateUptimes();
  syncDrawer();
  renderDrawer();
}

async function openInZed(path: string): Promise<void> {
  try {
    await transport.openInZed(path);
  } catch (error) {
    report(error);
  }
}

async function copyText(text: string): Promise<void> {
  try {
    await navigator.clipboard.writeText(text);
  } catch {
    const input = element("textarea", "clipboard-copy");
    input.value = text;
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
}

async function copyInitCommand(path: string): Promise<void> {
  await copyText('zed-runner init --workspace "' + path + '"');
  toast(t("copiedInitCommand"));
}

async function initWithAi(path: string): Promise<void> {
  const text = t("initPrompt", { path });
  if (await transport.sendToChat(text)) toast(t("sentInitPrompt"));
}

async function copyUrl(url: string, key: string): Promise<void> {
  await copyText(url);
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

function serviceArguments(selection: Selection) {
  return { workspace_path: selection.workspacePath, service_id: selection.serviceId };
}

async function serviceAction(selection: Selection, action: ServiceAction): Promise<void> {
  const key = serviceKey(selection.workspacePath, selection.serviceId);
  if (pending.has(key)) return;
  pending.set(key, action);
  renderPanel();
  schedulePoll();
  try {
    const result = await transport.serviceAction({ ...serviceArguments(selection), action });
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

function closeDrawer(restoreFocus = true): void {
  if (!drawer) return;
  const key = serviceKey(drawer.workspacePath, drawer.serviceId);
  drawer = undefined;
  renderPanel();
  if (!restoreFocus) return;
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
  drawerView.hidden = !drawer || transport.sessionExpired;
  if (!drawer || transport.sessionExpired) return;
  const canSend = transport.canSendToChat;
  chatButton.hidden = false;
  chatButton.disabled = sending;
  const label = canSend ? (sending ? "sending" : "sendErrors")
    : (sending ? "readingLogs" : "copyErrors");
  buttonContent(chatButton, t(label), canSend ? "sparkles" : "copy");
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
  if (!target || target.loading || !connected || document.hidden || disposed ||
      transport.sessionExpired) return;
  target.loading = true;
  renderDrawer();
  try {
    const page = await transport.readLogs({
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
  if (!drawer || sending) return;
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
    let logs = await transport.readLogs({ ...args, mode: "errors", tail_lines: 80 });
    if (!logs.text.trim()) {
      logs = await transport.readLogs({ ...args, mode: "raw", tail_lines: 60 });
    }
    if (disposed) return;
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
    if (await transport.sendToChat(text)) {
      toast(t("sent"));
    } else {
      await copyText(text);
      toast(t("copiedErrors"));
    }
  } catch (error) {
    report(error);
  } finally {
    sending = false;
    if (!disposed) renderDrawer();
  }
}

function schedulePoll(): void {
  window.clearTimeout(timer);
  if (!connected || document.hidden || disposed || transport.sessionExpired) return;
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
  const params = snapshotParams();
  const selection = selectedWorkspace;
  const opening = initialRequest;
  refreshTask = (async () => {
    try {
      const data = await transport.getSnapshot(params);
      if (!disposed && selection === selectedWorkspace && opening === initialRequest) {
        acceptSnapshot(data, params);
      }
    } catch (error) {
      if (!disposed && selection === selectedWorkspace && opening === initialRequest) {
        showConnectionError(error);
      }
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
if (!transport.themeControlledByHost) {
  webTheme = matchMedia("(prefers-color-scheme: dark)").matches ? "dark" : "light";
  setDocumentTheme(webTheme);
  themeButton.addEventListener("click", () => {
    webTheme = webTheme === "dark" ? "light" : "dark";
    setDocumentTheme(webTheme);
    updateThemeButton();
  });
}
localizeChrome(defaultLocale);
localeButton.addEventListener("click", () => {
  toastView.hidden = true;
  localizeChrome(locale === "zh" ? "en" : "zh");
});
refreshButton.addEventListener("click", () => { void refresh(); });
workspaceSelect.addEventListener("change", () => switchWorkspace(workspaceSelect.value));
serviceSearch.addEventListener("input", renderPanel);
for (const chip of chips) {
  chip.addEventListener("click", () => {
    const filter = chip.dataset.filter as QuickFilter;
    quickFilter = quickFilter === filter ? undefined : filter;
    renderPanel();
  });
}
byId("close-logs").addEventListener("click", () => closeDrawer());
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

try {
  await transport.connect({
    onInput(params) {
      const followsDsh = transport.mode === "dsh";
      if (followsDsh && params.scope === initialRequest.scope &&
          params.workspace_path === initialRequest.workspace_path) return;
      initialRequest = params;
      selectedWorkspace = undefined;
      contextPaths.clear();
      if (followsDsh && connected) {
        snapshot = undefined;
        connectionError = undefined;
        drawer = undefined;
        const inFlight = refreshTask;
        if (inFlight) void inFlight.then(() => { if (initialRequest === params) void refresh(); });
        else void refresh();
      }
      renderPanel();
    },
    onSnapshot(data) {
      if (!disposed) acceptSnapshot(data);
    },
    onChange() {
      if (!disposed) renderPanel();
    },
    onError(error) {
      if (!disposed) showConnectionError(error);
    },
    onTeardown() {
      disposed = true;
      window.clearTimeout(timer);
      window.clearTimeout(toastTimer);
      for (const timeout of copied.values()) window.clearTimeout(timeout);
      copied.clear();
      document.removeEventListener("visibilitychange", visibilityChanged);
    },
  });
  if (!disposed) {
    connected = true;
    renderTopBar();
    if (!snapshot) await refresh();
    else schedulePoll();
  }
} catch (error) {
  if (!disposed) showConnectionError(error);
}
