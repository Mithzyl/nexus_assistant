"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import { ChevronDown, History, Pencil, Plus, RefreshCw, Trash2 } from "lucide-react";

import { apiRequest, pa, ApiError } from "@/lib/mobile/api";
import { MemoryAttribution, type MemorySource } from "./memory-attribution";
import { MemoryCandidateReview, type CandidateChoice } from "./memory-candidate-review";
import { MemoryHistory } from "./memory-history";
import { ConfirmDialog, EmptyState, ErrorCard, LoadingCard, Pill, Sheet } from "./ui";

type Typed = Record<string, string | number | number[]> & {
  memory_type: string;
};

interface Entry {
  entry_id: string;
  version: number;
  status: string;
  text: string;
  sensitive: boolean;
  typed_data?: Typed;
  app_data?: unknown;
  source?: MemorySource;
  updated_at?: string;
}

interface Page {
  items: Entry[];
  next_offset: number | null;
}

interface Settings {
  enabled: boolean;
  version: number;
  conversation_analysis?: { enabled: boolean; version: number; available: boolean };
}

interface Result {
  entry_id?: string;
  enabled?: boolean;
  version: number;
  applied_version?: number;
  status?: string;
}

interface LoadFailure {
  message: string;
  error?: ApiError;
}

const labels: Record<string, string> = {
  label: "名称",
  address: "地址",
  coordinate_system: "坐标系",
  latitude: "纬度（可选）",
  longitude: "经度（可选）",
  origin: "出发地",
  destination: "目的地",
  travel_mode: "出行方式",
  weekdays: "星期（1 为周一，用逗号分隔）",
  timezone: "时区",
  preferred_departure: "出发时间（可选）",
  activity: "活动",
  preferred_time: "偏好时间",
  occurred_on: "发生日期",
  description: "经历",
  lesson: "经验（可选）",
};

const fields: Record<string, string[]> = {
  place: ["label", "address", "coordinate_system", "latitude", "longitude"],
  commute_preference: ["origin", "destination", "travel_mode", "weekdays", "timezone", "preferred_departure"],
  time_preference: ["activity", "preferred_time", "timezone"],
  experience: ["occurred_on", "description", "lesson"],
};

const options: Record<string, string[]> = {
  coordinate_system: ["WGS84", "GCJ02", "BD09"],
  travel_mode: ["walk", "bicycle", "transit", "drive"],
};

const optionLabels: Record<string, string> = {
  WGS84: "卫星定位",
  GCJ02: "高德地图",
  BD09: "百度地图",
  walk: "步行",
  bicycle: "骑行",
  transit: "公共交通",
  drive: "驾车",
};

const kindLabels: Record<string, string> = {
  place: "地点",
  commute_preference: "通勤偏好",
  time_preference: "时间偏好",
  experience: "过往经历",
};

function clearNewMemoryHash() {
  if (typeof window !== "undefined" && window.location.hash === "#new-memory") {
    window.history.replaceState(null, "", window.location.pathname + window.location.search);
  }
}

/** A confirmed preference stays saved while the owner has turned off automatic use. */
function statusMeta(status: string, enabled?: boolean): { label: string; tone: "green" | "amber" | "neutral" } {
  if (status === "active") return enabled ? { label: "正在用", tone: "green" } : { label: "已保存", tone: "neutral" };
  if (status === "candidate") return { label: "待确认", tone: "amber" };
  return { label: status === "forgotten" ? "已忘掉" : "记忆", tone: "neutral" };
}

/** Manage personal memories and optional new-chat analysis with independent owner settings. */
export function MemoryManagement({ createRequest = 0 }: { createRequest?: number }) {
  const [pendingAction, setPendingAction] = useState<{
    title: string;
    body: string;
    label: string;
    action: Record<string, unknown>;
  } | null>(null);
  const [historyId, setHistoryId] = useState<string | null>(null);
  const [page, setPage] = useState<Page | null>(null);
  const [settings, setSettings] = useState<Settings | null>(null);
  const [offset, setOffset] = useState(0);
  const [loadError, setLoadError] = useState<LoadFailure | null>(null);
  const [actionError, setActionError] = useState("");
  const [formError, setFormError] = useState("");
  const [notice, setNotice] = useState("");
  const [loading, setLoading] = useState(true);
  const [busy, setBusy] = useState(false);
  const [composerOpen, setComposerOpen] = useState(false);
  const [moreOpen, setMoreOpen] = useState(false);
  const [editing, setEditing] = useState<Entry | null>(null);
  const [text, setText] = useState("");
  const [kind, setKind] = useState("");
  const [values, setValues] = useState<Record<string, string>>({});
  const [sensitive, setSensitive] = useState(false);
  const [confirmedType, setConfirmedType] = useState(false);
  const [undo, setUndo] = useState<Result | null>(null);
  const operation = useRef<{ signature: string; key: string } | null>(null);
  const locked = useRef(false);
  const generation = useRef(0);
  const lastCreateRequest = useRef(createRequest);
  const editingRef = useRef<Entry | null>(null);
  const kindRef = useRef("");
  editingRef.current = editing;
  kindRef.current = kind;

  /** Fetch a fresh page and settings together; retain an explicit error on failure. */
  const load = useCallback(async (at: number) => {
    const current = ++generation.current;
    setLoading(true);
    setLoadError(null);
    try {
      const [p, s] = await Promise.all([
        apiRequest<Page>(pa(`/memory?offset=${at}&limit=20`)),
        apiRequest<Settings>(pa("/memory/settings")),
      ]);
      if (current === generation.current) {
        setPage(p);
        setSettings(s);
        setOffset(at);
      }
    } catch (caught) {
      if (current === generation.current) {
        const message = caught instanceof Error && caught.message ? caught.message : "暂时无法读取个人记忆。";
        setLoadError({
          message,
          error: caught instanceof ApiError ? caught : undefined,
        });
      }
      throw caught;
    } finally {
      if (current === generation.current) {
        setLoading(false);
      }
    }
  }, []);

  const fetchPage = useCallback((at: number) => {
    setActionError("");
    void load(at).catch(() => undefined);
  }, [load]);

  useEffect(() => {
    void load(0).catch(() => undefined);
    return () => {
      generation.current += 1;
    };
  }, [load]);

  /** Reset confirmation whenever the edited content or type changes. */
  function changeForm() {
    operation.current = null;
    setFormError("");
    setConfirmedType(false);
    setSensitive(false);
  }

  function resetForm() {
    operation.current = null;
    setEditing(null);
    setText("");
    setKind("");
    setValues({});
    setSensitive(false);
    setConfirmedType(false);
    setMoreOpen(false);
    setFormError("");
  }

  const openCreate = useCallback(() => {
    if (editingRef.current) {
      operation.current = null;
      setEditing(null);
      setText("");
      setKind("");
      setValues({});
      setSensitive(false);
      setConfirmedType(false);
      setMoreOpen(false);
    } else {
      setMoreOpen(Boolean(kindRef.current));
    }
    setFormError("");
    setComposerOpen(true);
  }, []);

  useEffect(() => {
    if (createRequest > 0 && createRequest !== lastCreateRequest.current) {
      lastCreateRequest.current = createRequest;
      openCreate();
    }
  }, [createRequest, openCreate]);

  useEffect(() => {
    const syncHash = () => {
      if (window.location.hash === "#new-memory") openCreate();
    };
    syncHash();
    window.addEventListener("hashchange", syncHash);
    return () => window.removeEventListener("hashchange", syncHash);
  }, [openCreate]);

  function closeComposer() {
    if (busy) return;
    setComposerOpen(false);
    setFormError("");
    clearNewMemoryHash();
  }

  function cancelComposer() {
    if (busy) return;
    if (editing) {
      resetForm();
    } else {
      setFormError("");
    }
    setComposerOpen(false);
    clearNewMemoryHash();
  }

  /** Preserve typed and legacy data when correcting an existing entry. */
  function edit(entry: Entry) {
    changeForm();
    const entryKind = entry.typed_data?.memory_type ?? "";
    setEditing(entry);
    setText(entry.text);
    setKind(entryKind);
    setValues(
      Object.fromEntries(
        Object.entries(entry.typed_data ?? {})
          .filter(([k]) => k !== "memory_type")
          .map(([k, v]) => [k, String(v)]),
      ),
    );
    setMoreOpen(Boolean(entryKind));
    setComposerOpen(true);
  }

  /** Keep the owner's confirmed choice even if refreshing the list fails, without replaying an older revision. */
  function applySettingReceipt(action: unknown, { enabled, version }: Result) {
    if (typeof enabled !== "boolean" || !Number.isInteger(version)) return;
    setSettings((current) => {
      if (!current) return current;
      if (action === "settings" && version >= current.version) {
        return { ...current, enabled, version };
      }
      const analysis = current.conversation_analysis;
      if (action === "conversation_analysis" && analysis && version >= analysis.version) {
        return { ...current, conversation_analysis: { ...analysis, enabled, version } };
      }
      return current;
    });
  }

  /** Keep the request key across retries and use the server's receipt before reloading either switch. */
  async function mutate(body: Record<string, unknown>) {
    if (locked.current) return;
    locked.current = true;
    setBusy(true);
    const isFormAction = body.action === "save" || body.action === "correct";
    if (isFormAction) setFormError("");
    else setActionError("");
    setNotice("");
    const signature = JSON.stringify(body);
    if (operation.current?.signature !== signature) {
      operation.current = { signature, key: crypto.randomUUID() };
    }
    try {
      const result = await apiRequest<Result>(pa("/memory/commands"), {
        method: "POST",
        body: { ...body, key: operation.current.key },
      });
      operation.current = null;
      applySettingReceipt(body.action, result);
      setUndo(
        result.entry_id && result.applied_version === result.version && body.action !== "undo"
          ? result
          : null,
      );
      setNotice(
        result.status === "candidate"
          ? "已提交待确认"
          : body.action === "forget"
            ? "已删除这条记忆"
            : body.action === "undo"
              ? "已撤销"
              : body.action === "settings" || body.action === "conversation_analysis"
                ? "记忆设置已更新。"
                : "已保存。",
      );
      if (isFormAction) {
        resetForm();
        setComposerOpen(false);
        clearNewMemoryHash();
      }
      await load(0).catch(() => undefined);
    } catch (caught) {
      const message = caught instanceof Error ? caught.message : "操作失败，保存结果未知。";
      const isConflict =
        caught instanceof ApiError &&
        caught.status === 409 &&
        ["memory_version_conflict", "memory_request_conflict", "nexus_conflict"].includes(caught.code);

      if (isConflict) {
        operation.current = null;
        setUndo(null);
        if (body.action === "correct") {
          resetForm();
          setComposerOpen(false);
          clearNewMemoryHash();
          setActionError(message);
        } else if (isFormAction) {
          setFormError(message);
        } else {
          setActionError(message);
        }
        await load(0).catch(() => {
          const conflictFallback = "操作冲突且刷新失败，请重新加载后确认。";
          if (isFormAction && body.action === "save") setFormError(conflictFallback);
          else setActionError(conflictFallback);
        });
      } else if (isFormAction) {
        setFormError(message);
      } else {
        setActionError(message);
      }
    } finally {
      locked.current = false;
      setBusy(false);
    }
  }

  /** Reload the visible page after a review or a conflicting edit from another client. */
  function reviewed(choice?: CandidateChoice) {
    setActionError("");
    setNotice(choice === "confirm" ? "已记住。" : choice === "forget" ? "已拒绝。" : "记忆已有变化，请查看最新内容。");
    void load(offset).catch(() => undefined);
  }

  /** Submit compatible business fields without inventing coordinates or changing retained source history. */
  function save() {
    let typed: Typed | undefined;
    if (kind) {
      typed = { memory_type: kind };
      for (const field of fields[kind]) {
        const value = values[field];
        if (!value) continue;
        typed[field] =
          field === "weekdays"
            ? value.split(",").map((v) => Number(v.trim()))
            : ["latitude", "longitude"].includes(field)
              ? Number(value)
              : value;
      }
    }
    void mutate({
      action: editing ? "correct" : "save",
      text,
      confirmed_sensitive: sensitive,
      ...(typed ? { typed_data: typed, confirmed_type: confirmedType } : {}),
      ...(editing
        ? {
            entry_id: editing.entry_id,
            expected_version: editing.version,
            ...(editing.app_data ? { app_data: editing.app_data } : {}),
          }
        : {}),
    });
  }

  const analysis = settings?.conversation_analysis;
  const canPaginatePrev = offset > 0;
  const canPaginateNext = page !== null && page.next_offset !== null;
  const showPagination = page !== null && page.items.length > 0 && (canPaginatePrev || canPaginateNext);

  return (
    <div className="memory-page">
      {historyId ? <MemoryHistory key={historyId} entryId={historyId} onClose={() => setHistoryId(null)} /> : null}

      {settings ? (
        <section className="card card--tight" aria-label="个人记忆设置">
          <div className="memory-settings">
            <div className="memory-settings__info">
              <div className="memory-settings__head">
                <p id="memory-setting-title" className="memory-settings__title">助手参考记忆</p>
                <Pill tone={settings.enabled ? "green" : "neutral"}>
                  {settings.enabled ? "已开启" : "已关闭"}
                </Pill>
              </div>
              <p className="memory-settings__desc">
                {settings.enabled
                  ? "助手会参考你确认过的偏好。"
                  : "记忆仍会保留，助手暂不参考。"}
              </p>
            </div>
            <button
              type="button"
              role="switch"
              className="switch"
              aria-checked={settings.enabled}
              aria-label={settings.enabled ? "关闭记忆" : "开启记忆"}
              disabled={busy || loading}
              onClick={() =>
                setPendingAction({
                  title: settings.enabled ? "关闭记忆？" : "开启记忆？",
                  body: settings.enabled ? "已保存的记忆会保留。" : "开启后，助手可以参考记忆。",
                  label: settings.enabled ? "关闭记忆" : "开启记忆",
                  action: {
                    action: "settings",
                    enabled: !settings.enabled,
                    expected_version: settings.version,
                  },
                })
              }
            />
          </div>
          {analysis ? (
            <div className="memory-settings">
              <div className="memory-settings__info">
                <div className="memory-settings__head">
                  <p className="memory-settings__title">后台分析新对话</p>
                  {!analysis.available ? <Pill tone="neutral">服务尚未启用</Pill> : null}
                </div>
                <p id="analysis-setting-description" className="memory-settings__desc">
                  {!analysis.enabled
                    ? "已关闭。重新开启也不会补看之前的对话。"
                    : !analysis.available
                      ? "服务启用后，只整理新对话。你可以提前关闭。"
                      : settings.enabled
                        ? "只整理开启后发来的新对话，发现的偏好由你确认。"
                        : "只整理新对话中的话题，不提取个人偏好。"}
                </p>
              </div>
              <button
                type="button"
                role="switch"
                className="switch"
                aria-checked={analysis.enabled}
                aria-label={analysis.enabled ? "关闭后台分析新对话" : "开启后台分析新对话"}
                aria-describedby="analysis-setting-description"
                disabled={busy || loading}
                onClick={() =>
                  setPendingAction({
                    title: analysis.enabled ? "关闭后台分析新对话？" : "开启后台分析新对话？",
                    body: analysis.enabled
                      ? "未整理完的对话会跳过，已有的话题和记忆会保留。"
                      : analysis.available
                        ? "助手只会把开启后发来的新对话交给模型整理。"
                        : "服务启用后，助手只把新对话交给模型整理。",
                    label: analysis.enabled ? "关闭分析" : "开启分析",
                    action: {
                      action: "conversation_analysis",
                      enabled: !analysis.enabled,
                      expected_version: analysis.version,
                    },
                  })
                }
              />
            </div>
          ) : null}
        </section>
      ) : null}

      {notice || undo ? (
        <div className="notice notice--green memory-banner" role="status">
          <span>{notice || "记忆已更新。"}</span>
          {undo ? (
            <button
              type="button"
              className="link-button link-button--inline"
              style={{ color: "var(--m-green)" }}
              disabled={busy}
              onClick={() =>
                setPendingAction({
                  title: "撤销刚才的记忆修改？",
                  body: "会恢复刚才修改前的记忆。",
                  label: "撤销改动",
                  action: {
                    action: "undo",
                    entry_id: undo.entry_id,
                    expected_version: undo.applied_version,
                  },
                })
              }
            >
              撤销改动
            </button>
          ) : null}
        </div>
      ) : null}

      {actionError ? (
        <div className="notice notice--red memory-banner" role="alert">
          <span>{actionError}</span>
        </div>
      ) : null}

      {loadError && page ? (
        <div className="notice notice--red memory-banner" role="alert">
          <span>{loadError.message}</span>
          <button
            type="button"
            className="link-button link-button--danger link-button--inline"
            disabled={busy || loading}
            onClick={() => fetchPage(offset)}
          >
            重试
          </button>
        </div>
      ) : null}

      <section className="m-stack-10" aria-label="个人记忆管理">
        <div className="memory-list-head">
          <div className="memory-list-head__title">
            <h2>记忆列表</h2>
            {page && page.items.length > 0 ? (
              <span className="micro">
                {offset > 0 ? `第 ${Math.floor(offset / 20) + 1} 页 · ` : ""}
                {page.items.length} 条
              </span>
            ) : null}
          </div>
          <button
            type="button"
            className="memory-refresh"
            aria-label="刷新记忆"
            disabled={busy || loading}
            onClick={() => fetchPage(offset)}
          >
            <RefreshCw size={13} strokeWidth={1.7} aria-hidden="true" />
            {loading && page ? "刷新中…" : "刷新记忆"}
          </button>
        </div>

        {loading && !page ? (
          <div role="status">
            <LoadingCard label="正在读取记忆…" />
          </div>
        ) : loadError && !page ? (
          <ErrorCard
            error={loadError.error}
            message={loadError.message}
            onRetry={() => fetchPage(offset)}
          />
        ) : page && page.items.length === 0 ? (
          offset === 0 ? (
            <EmptyState
              title="还没有个人记忆"
              body="可以先记下常用地点、作息或出行偏好。"
            >
              <button
                type="button"
                className="btn btn--primary btn--small"
                onClick={openCreate}
              >
                <Plus size={15} strokeWidth={2} aria-hidden="true" />
                记一条
              </button>
            </EmptyState>
          ) : (
            <EmptyState
              title="这一页没有更多记忆"
              body="可以返回上一页查看，或记一条新记忆。"
            >
              <div className="action-row" style={{ marginTop: 0 }}>
                <button
                  type="button"
                  className="btn btn--secondary btn--small"
                  disabled={busy || loading}
                  onClick={() => fetchPage(Math.max(0, offset - 20))}
                >
                  上一页
                </button>
                <button
                  type="button"
                  className="btn btn--primary btn--small"
                  onClick={openCreate}
                >
                  <Plus size={15} strokeWidth={2} aria-hidden="true" />
                  记一条
                </button>
              </div>
            </EmptyState>
          )
        ) : page ? (
          <>
            <div className="memory-list">
              {page.items.map((entry) => {
                const status = statusMeta(entry.status, settings?.enabled);
                const typeTag = entry.typed_data?.memory_type
                  ? kindLabels[entry.typed_data.memory_type]
                  : null;
                return (
                  <article key={entry.entry_id} className="card card--tight memory-item">
                    <div className="memory-item__head">
                      <Pill tone={status.tone}>{status.label}</Pill>
                      {typeTag ? <Pill tone="fog">{typeTag}</Pill> : null}
                      {entry.sensitive ? <Pill tone="amber">敏感信息</Pill> : null}
                    </div>
                    <p className="memory-item__text">{entry.text}</p>
                    <div className="memory-item__meta">
                      <MemoryAttribution source={entry.source} text={entry.text} recordedAt={entry.updated_at} />
                    </div>
                    {entry.status === "candidate" ? (
                      <MemoryCandidateReview
                        entryId={entry.entry_id}
                        version={entry.version}
                        onReviewed={reviewed}
                      />
                    ) : null}
                    <div className="memory-item__actions">
                      <button
                        type="button"
                        className="link-button"
                        onClick={() => setHistoryId(entry.entry_id)}
                      >
                        <History size={13} aria-hidden="true" />
                        历史
                      </button>
                      <button
                        type="button"
                        className="link-button"
                        disabled={busy}
                        onClick={() => edit(entry)}
                      >
                        <Pencil size={13} aria-hidden="true" />
                        纠正
                      </button>
                      {entry.status === "active" ? (
                        <button
                          type="button"
                          className="link-button danger-text"
                          disabled={busy}
                          onClick={() =>
                            setPendingAction({
                              title: "忘掉这段记忆？",
                              body: "以后助手不会再用这段记忆。聊天、日历和事项都会保留。",
                              label: "忘掉记忆",
                              action: {
                                action: "forget",
                                entry_id: entry.entry_id,
                                expected_version: entry.version,
                              },
                            })
                          }
                        >
                          <Trash2 size={13} aria-hidden="true" />
                          忘掉
                        </button>
                      ) : null}
                    </div>
                  </article>
                );
              })}
            </div>
            {showPagination ? (
              <div className="memory-pagination" aria-label="记忆分页">
                {canPaginatePrev ? (
                  <button
                    type="button"
                    className="btn btn--secondary btn--small"
                    disabled={busy || loading}
                    onClick={() => fetchPage(Math.max(0, offset - 20))}
                  >
                    上一页
                  </button>
                ) : null}
                {canPaginateNext ? (
                  <button
                    type="button"
                    className="btn btn--secondary btn--small"
                    disabled={busy || loading}
                    onClick={() => fetchPage(page.next_offset!)}
                  >
                    下一页
                  </button>
                ) : null}
              </div>
            ) : null}
          </>
        ) : null}
      </section>

      <Sheet
        title={editing ? "纠正记忆" : "新增记忆"}
        open={composerOpen}
        stickyHeader
        onClose={closeComposer}
      >
        <form
          id="new-memory"
          className="m-stack-12"
          onSubmit={(event) => {
            event.preventDefault();
            save();
          }}
        >
          <label className="field" style={{ marginBottom: 0 }}>
            <span className="field__label">内容</span>
            <textarea
              className="textarea"
              required
              maxLength={4000}
              rows={4}
              placeholder="例如：工作日 8:30 上班，优先坐地铁"
              value={text}
              onChange={(event) => {
                changeForm();
                setText(event.target.value);
              }}
            />
            <span className="field__hint memory-form-counter">{text.length} / 4000</span>
          </label>

          <details
            className="memory-more"
            open={moreOpen}
            onToggle={(event) => {
              const next = event.currentTarget.open;
              setMoreOpen((current) => (current === next ? current : next));
            }}
          >
            <summary className="memory-more__summary">
              <span>更多选项</span>
              <span className="flex items-center gap-6 micro">
                {kind ? kindLabels[kind] ?? kind : "普通文字"}
                <ChevronDown
                  size={15}
                  aria-hidden="true"
                  style={{
                    transform: moreOpen ? "rotate(180deg)" : undefined,
                    transition: "transform 0.16s ease",
                  }}
                />
              </span>
            </summary>
            <div className="memory-more__body m-stack-10">
              <label className="field" style={{ marginBottom: 0 }}>
                <span className="field__label">类型</span>
                <select
                  className="select"
                  value={kind}
                  disabled={!!editing?.typed_data}
                  onChange={(event) => {
                    changeForm();
                    setKind(event.target.value);
                    setValues({});
                  }}
                >
                  <option value="">普通文字</option>
                  <option value="place">地点</option>
                  <option value="commute_preference">通勤偏好</option>
                  <option value="time_preference">时间偏好</option>
                  <option value="experience">过往经历</option>
                </select>
              </label>
              {(fields[kind] ?? []).map((field) => (
                <label key={field} className="field" style={{ marginBottom: 0 }}>
                  <span className="field__label">{labels[field]}</span>
                  {options[field] ? (
                    <select
                      className="select"
                      required
                      value={values[field] ?? ""}
                      onChange={(event) => {
                        changeForm();
                        setValues((current) => ({ ...current, [field]: event.target.value }));
                      }}
                    >
                      <option value="">请选择</option>
                      {options[field].map((value) => (
                        <option key={value} value={value}>
                          {optionLabels[value] ?? value}
                        </option>
                      ))}
                    </select>
                  ) : (
                    <input
                      className="input"
                      type={
                        field === "occurred_on"
                          ? "date"
                          : (field.includes("time") && field !== "timezone") || field === "preferred_departure"
                            ? "time"
                            : "text"
                      }
                      required={!["latitude", "longitude", "preferred_departure", "lesson"].includes(field)}
                      value={values[field] ?? ""}
                      onChange={(event) => {
                        changeForm();
                        setValues((current) => ({ ...current, [field]: event.target.value }));
                      }}
                    />
                  )}
                </label>
              ))}
              {kind ? (
                <label className="check">
                  <input
                    type="checkbox"
                    checked={confirmedType}
                    onChange={(event) => {
                      operation.current = null;
                      setConfirmedType(event.target.checked);
                    }}
                  />
                  <span className="caption" style={{ color: "var(--m-ink)" }}>
                    我已核对以上内容
                  </span>
                </label>
              ) : null}
            </div>
          </details>

          <label className="check">
            <input
              type="checkbox"
              checked={sensitive}
              onChange={(event) => {
                operation.current = null;
                setSensitive(event.target.checked);
              }}
            />
            <span className="caption" style={{ color: "var(--m-ink)" }}>
              我确认保存此内容中的敏感信息（如地址）
            </span>
          </label>

          {formError ? (
            <div className="notice notice--red" role="alert">
              {formError}
            </div>
          ) : null}

          <div className="m-stack-8">
            <button
              type="submit"
              className="btn btn--primary"
              disabled={busy || !text.trim() || (!!kind && !confirmedType)}
            >
              {busy ? "正在处理…" : editing ? "保存纠正" : "保存记忆"}
            </button>
            <button
              type="button"
              className="btn btn--quiet"
              disabled={busy}
              onClick={cancelComposer}
            >
              {editing ? "取消纠正" : "取消"}
            </button>
          </div>
        </form>
      </Sheet>

      <ConfirmDialog
        open={Boolean(pendingAction)}
        title={pendingAction?.title || ""}
        body={pendingAction?.body || ""}
        confirmLabel={pendingAction?.label || ""}
        danger={pendingAction?.action.action === "forget"}
        busy={busy}
        onCancel={() => setPendingAction(null)}
        onConfirm={() => {
          if (pendingAction) void mutate(pendingAction.action).finally(() => setPendingAction(null));
        }}
      />
    </div>
  );
}
