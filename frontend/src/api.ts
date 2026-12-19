import { isReceipt, isToken } from "./types";
import type { LoginChallenge, Receipt, Session, Token } from "./types";

const messages: Record<string, string> = {
  unauthorized: "账号或密码有误，或登录已过期。",
  origin_mismatch: "请从配置的工作台地址访问。",
  invalid_request: "提交的数据格式有误，请检查输入。",
  invalid_response: "服务响应格式异常，请重试。",
  mfa_setup_required: "管理员尚未绑定认证器，请在部署主机完成首次绑定。",
  login_challenge_expired: "本次验证已失效，请重新输入账号和密码。",
  mfa_attempts_exhausted: "本次验证错误过多，请重新登录。",
  auth_rate_limited: "尝试过于频繁，请稍后重试。",
  mfa_unavailable: "认证器验证暂不可用，请联系部署管理员。",
  otp_invalid: "动态码有误，请核对 Google Authenticator 中的当前动态码。",
  otp_replayed: "这个动态码已用过，请等认证器显示下一组动态码。",
  recovery_code_invalid: "恢复码无效或已使用。",
  provider_timeout: "鲁班请求超时。",
  provider_network: "暂时无法连接鲁班短信。",
  provider_rate_limit: "鲁班短信暂时限流。",
  provider_http: "鲁班短信暂时无法处理请求。",
  provider_format: "鲁班短信返回了未知格式。",
  provider_country_mismatch: "鲁班返回的项目与所选国家不符，请检查国家筛选配置。",
  provider_unconfirmed: "鲁班短信未返回明确结果。",
  provider_credentials: "鲁班 API Key 校验失败。",
  provider_unavailable: "当前项目没有可用号码。",
  provider_balance: "鲁班账户余额不足。",
  provider_request_conflict: "该上游编号已有活动订单。",
  service_not_found: "该项目已更新，请刷新项目列表后重试。",
  country_unknown: "该国家或地区暂不可用。",
  action_interrupted: "后台进程中断，操作结果待核对。",
  action_pending: "这笔订单已有待处理的操作。",
  order_state_changed: "订单状态已更新，原操作已取消。",
  order_not_found: "找不到这笔订单。",
  idempotency_conflict: "请求与原提交的参数不同，请重新发起操作。",
  active_number_conflict: "该号码已有一笔活动订单。",
  release_not_available: "当前状态无法释放号码。",
  reuse_not_available: "该号码暂不可复用。",
  review_not_available: "该订单已更新，请刷新核对结果。",
  review_result_conflict: "核对结论与上游动作不匹配。",
  reference_required: "请填写可用于核对的证据引用。",
  allocation_details_required: "请填写有效的上游请求编号和号码。",
  database_unavailable: "数据库暂不可用，请稍后重试。",
};

export function messageFor(code: string | null | undefined) {
  return code ? (messages[code] ?? "暂时无法完成操作，请稍后重试。") : "";
}

export class ApiError extends Error {
  constructor(public status: number, public code: string) {
    super(messageFor(code) || "暂时无法完成操作，请稍后重试。");
  }
}

export function errorText(error: unknown) {
  return error instanceof ApiError ? error.message : "网络连接失败，请稍后重试。";
}

let token: Token | null = null;
let refreshPromise: Promise<Session | null> | undefined;
let revision = 0;
const subscribers = new Set<(session: Session | null) => void>();
const authChannel = typeof BroadcastChannel === "undefined" ? null : new BroadcastChannel("sky-sms-session");

function publish(value: Token | null) {
  token = value;
  subscribers.forEach((listener) => listener(value?.session ?? null));
}

authChannel?.addEventListener("message", (event) => {
  if (event.data === "logout") {
    revision++;
    publish(null);
  }
});

export function subscribe(listener: (session: Session | null) => void) {
  subscribers.add(listener);
  return () => { subscribers.delete(listener); };
}

async function withAuthLock<T>(task: () => Promise<T>): Promise<T> {
  return navigator.locks ? await navigator.locks.request("sky-sms-session", task) : task();
}

type ResponseValidator = (body: unknown) => boolean;

async function decode<T>(response: Response, validate?: ResponseValidator): Promise<T> {
  if (response.status === 204 && !validate) return undefined as T;
  const body: unknown = await response.json().catch((failure: unknown) => {
    if (failure instanceof SyntaxError) return null;
    throw failure;
  });
  if (!response.ok) {
    const detail = body && typeof body === "object" && "detail" in body ? body.detail : undefined;
    throw new ApiError(response.status, typeof detail === "string" ? detail : "");
  }
  if (!body || typeof body !== "object" || (validate && !validate(body))) {
    throw new ApiError(response.status, "invalid_response");
  }
  return body as T;
}

async function postLogin<T>(suffix: string, body?: object, validate?: ResponseValidator) {
  const response = await fetch(`/api/login${suffix}`, {
    method: "POST",
    credentials: "same-origin",
    headers: body ? { "Content-Type": "application/json" } : undefined,
    body: body ? JSON.stringify(body) : undefined,
  });
  return decode<T>(response, validate);
}

export function login(username: string, password: string) {
  return withAuthLock(() => postLogin<LoginChallenge>("", { username, password }));
}

export function verifyLogin(code: string) {
  return withAuthLock(async () => {
    const result = await postLogin<Token>("/otp", { code }, isToken);
    revision++;
    publish(result);
  });
}

export function startRebind(code: string) {
  return withAuthLock(() => postLogin<LoginChallenge>("/rebind", { code }));
}

export function startRecovery(recoveryCode: string) {
  return withAuthLock(() => postLogin<LoginChallenge>("/recovery", { recovery_code: recoveryCode }));
}

export function confirmEnrollment(code: string) {
  return withAuthLock(async () => {
    const result = await postLogin<{ recovery_codes: string[] }>("/enrollment/confirm", { code });
    revision++;
    publish(null);
    authChannel?.postMessage("logout");
    return result;
  });
}

export function cancelLogin() {
  return withAuthLock(() => postLogin<void>("/cancel"));
}

export function refresh() {
  if (refreshPromise) return refreshPromise;
  const startingRevision = revision;
  refreshPromise = withAuthLock(async () => {
    if (startingRevision !== revision) return token?.session ?? null;
    const response = await fetch("/api/refresh", { method: "POST", credentials: "same-origin" });
    if (startingRevision !== revision) return token?.session ?? null;
    if (response.status === 401) {
      publish(null);
      return null;
    }
    const result = await decode<Token>(response, isToken);
    if (startingRevision === revision) publish(result);
    return token?.session ?? null;
  }).finally(() => { refreshPromise = undefined; });
  return refreshPromise;
}

export function logout() {
  return withAuthLock(async () => {
    const headers = new Headers();
    if (token) headers.set("Authorization", `Bearer ${token.access_token}`);
    await decode(await fetch("/api/logout", { method: "POST", credentials: "same-origin", headers }));
    revision++;
    publish(null);
    authChannel?.postMessage("logout");
  });
}

export async function request<T>(path: string, options: RequestInit = {}, validate?: ResponseValidator): Promise<T> {
  const headers = new Headers(options.headers);
  const captured = token;
  const send = (current: Token | null) => {
    if (current) headers.set("Authorization", `Bearer ${current.access_token}`);
    else headers.delete("Authorization");
    return fetch(`/api${path}`, { ...options, headers, credentials: "same-origin" });
  };
  let response = await send(captured);
  if (response.status === 401) {
    options.signal?.throwIfAborted();
    if (token === captured) await refresh();
    if (token) response = await send(token);
  }
  return decode<T>(response, validate);
}

export async function enqueue(path: string, body?: object): Promise<Receipt> {
  const payload = body ? JSON.stringify(body) : "";
  const storageKey = `sky-sms:intent:${path}:${payload}`;
  const intent = sessionStorage.getItem(storageKey) ?? crypto.randomUUID();
  sessionStorage.setItem(storageKey, intent);
  try {
    const result = await request<Receipt>(path, {
      method: "POST",
      headers: { "Idempotency-Key": intent, ...(body && { "Content-Type": "application/json" }) },
      body: body ? payload : undefined,
    }, isReceipt);
    sessionStorage.removeItem(storageKey);
    return result;
  } catch (error) {
    if (error instanceof ApiError && [400, 404, 409, 422].includes(error.status)) {
      sessionStorage.removeItem(storageKey);
    }
    throw error;
  }
}
