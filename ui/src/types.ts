export type ServiceStatus = "ready" | "running" | "starting" | "stopping" | "failed" | "stopped";
export type RunMode = "run" | "debug";
export type PanelScope = "focused" | "all";
export type LogMode = "raw" | "errors";
export type ServiceAction = "start" | "debug" | "restart" | "stop";

export interface ListeningPort {
  port: number;
  host: string;
  pid: number | null;
  process_name: string | null;
  role: "service" | "debug" | "other";
}

export interface ServiceEndpoint {
  url: string;
  port: number | null;
  label: string;
  source: "config" | "ready_check" | "framework" | "log" | "port";
  live: boolean;
}

export interface RunRecord {
  run_id: string;
  mode: RunMode;
  pid: number | null;
  started_at: string;
  stopped_at: string | null;
  exit_code: number | null;
  log_path: string;
  mirror_log_path: string | null;
  caller: string;
  error: string | null;
}

export interface ServiceRuntimeState {
  spec: {
    id: string;
    label: string;
    debug: object | null;
    allow_agent_control: boolean;
    ports: number[];
    ready_check: { tcp_port: number | null } | null;
  };
  status: ServiceStatus;
  current_run: RunRecord | null;
  last_run: RunRecord | null;
  port_conflicts: { port: number; host?: string; pid?: number | null; name?: string | null }[];
  listening_ports: ListeningPort[];
  endpoints: ServiceEndpoint[];
}

export interface PanelWorkspaceSnapshot {
  workspace_path: string;
  name: string;
  has_tasks_json?: boolean;
  has_runner_toml?: boolean;
  services: ServiceRuntimeState[];
}

export interface PanelWorkspaceBrief {
  workspace_path: string;
  name: string;
  in_context: boolean;
  active_count: number;
}

export interface PanelSnapshot {
  daemon: { pid: number };
  generated_at: string;
  summary: Record<ServiceStatus, number> & {
    total: number;
    workspaces_total: number;
    active_workspaces: number;
    listening_ports_total: number;
  };
  workspaces: PanelWorkspaceSnapshot[];
  read_only: boolean;
  scope?: PanelScope;
  focused_workspace?: string | null;
  context_workspaces?: string[];
  workspace_index?: PanelWorkspaceBrief[];
  other_active_workspaces?: number;
  other_active_services?: number;
}

export interface LogReadResult {
  run_id: string;
  log_path: string;
  lines: string[];
  text: string;
  next_cursor: number;
}
