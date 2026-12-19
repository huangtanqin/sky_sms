import { useEffect, useState } from "react";
import type { FormEvent } from "react";
import {
  ApiError, cancelLogin, confirmEnrollment, enqueue, errorText, login, logout, messageFor, refresh,
  request, startRebind, startRecovery, subscribe, verifyLogin,
} from "./api";
import { CountrySelect } from "./CountrySelect";
import {
  actionLabels, actionStatusLabels, formatCost, formatDate, isCountryList, isOrderDetail, isOrderPage,
  isProcessing, isServicePage, statusLabels,
} from "./types";
import type { Country, Order, OrderDetail, OrderPage, OrderStatus, Service, ServicePage, Session } from "./types";

const views = {
  workbench: "收码工作台",
  history: "订单历史",
  review: "待核对",
} as const;
type View = keyof typeof views;
const emptyOrders: OrderPage = { items: [], total: 0, page: 1, size: 10 };
const selectedOrderKey = "sky-sms:selected-order";

function viewFromHash(): View {
  const key = window.location.hash.slice(1);
  return key === "history" || key === "review" ? key : "workbench";
}

function Brand() {
  return (
    <div className="brand">
      <span className="brand-mark" aria-hidden="true"><i /><i /><i /></span>
      <span>Skyai SMS</span>
    </div>
  );
}

const loginSteps = {
  password: ["登录验证码工作台", "使用管理员账号和 Google Authenticator 登录。", "继续"],
  otp: ["验证登录", "输入 Google Authenticator 中 Skyai SMS 条目的 6 位动态码。", "验证并登录"],
  rebind: ["更换认证器", "先输入当前认证器的动态码，确认后可绑定新设备。", "验证当前认证器"],
  recovery: ["恢复认证器", "输入一枚离线保存的恢复码，进入新设备绑定。", "验证恢复码"],
  enrollment: ["绑定新认证器", "使用 Google Authenticator 扫描二维码，然后输入新设备上的动态码。确认后旧认证器和现有会话失效。", "确认绑定"],
  codes: ["保存恢复码", "请离线保存以下一次性恢复码。页面关闭后将无法再次查看。", "已保存，返回登录"],
} as const;
type LoginStep = keyof typeof loginSteps;

function LoginPage({ initialError, retryConnection }: { initialError: string; retryConnection: () => void }) {
  const [step, setStep] = useState<LoginStep>("password");
  const [username, setUsername] = useState("admin");
  const [password, setPassword] = useState("");
  const [code, setCode] = useState("");
  const [recoveryCodes, setRecoveryCodes] = useState<string[]>([]);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState(initialError);
  const [title, description, submitLabel] = loginSteps[step];

  function changeStep(next: LoginStep) {
    setCode("");
    setError("");
    setStep(next);
  }

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    setBusy(true);
    setError("");
    try {
      switch (step) {
        case "password":
          await login(username.trim(), password);
          setPassword("");
          changeStep("otp");
          break;
        case "otp":
          await verifyLogin(code);
          break;
        case "rebind":
          await startRebind(code);
          changeStep("enrollment");
          break;
        case "recovery":
          await startRecovery(code.trim());
          changeStep("enrollment");
          break;
        case "enrollment": {
          const result = await confirmEnrollment(code);
          setRecoveryCodes(result.recovery_codes);
          changeStep("codes");
          break;
        }
        case "codes":
          setRecoveryCodes([]);
          changeStep("password");
          break;
      }
    } catch (failure) {
      if (failure instanceof ApiError && ["login_challenge_expired", "mfa_attempts_exhausted"].includes(failure.code)) {
        changeStep("password");
      }
      setError(errorText(failure));
      setCode("");
    } finally {
      setBusy(false);
    }
  }

  async function restart() {
    setBusy(true);
    try {
      await cancelLogin();
      changeStep("password");
    } catch (failure) {
      setError(errorText(failure));
    } finally {
      setBusy(false);
    }
  }

  return (
    <main className="login-page">
      <div className="login-card">
        <div className="login-brand"><Brand /></div>
        <h1>{title}</h1>
        <p className="muted">{description}</p>
        <form className="login-form" key={step} onSubmit={submit}>
          {step === "password" && <>
            <label>账号
              <input name="username" autoComplete="username" value={username} required disabled={busy} onChange={(e) => setUsername(e.target.value)} />
            </label>
            <label>密码
              <input name="password" type="password" autoComplete="current-password" value={password} required disabled={busy} onChange={(e) => setPassword(e.target.value)} />
            </label>
          </>}
          {step === "enrollment" && <img className="login-qr" src="/api/login/enrollment/qr"
            alt="Google Authenticator 绑定二维码" width="184" height="184"
            onError={() => setError("绑定二维码加载失败，请返回登录后重试。")} />}
          {step === "recovery" && <label>恢复码
            <input name="recovery-code" type="password" autoComplete="off" autoFocus value={code}
              maxLength={64} required disabled={busy} onChange={(e) => setCode(e.target.value)} />
          </label>}
          {(step === "otp" || step === "rebind" || step === "enrollment") && <label>6 位动态码
            <input name="otp" className="login-otp" inputMode="numeric" autoComplete="one-time-code" autoFocus
              value={code} maxLength={6} pattern="[0-9]{6}" required disabled={busy}
              onChange={(e) => setCode(e.target.value.replace(/[^0-9]/g, "").slice(0, 6))} />
          </label>}
          {step === "codes" && <ul className="login-recovery-codes mono">
            {recoveryCodes.map((item) => <li key={item}>{item}</li>)}
          </ul>}
          {error && <div className="alert error" role="alert">{error}</div>}
          <button className="button primary" type="submit" disabled={busy}>{busy ? "正在验证…" : submitLabel}</button>
          {step === "password" && initialError && error === initialError && (
            <button className="text-button" type="button" disabled={busy} onClick={retryConnection}>重试连接</button>
          )}
          {step === "otp" && <div className="login-actions">
            <button className="text-button" type="button" disabled={busy} onClick={() => changeStep("rebind")}>更换认证器</button>
            <button className="text-button" type="button" disabled={busy} onClick={() => changeStep("recovery")}>使用恢复码</button>
          </div>}
          {(step === "rebind" || step === "recovery") && <button className="text-button" type="button"
            disabled={busy} onClick={() => changeStep("otp")}>返回动态码验证</button>}
          {(step === "otp" || step === "enrollment") && <button className="text-button" type="button"
            disabled={busy} onClick={restart}>返回登录</button>}
        </form>
      </div>
    </main>
  );
}

function Status({ status }: { status: OrderStatus }) {
  return <span className={`status status-${status}`}><span aria-hidden="true" />{statusLabels[status]}</span>;
}

function PageControls({ page, hasMore, move }: { page: number; hasMore: boolean; move: (page: number) => void }) {
  return (
    <div className="pagination">
      <button className="button secondary small" disabled={page <= 1} onClick={() => move(page - 1)}>上一页</button>
      <span>第 {page} 页</span>
      <button className="button secondary small" disabled={!hasMore} onClick={() => move(page + 1)}>下一页</button>
    </div>
  );
}

function Catalog({ take, busy, mockMode }: {
  take: (entry: Service, query: string, page: number) => void;
  busy: boolean;
  mockMode: boolean;
}) {
  const [countries, setCountries] = useState<Country[]>([]);
  const [country, setCountry] = useState("");
  const [draft, setDraft] = useState("");
  const [keyword, setKeyword] = useState("");
  const [page, setPage] = useState(1);
  const [data, setData] = useState<ServicePage | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const [reload, setReload] = useState(0);

  useEffect(() => {
    const controller = new AbortController();
    request<Country[]>("/countries", { signal: controller.signal }, isCountryList)
      .then((items) => {
        if (controller.signal.aborted) return;
        setCountries(items);
        if (mockMode) {
          setCountry((active) => active || (items.find((item) => item.code === "US") ?? items[0])?.code || "");
        }
        setLoading(false);
      })
      .catch((failure: unknown) => {
        if (!controller.signal.aborted) { setError(errorText(failure)); setLoading(false); }
      });
    return () => controller.abort();
  }, [reload, mockMode]);

  useEffect(() => {
    if (!country) return;
    const controller = new AbortController();
    const query = new URLSearchParams({ country, keyword, page: String(page) });
    setLoading(true);
    request<ServicePage>(`/services?${query}`, { signal: controller.signal }, isServicePage)
      .then((result) => {
        if (controller.signal.aborted) return;
        setData(result);
        setError("");
      })
      .catch((failure: unknown) => {
        if (!controller.signal.aborted) { setData(null); setError(errorText(failure)); }
      })
      .finally(() => { if (!controller.signal.aborted) setLoading(false); });
    return () => controller.abort();
  }, [country, keyword, page, reload]);

  function search(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    setKeyword(draft.trim());
    setPage(1);
  }

  return (
    <section className="card catalog" aria-labelledby="catalog-heading">
      <div className="section-head">
        <div><h2 id="catalog-heading">选择服务</h2><p>按国家与项目查找可用号码。</p></div>
      </div>
      <form className="catalog-search" onSubmit={search}>
        <CountrySelect countries={countries} value={country} onChange={(code) => { setCountry(code); setPage(1); }} />
        <label>项目关键词
          <input value={draft} onChange={(e) => setDraft(e.target.value)} maxLength={80} placeholder="搜索项目名称" />
        </label>
        <button className="button secondary search-button" type="submit" disabled={!country}>查询</button>
      </form>
      {error && (
        <div className="alert error" role="alert">
          {error} <button className="text-button" onClick={() => setReload((value) => value + 1)}>重试</button>
        </div>
      )}
      {loading ? <div className="empty" aria-live="polite">正在加载项目…</div> : data?.items.length ? (
        <div className="table-scroll">
          <table className="catalog-table">
            <thead><tr><th>项目</th><th>供应商</th><th>参考价</th><th><span className="sr-only">操作</span></th></tr></thead>
            <tbody>
              {data.items.map((entry) => (
                <tr key={entry.service_id}>
                  <td><strong>{entry.name}</strong></td>
                  <td className="muted">{entry.supplier}</td>
                  <td className="price">{formatCost(entry.cost)}</td>
                  <td><button className="button primary small" aria-label={`取号 ${entry.name}`} disabled={busy} onClick={() => take(entry, keyword, page)}>取号</button></td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      ) : !error && <div className="empty">{country ? "当前没有符合条件的项目。" : "请选择国家或地区。"}</div>}
      {(page > 1 || data?.has_more) && <PageControls page={page} hasMore={!loading && !!data?.has_more} move={setPage} />}
    </section>
  );
}

function ReviewForm({ order, complete }: { order: OrderDetail; complete: (order: OrderDetail) => void }) {
  const action = order.last_action;
  const [decision, setDecision] = useState("inconclusive");
  const [reference, setReference] = useState("");
  const [requestId, setRequestId] = useState("");
  const [phone, setPhone] = useState("");
  const [expired, setExpired] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!action) return;
    setBusy(true);
    setError("");
    try {
      const updated = await request<OrderDetail>(`/orders/${order.id}/reconcile`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          action_id: action.id, decision, reference: reference.trim(),
          ...(decision === "allocated" && { request_id: requestId.trim(), phone: phone.trim(), expired }),
        }),
      }, (result) => isOrderDetail(result) && result.id === order.id);
      complete(updated);
      setReference("");
    } catch (failure) {
      setError(errorText(failure));
    } finally {
      setBusy(false);
    }
  }

  return (
    <form className="review-form" onSubmit={submit}>
      <h3>记录供应商核对结果</h3>
      <label>核对结论
        <select value={decision} onChange={(e) => setDecision(e.target.value)}>
          <option value="inconclusive">证据不足，继续待核对</option>
          {action?.kind === "release"
            ? <option value="released">确认已释放</option>
            : <option value="allocated">确认已取号</option>}
          <option value="not_applied">确认原动作未生效</option>
        </select>
      </label>
      {decision === "allocated" && (
        <>
          <label>上游请求编号<input required maxLength={96} value={requestId} onChange={(e) => setRequestId(e.target.value)} /></label>
          <label>手机号<input required maxLength={48} type="tel" value={phone} onChange={(e) => setPhone(e.target.value)} /></label>
          <label className="checkbox"><input type="checkbox" checked={expired} onChange={(e) => setExpired(e.target.checked)} />供应商确认号码已过期</label>
        </>
      )}
      <label>证据引用<input minLength={2} maxLength={160} required value={reference} onChange={(e) => setReference(e.target.value)} placeholder="供应商记录编号或核对说明" /></label>
      {error && <div className="alert error" role="alert">{error}</div>}
      <button className="button primary" disabled={busy} type="submit">保存核对结果</button>
    </form>
  );
}

function OrderPanel({
  order, loading, error, busy, change, complete, notify, retry,
}: {
  order: OrderDetail | null; loading: boolean; error: string; busy: boolean;
  change: (kind: "release" | "reuse", order: OrderDetail) => void;
  complete: (order: OrderDetail) => void; notify: (message: string, isError?: boolean) => void;
  retry: () => void;
}) {
  async function copy(value: string, title: string) {
    try {
      await navigator.clipboard.writeText(value);
      notify(`${title}已复制`);
    } catch {
      notify("无法访问剪贴板，可选中文本手动复制。", true);
    }
  }

  const code = order?.code && order.code_visible_until && Date.parse(order.code_visible_until) > Date.now() ? order.code : null;

  return (
    <section className="card order-panel" aria-labelledby="order-heading">
      <div className="section-head">
        <div><h2 id="order-heading">当前订单</h2><p>查看号码和验证码。</p></div>
        {order && <Status status={order.status} />}
      </div>
      {error && <div className="alert error" role="alert">
        {error} <button className="text-button" type="button" onClick={retry}>重试</button>
      </div>}
      {order ? (
        <div aria-live="polite">
          <div className="order-context">
            <strong>{order.service_name}</strong>
            <span>{order.country_name} · {order.supplier}</span>
          </div>
          <div className="result-field">
            <span>手机号码</span>
            <div><strong className="phone-value">{order.phone ?? "等待分配"}</strong>
              {order.phone && <button className="button secondary small" onClick={() => copy(order.phone!, "手机号")}>复制</button>}
            </div>
          </div>
          <div className={`result-field code-field ${code ? "code-ready" : ""}`}>
            <span>短信验证码</span>
            <div><strong className="code-value">{code ?? (order.status === "received" ? "展示已到期" : "——")}</strong>
              {code && <button className="button secondary small" onClick={() => copy(code, "验证码")}>复制</button>}
            </div>
            {code && <small>展示至 {formatDate(order.code_visible_until)}</small>}
          </div>
          {order.last_error && <p className="order-error">{messageFor(order.last_error)}</p>}
          <dl className="order-meta">
            <div><dt>订单编号</dt><dd title={order.id}>{order.id}</dd></div>
            {order.request_id && <div><dt>上游编号</dt><dd>{order.request_id}</dd></div>}
            {order.last_action && <div><dt>最近动作</dt><dd>{actionLabels[order.last_action.kind]} · {actionStatusLabels[order.last_action.status]}</dd></div>}
            {order.last_action?.review_reference && <div><dt>核对记录</dt><dd>{order.last_action.review_reference}</dd></div>}
          </dl>
          <div className="order-actions">
            {order.can_release && <button className="button danger" disabled={busy} onClick={() => change("release", order)}>释放号码</button>}
            {order.can_reuse && <button className="button secondary" disabled={busy} onClick={() => change("reuse", order)}>复用号码</button>}
          </div>
          {order.status === "review" && order.last_action?.status === "unknown" && <ReviewForm key={order.last_action.id} order={order} complete={complete} />}
        </div>
      ) : !error && (
        <div className="empty order-empty">
          <span className="empty-receiver" aria-hidden="true" />
          <strong>{loading ? "正在读取订单" : "暂无选中的订单"}</strong>
          <span>{loading ? "正在同步本地状态…" : "取号后，号码和验证码会显示在这里。"}</span>
        </div>
      )}
    </section>
  );
}

function OrderList({
  data, selectedId, select, view, filter, setFilter, setPage, loading, error, retry,
}: {
  data: OrderPage; selectedId: string | null; select: (id: string) => void; view: View;
  filter: string; setFilter: (value: string) => void; setPage: (page: number) => void;
  loading: boolean; error: string; retry: () => void;
}) {
  const showPager = view !== "workbench";
  return (
    <section className="card order-list" aria-labelledby="history-heading">
      <div className="section-head">
        <div><h2 id="history-heading">{view === "workbench" ? "最近订单" : view === "review" ? "待核对订单" : "订单记录"}</h2>
          <p>{showPager ? `共 ${data.total} 笔` : "从记录中打开订单详情。"}</p></div>
        {view === "history" && (
          <select aria-label="筛选订单状态" className="compact-select" value={filter} onChange={(e) => setFilter(e.target.value)}>
            <option value="">全部状态</option>
            {Object.entries(statusLabels).map(([value, label]) => <option key={value} value={value}>{label}</option>)}
          </select>
        )}
      </div>
      {error && <div className="alert error" role="alert">
        {error} <button className="text-button" type="button" onClick={retry}>重试</button>
      </div>}
      {data.items.length ? (
        <div className="table-scroll">
          <table className="orders-table">
            <thead><tr><th>订单</th><th>项目</th><th>手机号</th><th>状态</th><th>创建时间</th></tr></thead>
            <tbody>
              {data.items.map((item) => (
                <tr key={item.id} className={item.id === selectedId ? "selected" : undefined}>
                  <td><button className="text-button order-link" title={item.id} onClick={() => select(item.id)}>{item.id.slice(0, 8)}</button></td>
                  <td><strong>{item.service_name}</strong><small>{item.country_name}</small></td>
                  <td className="mono">{item.masked_phone ?? "—"}</td>
                  <td><Status status={item.status} /></td>
                  <td className="muted date">{formatDate(item.created_at)}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      ) : !error && <div className="empty">{loading ? "正在读取订单…" : view === "review" ? "没有待核对订单。" : "暂无订单记录。"}</div>}
      {showPager && (data.page > 1 || data.total > data.size) && (
        <PageControls page={data.page} hasMore={data.page * data.size < data.total} move={setPage} />
      )}
    </section>
  );
}

function Workspace({ session }: { session: Session }) {
  const [view, setView] = useState(viewFromHash);
  const [filter, setFilter] = useState("");
  const [page, setPage] = useState(1);
  const [orderList, setOrderList] = useState<{ query: string; data: OrderPage } | null>(null);
  const [listLoading, setListLoading] = useState(true);
  const [listError, setListError] = useState("");
  const [listVersion, setListVersion] = useState(0);
  const [selectedId, setSelectedId] = useState(() => {
    try { return sessionStorage.getItem(selectedOrderKey); } catch { return null; }
  });
  const [detail, setDetail] = useState<OrderDetail | null>(null);
  const [detailError, setDetailError] = useState("");
  const [detailVersion, setDetailVersion] = useState(0);
  const [busy, setBusy] = useState(false);
  const [notice, setNotice] = useState<{ message: string; error: boolean } | null>(null);

  const orderParams = new URLSearchParams({
    page: String(view === "workbench" ? 1 : page),
    size: view === "workbench" ? "5" : "10",
  });
  if (view === "review") orderParams.set("status", "review");
  else if (view === "history" && filter) orderParams.set("status", filter);
  const orderQuery = orderParams.toString();

  function notify(message: string, error = false) {
    setNotice({ message, error });
  }

  function selectOrder(id: string) {
    setSelectedId(id);
    setDetailVersion((value) => value + 1);
    try {
      sessionStorage.setItem(selectedOrderKey, id);
    } catch {
      // Keep the current selection when session storage is unavailable.
    }
  }

  function reloadOrders() {
    setListVersion((value) => value + 1);
  }

  useEffect(() => {
    const move = () => { setView(viewFromHash()); setPage(1); };
    window.addEventListener("hashchange", move);
    return () => window.removeEventListener("hashchange", move);
  }, []);

  useEffect(() => {
    const controller = new AbortController();
    setListLoading(true);
    setListError("");
    request<OrderPage>(`/orders?${orderQuery}`, { signal: controller.signal }, isOrderPage)
      .then((result) => {
        if (!controller.signal.aborted) setOrderList({ query: orderQuery, data: result });
      })
      .catch((failure: unknown) => {
        if (!controller.signal.aborted) setListError(errorText(failure));
      })
      .finally(() => { if (!controller.signal.aborted) setListLoading(false); });
    return () => controller.abort();
  }, [orderQuery, listVersion]);

  useEffect(() => {
    if (!selectedId) return;
    const orderId = selectedId;
    const controller = new AbortController();
    let timer: number | undefined;
    let lastFingerprint: string | undefined;
    setDetail((current) => current?.id === selectedId ? current : null);
    setDetailError("");
    async function load() {
      try {
        const order = await request<OrderDetail>(`/orders/${encodeURIComponent(orderId)}`,
          { signal: controller.signal }, (result) => isOrderDetail(result) && result.id === orderId);
        if (controller.signal.aborted) return;
        const fingerprint = `${order.status}:${order.last_action?.status}`;
        if (lastFingerprint !== undefined && lastFingerprint !== fingerprint) {
          setListVersion((value) => value + 1);
        }
        lastFingerprint = fingerprint;
        setDetail(order);
        setDetailError("");
        if (isProcessing(order)) timer = window.setTimeout(load, 5000);
      } catch (failure) {
        if (!controller.signal.aborted) setDetailError(errorText(failure));
      }
    }
    void load();
    return () => { controller.abort(); window.clearTimeout(timer); };
  }, [selectedId, detailVersion]);

  useEffect(() => {
    if (!detail?.code || !detail.code_visible_until) return;
    const remaining = Date.parse(detail.code_visible_until) - Date.now();
    const timer = window.setTimeout(() => {
      setDetail((current) => current?.id === detail.id ? { ...current, code: null } : current);
    }, Math.max(0, remaining));
    return () => window.clearTimeout(timer);
  }, [detail?.id, detail?.code, detail?.code_visible_until]);

  async function createOrder(entry: Service, keyword: string, servicePage: number) {
    setBusy(true);
    setNotice(null);
    try {
      const result = await enqueue("/orders", {
        service_id: entry.service_id, country: entry.country_code, keyword, page: servicePage,
      });
      selectOrder(result.order_id);
      reloadOrders();
      notify("取号请求已提交。");
    } catch (failure) {
      notify(errorText(failure), true);
    } finally {
      setBusy(false);
    }
  }

  async function changeOrder(kind: "release" | "reuse", order: OrderDetail) {
    if (kind === "reuse" && !window.confirm("同号复用可能产生费用。确认发起复用吗？")) return;
    setBusy(true);
    try {
      const result = await enqueue(`/orders/${order.id}/${kind}`);
      selectOrder(result.order_id);
      reloadOrders();
      notify(kind === "release" ? "释放请求已提交。" : "复用请求已提交。");
    } catch (failure) {
      notify(errorText(failure), true);
    } finally {
      setBusy(false);
    }
  }

  async function signOut() {
    try {
      await logout();
    } catch (failure) {
      notify(errorText(failure), true);
    }
  }

  const currentDetail = detail?.id === selectedId ? detail : null;
  const currentOrders = orderList?.query === orderQuery ? orderList.data : { ...emptyOrders, page };
  const list = <OrderList data={currentOrders} selectedId={selectedId} select={selectOrder} view={view} filter={filter}
    setFilter={(value) => { setFilter(value); setPage(1); }} setPage={setPage} loading={listLoading} error={listError} retry={reloadOrders} />;

  return (
    <div className="workspace">
      <aside className="sidebar">
        <Brand />
        <nav aria-label="工作台导航">
          {Object.entries(views).map(([key, label]) => (
            <a key={key} href={`#${key}`} aria-current={view === key ? "page" : undefined}>{label}</a>
          ))}
        </nav>
        <div className="sidebar-footer">
          <span className={`environment ${session.provider === "mock" ? "mock" : ""}`}>
            <span aria-hidden="true" />{session.provider === "mock" ? "模拟环境" : "鲁班短信"}
          </span>
          <div className="user-row">
            <span className="avatar" aria-hidden="true">{session.username.slice(0, 1).toUpperCase()}</span>
            <strong>{session.username}</strong>
            <button className="logout" onClick={signOut}>退出</button>
          </div>
        </div>
      </aside>
      <main className="content">
        <header className="page-heading">
          <h1>{views[view]}</h1>
          <p>{
            view === "workbench" ? "手动取号，实时查看收到的验证码。"
              : view === "history" ? "查看通过此工作台创建的号码与订单状态。"
                : "根据供应商记录核对结果不明的操作。"
          }</p>
        </header>
        {notice && <div className={`alert notice ${notice.error ? "error" : "success"}`} role={notice.error ? "alert" : "status"}>
          {notice.message}<button className="text-button" onClick={() => setNotice(null)}>关闭</button>
        </div>}
        <div className="canvas">
          {view === "workbench" ? <Catalog take={createOrder} busy={busy} mockMode={session.provider === "mock"} /> : list}
          <OrderPanel order={currentDetail} loading={selectedId !== null && currentDetail === null} error={detailError}
            busy={busy} change={changeOrder} notify={notify}
            retry={() => { setDetailVersion((value) => value + 1); reloadOrders(); }}
            complete={(order) => {
              setDetail(order); reloadOrders(); setDetailVersion((value) => value + 1);
            }} />
        </div>
        {view === "workbench" && list}
      </main>
    </div>
  );
}

export default function App() {
  const [session, setSession] = useState<Session | null>(null);
  const [loading, setLoading] = useState(true);
  const [initialError, setInitialError] = useState("");
  const [connectionVersion, setConnectionVersion] = useState(0);

  useEffect(() => {
    const unsubscribe = subscribe(setSession);
    let active = true;
    refresh().catch((failure: unknown) => {
      if (active) setInitialError(errorText(failure));
    }).finally(() => {
      if (active) setLoading(false);
    });
    return () => { active = false; unsubscribe(); };
  }, [connectionVersion]);

  if (loading) return <main className="login-page"><div className="login-card" role="status">正在连接工作台…</div></main>;
  return session ? <Workspace session={session} /> : <LoginPage initialError={initialError} retryConnection={() => {
    setLoading(true);
    setInitialError("");
    setConnectionVersion((value) => value + 1);
  }} />;
}
