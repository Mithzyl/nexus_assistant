"use client";
import { useEffect, useState } from "react";
import { apiRequest, pa } from "@/lib/mobile/api";
import { MemoryAttribution, type MemorySource } from "./memory-attribution";
import { Sheet } from "./ui";

interface History {
  current_version: number;
  items: { version: number; status: string; text?: string; source?: MemorySource; created_at?: string }[];
  next_offset: number | null;
}

/** Read immutable revisions in a focused sheet with current/past content and original authors distinguished. */
export function MemoryHistory({ entryId, onClose }: { entryId: string; onClose: () => void }) {
  const [data, setData] = useState<History | null>(null);
  const [offset, setOffset] = useState(0), [error, setError] = useState("");
  const [busy, setBusy] = useState(false), [refresh, setRefresh] = useState(0);
  useEffect(() => {
    let alive = true;
    setBusy(true); setError(""); setData(null);
    apiRequest<History>(pa(`/memory/history/${encodeURIComponent(entryId)}?offset=${offset}`))
      .then(value => { if (alive) setData(value); })
      .catch(caught => { if (alive) setError(caught instanceof Error ? caught.message : "历史读取失败"); })
      .finally(() => { if (alive) setBusy(false); });
    return () => { alive = false; };
  }, [entryId, offset, refresh]);
  return <Sheet title="记忆版本历史" open stickyHeader onClose={onClose}>
    <div className="m-stack-14">
      <p className="caption" style={{ margin: 0 }}>历史只供查看；纠正会保留原文和已有版本。</p>
      {error ? (
        <div className="card card--red m-stack-8" role="alert">
          <p className="caption red" style={{ margin: 0 }}>{error}</p>
          <button
            type="button"
            className="link-button link-button--danger link-button--inline"
            onClick={() => setRefresh(value => value + 1)}
          >
            重新读取历史
          </button>
        </div>
      ) : busy ? (
        <div className="card card--tight" role="status">
          <div className="flex items-center gap-10">
            <span className="spinner" aria-hidden="true" />
            <span className="caption" style={{ margin: 0 }}>正在读取历史…</span>
          </div>
        </div>
      ) : data ? <>
        {!data.items.length ? (
          <p className="caption" style={{ margin: 0 }}>当前页没有历史记录。</p>
        ) : data.items.map(item => (
          <article key={item.version} className="card card--tight memory-item">
            <div className="memory-item__head">
              <h3 className="card-title" style={{ fontSize: 15 }}>
                {item.version === data.current_version ? "当前内容" : "修改前内容"} · 版本 {item.version}
              </h3>
              <span className={`pill${item.status === "active" ? " pill--green" : item.status === "candidate" ? " pill--amber" : ""}`}>
                {({ active: "有效", forgotten: "已忘记", candidate: "待确认" } as Record<string, string>)[item.status] ?? "状态未记录"}
              </span>
            </div>
            <p className="memory-item__text">{item.text ?? "此版本没有可展示正文"}</p>
            <div className="memory-item__meta">
              <MemoryAttribution source={item.source} text={item.text} recordedAt={item.created_at} />
            </div>
          </article>
        ))}
        {offset > 0 || data.next_offset !== null ? (
          <div className="memory-pagination">
            {offset > 0 ? (
              <button type="button" className="btn btn--secondary btn--small" disabled={busy} onClick={() => setOffset(Math.max(0, offset - 20))}>
                上一页
              </button>
            ) : null}
            {data.next_offset !== null ? (
              <button type="button" className="btn btn--secondary btn--small" disabled={busy} onClick={() => setOffset(data.next_offset!)}>
                下一页
              </button>
            ) : null}
          </div>
        ) : null}
      </> : null}
      <button type="button" className="btn btn--secondary" onClick={onClose}>关闭历史</button>
    </div>
  </Sheet>;
}
