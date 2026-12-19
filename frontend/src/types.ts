export interface Session {
  username: string;
  provider: "mock" | "luban";
  reuse_enabled: boolean;
  expires_at: string;
}

export interface Token {
  access_token: string;
  session: Session;
}

export interface LoginChallenge {
  state: "otp_required" | "enrollment_required";
  expires_at: string;
}

export interface Country {
  code: string;
  name: string;
  name_en?: string;
}

export interface Service {
  service_id: string;
  country_code: string;
  country_name: string;
  name: string;
  supplier: string;
  cost: string | null;
}

export interface ServicePage {
  items: Service[];
  has_more: boolean;
}

export const statusLabels = {
  queued: "取号排队中",
  waiting: "等待验证码",
  received: "已收到",
  expired: "号码已过期",
  paused: "等待已停止",
  released: "已释放",
  failed: "取号失败",
  review: "待核对",
} as const;

export type OrderStatus = keyof typeof statusLabels;
export type ActionKind = "take" | "release" | "reuse";
export type ActionStatus = "queued" | "executing" | "succeeded" | "failed" | "unknown" | "cancelled";

export const actionLabels = { take: "取号", release: "释放", reuse: "复用" };
export const actionStatusLabels = {
  queued: "待执行", executing: "执行中", succeeded: "已完成",
  failed: "已失败", unknown: "待核对", cancelled: "已取消",
};

export interface Action {
  id: string;
  kind: ActionKind;
  status: ActionStatus;
  result_code: string | null;
  created_at: string;
  started_at: string | null;
  reviewed_at: string | null;
  review_decision: string | null;
  review_reference: string | null;
}

export interface Order {
  id: string;
  status: OrderStatus;
  country_name: string;
  service_name: string;
  supplier: string;
  cost: string | null;
  masked_phone: string | null;
  last_error: string | null;
  created_at: string;
  last_action: Action | null;
}

export interface OrderDetail extends Order {
  request_id: string | null;
  phone: string | null;
  code: string | null;
  code_visible_until: string | null;
  deadline_at: string | null;
  next_poll_at: string | null;
  parent_id: string | null;
  can_release: boolean;
  can_reuse: boolean;
}

export interface OrderPage {
  items: Order[];
  total: number;
  page: number;
  size: number;
}

export interface Receipt {
  order_id: string;
  action_id: string;
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function isOptionalText(value: unknown) {
  return value == null || typeof value === "string";
}

export function isToken(value: unknown): value is Token {
  return isRecord(value) && typeof value.access_token === "string" && value.access_token.length > 0
    && isRecord(value.session) && typeof value.session.username === "string"
    && (value.session.provider === "mock" || value.session.provider === "luban")
    && typeof value.session.reuse_enabled === "boolean" && typeof value.session.expires_at === "string";
}

export function isReceipt(value: unknown): value is Receipt {
  return isRecord(value) && typeof value.order_id === "string" && typeof value.action_id === "string";
}

export function isCountryList(value: unknown): value is Country[] {
  return Array.isArray(value) && value.every((item) => isRecord(item)
    && typeof item.code === "string" && /^[A-Z]{2}$/.test(item.code)
    && typeof item.name === "string" && isOptionalText(item.name_en));
}

export function isServicePage(value: unknown): value is ServicePage {
  return isRecord(value) && typeof value.has_more === "boolean" && Array.isArray(value.items)
    && value.items.every((item) => isRecord(item) && typeof item.service_id === "string"
      && typeof item.country_code === "string" && typeof item.name === "string" && typeof item.supplier === "string"
      && (isOptionalText(item.cost) || typeof item.cost === "number"));
}

function isOrder(value: unknown) {
  if (!isRecord(value) || typeof value.id !== "string" || typeof value.service_name !== "string"
      || typeof value.country_name !== "string" || typeof value.supplier !== "string"
      || typeof value.status !== "string" || !Object.hasOwn(statusLabels, value.status)
      || !isOptionalText(value.masked_phone) || !isOptionalText(value.last_error)) return false;

  const action = value.last_action;
  return action == null || (isRecord(action) && typeof action.id === "string"
    && typeof action.kind === "string" && Object.hasOwn(actionLabels, action.kind)
    && typeof action.status === "string" && Object.hasOwn(actionStatusLabels, action.status)
    && isOptionalText(action.review_reference));
}

export function isOrderPage(value: unknown): value is OrderPage {
  return isRecord(value) && Number.isInteger(value.total) && Number.isInteger(value.page)
    && Number.isInteger(value.size) && Array.isArray(value.items) && value.items.every(isOrder);
}

export function isOrderDetail(value: unknown): value is OrderDetail {
  return isRecord(value) && isOrder(value) && isOptionalText(value.request_id) && isOptionalText(value.phone)
    && isOptionalText(value.code) && isOptionalText(value.code_visible_until);
}

const dateFormatter = new Intl.DateTimeFormat("zh-CN", {
  month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit", hour12: false,
});

export function formatDate(date: string | null | undefined) {
  const time = typeof date === "string" ? Date.parse(date) : NaN;
  return Number.isFinite(time) ? dateFormatter.format(time) : "—";
}

export function formatCost(value: string | null) {
  return value === null ? "—" : Number(value).toLocaleString("zh-CN", {
    minimumFractionDigits: 2, maximumFractionDigits: 4,
  });
}

export function isProcessing(order: Order | null) {
  return order !== null && (
    order.status === "queued" || order.status === "waiting"
    || order.last_action?.status === "queued" || order.last_action?.status === "executing"
  );
}
