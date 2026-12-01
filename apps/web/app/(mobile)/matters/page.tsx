"use client";

import { useEffect, useRef, useState } from "react";
import Link from "next/link";
import { ArrowDownRight, Plus, RefreshCw } from "lucide-react";

import { useAuth, useUI } from "@/components/mobile/providers";
import { ConfirmDialog, EmptyState, ErrorCard, LoadingCard, LoginRequired, ScreenHeader, Sheet } from "@/components/mobile/ui";
import { useMatters } from "@/lib/mobile/use-matters";
import type { MatterSummary } from "@/lib/mobile/api";
import { matterNextAction } from "@/lib/mobile/format";
import { applyMatterSelection, toggleLoadedMatterGroup } from "@/lib/mobile/matter-selection.mjs";
import { archiveMatter, deleteMatter } from "@/lib/mobile/matters-api";

/** Open a matter with user-facing progress, including older structured-operation records. */
function MatterCard({ matter }: { matter: MatterSummary }) {
  const next = matterNextAction(matter);
  const counts = [matter.schedule_count ? `${matter.schedule_count} 项日程` : "",
    matter.open_todos ? `${matter.open_todos} 项待办` : ""].filter(Boolean).join(" · ");
  const progress = matter.progress_summary?.trim();
  const subtitle = progress && progress !== matter.title && progress !== next ? progress : counts;
  return (
    <Link href={`/matters/${matter.matter_id}`} className="card matter-card">
      <span className="card-title" style={{display:"block"}}>{matter.title}</span>
      {subtitle ? <span className="matter-card__progress">{subtitle}</span> : null}
      {next && next !== matter.title ? <span className="matter-card__next"><ArrowDownRight size={14}/>{next}</span> : null}
    </Link>
  );
}

/** Reset private lists and selections whenever the authenticated account changes. */
export default function MattersPage() {
  const { state, user } = useAuth();
  return <AccountMatters key={user?.user_id ?? state} signedIn={state === "signedIn"} accountId={user?.user_id ?? null} />;
}

/** Browse this account's matters and act on explicit selections. */
function AccountMatters({ signedIn, accountId }: { signedIn: boolean; accountId: string | null }) {
  const { openCapture } = useUI();
  const matters = useMatters(signedIn, accountId);

  const [managing, setManaging] = useState(false);
  const [selected, setSelected] = useState<string[]>([]);
  const [confirming, setConfirming] = useState<"delete" | "archive" | null>(null);
  const [busy, setBusy] = useState(false);
  const [feedback, setFeedback] = useState("");
  const running = useRef(false);
  const mounted = useRef(false);
  const [finishTodos, setFinishTodos] = useState(true);
  const [cancelSchedules, setCancelSchedules] = useState(true);
  const [cancelReminders, setCancelReminders] = useState(true);
  useEffect(() => {
    mounted.current = true;
    return () => { mounted.current = false; };
  }, []);
  const rows = matters.items.filter(row => selected.includes(row.matter_id));

  /** Keep successful writes, refresh server versions, and leave failed matters selected. */
  async function applySelection() {
    if (!confirming || running.current) return;
    running.current = true;
    setBusy(true);
    try {
      const result = await applyMatterSelection(rows, async (row) => {
        if (!mounted.current) throw Error("已离开事项列表");
        if (confirming === "delete") return deleteMatter(row.matter_id);
        return archiveMatter(row.matter_id, {
          expected_version: row.version,
          complete_open_todos: finishTodos,
          cancel_future_schedules: cancelSchedules,
          cancel_reminders: cancelReminders,
        });
      });
      if (!mounted.current) return;
      setSelected(result.failedIds);
      setFeedback(`已${confirming === "delete" ? "删除" : "归档"} ${result.succeeded} 项` +
        (result.failedIds.length ? `，还有 ${result.failedIds.length} 项未确认，请核对后再试。` : "。"));
      matters.refresh();
    } finally {
      running.current = false;
      setBusy(false);
      setConfirming(null);
    }
  }

  const groups: Array<{ status: "active" | "waiting" | "archived"; label: string }> = [
    { status: "active", label: "正在推进" },
    { status: "waiting", label: "跟进中" },
    { status: "archived", label: "已归档" },
  ];

  return (
    <div className="m-screen m-stack-24 matters-page" style={{ paddingBottom: 40 }}>
      <ScreenHeader
        title="事项"
        subtitle="把长期的事拆成下一步"
        action={
          <div className="flex items-center gap-6">
            <button
              type="button"
              className="icon-button"
              onClick={matters.refresh}
              disabled={matters.loading}
              aria-label="刷新事项"
              title="刷新事项"
            >
              <RefreshCw size={17} strokeWidth={1.5} />
            </button>
            <button
              type="button"
              className="icon-button"
              onClick={() => openCapture("choose")}
              aria-label="新建事项"
              title="新建事项"
            >
              <Plus size={18} strokeWidth={1.5} />
            </button>
          </div>
        }
      />

      {signedIn && (matters.items.length > 0 || managing) ? <div className="action-row" style={{padding:"0 var(--m-gutter)", flexWrap:"wrap"}}>
        <button className="link-button" disabled={busy} onClick={() => {setManaging(!managing); setSelected([]);setFeedback("");}}>
          {managing ? "退出多选" : "多选管理"}</button>
        {managing ? <>
          <span>已选 {rows.length} 项</span>
          <button className="link-button" disabled={busy || !rows.length || rows.some(row=>row.status==="archived")}
            onClick={() => {
              setFinishTodos(true);
              setCancelSchedules(true);
              setCancelReminders(true);
              setConfirming("archive");
            }}>批量归档</button>
          <button className="link-button danger-text" disabled={busy || !rows.length} onClick={()=>setConfirming("delete")}>批量删除</button>
        </> : null}
      </div> : null}
      {feedback ? <p role="status" style={{padding:"0 var(--m-gutter)"}}>{feedback}</p> : null}
      <ConfirmDialog open={confirming === "delete"} title="删除所选事项？"
        body={`将删除所选的 ${rows.length} 件事项及下属安排。`}
        confirmLabel="确认删除" danger busy={busy}
        onConfirm={() => void applySelection()} onCancel={() => setConfirming(null)} />
      <Sheet title={`归档所选的 ${rows.length} 件事项？`} open={confirming === "archive"}
        onClose={() => { if (!busy) setConfirming(null); }}>
        <div className="m-stack-12">
          <p>归档后会停止跟进，仍可在「已归档」查看。</p>
          <label><input type="checkbox" checked={finishTodos} disabled={busy}
            onChange={event => setFinishTodos(event.target.checked)} /> 将剩余待办标为完成</label>
          <label><input type="checkbox" checked={cancelSchedules} disabled={busy}
            onChange={event => setCancelSchedules(event.target.checked)} /> 取消之后的可编辑日程</label>
          <label><input type="checkbox" checked={cancelReminders} disabled={busy}
            onChange={event => setCancelReminders(event.target.checked)} /> 取消尚未到点的提醒</label>
          <button type="button" className="btn btn--primary" disabled={busy}
            onClick={() => void applySelection()}>{busy ? "正在归档…" : "确认归档"}</button>
          <button type="button" className="btn btn--quiet" disabled={busy} onClick={() => setConfirming(null)}>取消</button>
        </div>
      </Sheet>
      {!signedIn ? (
        <div style={{ padding: "0 var(--m-gutter)" }}>
          <LoginRequired
            title="登录生活助手"
            body="跨设备同步你的今日安排、待办事项与个人习惯。"
          />
        </div>
      ) : matters.loading && matters.items.length === 0 ? (
        <div style={{ padding: "0 var(--m-gutter)" }}>
          <LoadingCard label="正在同步事项…" />
        </div>
      ) : matters.error ? (
        <div style={{ padding: "0 var(--m-gutter)" }}>
          <ErrorCard error={matters.error} message={matters.error.message} onRetry={matters.refresh} />
        </div>
      ) : matters.items.length === 0 ? (
        <div style={{ padding: "0 var(--m-gutter)" }}>
          <EmptyState
            title="还没有任何事项"
          >
            <Link href="/ask" className="btn btn--primary">让助手帮你理一理</Link>
          </EmptyState>
        </div>
      ) : (
        <>
          {groups.map((group) => {
            const rows = matters.items.filter((matter) => matter.status === group.status);
            if (rows.length === 0) return null;
            return (
              <section key={group.status} className="matter-group">
                <div className="matter-group__head flex items-center justify-between gap-12" style={{ padding: "0 var(--m-gutter)" }}>
                  <h2 className="section-title" style={{ marginBottom: 0 }}>{group.label}</h2>
                  <div className="flex items-center gap-12">
                    <span className="micro">{rows.length}</span>
                    {managing && <button type="button" className="link-button" disabled={busy}
                      onClick={() => setSelected(ids => toggleLoadedMatterGroup(ids, rows))}>
                      {rows.every(row => selected.includes(row.matter_id)) ? "取消全选" : "全选"}
                      <span className="sr-only">「{group.label}」</span>
                    </button>}
                  </div>
                </div>
                <div className="m-stack-12" style={{ padding: "0 var(--m-gutter)" }}>
                  {rows.map((matter) => managing ? <div key={matter.matter_id} className="flex items-center gap-8">
                    <input type="checkbox" aria-label={`选择${matter.title}`} disabled={busy} checked={selected.includes(matter.matter_id)}
                      onChange={()=>setSelected(ids=>ids.includes(matter.matter_id) ? ids.filter(id=>id!==matter.matter_id) : [...ids,matter.matter_id])}/>
                    <div className="grow"><MatterCard matter={matter}/></div></div> : <MatterCard key={matter.matter_id} matter={matter} />)}
                </div>
              </section>
            );
          })}
          {matters.nextCursor ? (
            <div style={{ padding: "0 var(--m-gutter)" }}>
              <button type="button" className="btn btn--secondary" onClick={matters.loadMore} disabled={matters.loadingMore}>
                {matters.loadingMore ? "正在加载…" : "加载更多"}
              </button>
            </div>
          ) : null}
          <p className="micro" style={{ padding: "0 var(--m-gutter)" }}>
            共 {matters.items.length} 条事项
          </p>
        </>
      )}
    </div>
  );
}
