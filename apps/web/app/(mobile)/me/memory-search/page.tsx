"use client";

import { useState } from "react";
import Link from "next/link";
import { Search } from "lucide-react";

import type { MemoryResults } from "@/lib/mobile/api";
import { ApiError, apiRequest } from "@/lib/mobile/api";
import { uuid } from "@/lib/mobile/format";
import { useAuth } from "@/components/mobile/providers";
import { LoginLink, EmptyState, PageShell, Pill } from "@/components/mobile/ui";
import { PrimaryButton } from "@/components/mobile/buttons";

/** Show saved text and review state, with a single-line search control on narrow screens. */
export default function MemorySearchPage() {
  const { state } = useAuth();
  const signedIn = state === "signedIn";
  const [query, setQuery] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [results, setResults] = useState<MemoryResults | null>(null);

  const search = async (offset = 0) => {
    const trimmed = query.trim();
    if (!trimmed) {
      setError("先写一个想搜的词。");
      return;
    }
    setBusy(true);
    setError(null);
    setResults(null);
    try {
      const data = await apiRequest<MemoryResults>("/api/pa/memory/search", {
        method: "POST",
        body: {
          query_text: trimmed,
          memory_types: [],
          limit: 10,
          idempotency_key: uuid(),
          offset,
        },
      });
      setResults(data);
    } catch (caught) {
      if (caught instanceof ApiError) {
        setError(
          caught.status === 401
            ? "登录状态已失效，请重新登录。"
            : caught.status >= 500
              ? "记忆服务暂时连不上；这不代表没有记录，稍后再试。"
              : caught.message,
        );
      } else {
        setError("请求未能完成。");
      }
    } finally {
      setBusy(false);
    }
  };

  return (
    <PageShell
      title="搜记忆"
      subtitle="查找已保存和待确认的记忆。"
    >
      {!signedIn && state !== "loading" ? (
        <EmptyState title="登录生活助手" body="跨设备检索你的个人记忆。">
          <LoginLink className="btn btn--primary">登录</LoginLink>
        </EmptyState>
      ) : null}

      {signedIn ? (
        <>
          <label className="field" htmlFor="memory-query">
            <span className="field__label">检索内容</span>
            <input
              id="memory-query"
              className="input"
              value={query}
              maxLength={2000}
              onChange={(event) => setQuery(event.target.value)}
              placeholder="例如：江边散步时要注意什么"
              onKeyDown={(event) => {
                if (event.key === "Enter" && !event.nativeEvent.isComposing) {
                  event.preventDefault();
                  void search();
                }
              }}
            />
          </label>
          <PrimaryButton onClick={() => void search()} busy={busy} disabled={busy}>
            <span className="flex items-center gap-6">
              <Search size={14} aria-hidden="true" />
              {busy ? "正在检索…" : "检索"}
            </span>
          </PrimaryButton>

          {error ? (
            <div className="card card--red mt-14">
              <p className="card-title red" style={{ fontSize: 15 }}>检索没有完成</p>
              <p className="caption red" style={{ margin: "4px 0 0" }}>{error}</p>
            </div>
          ) : null}

          {results ? (
            results.items.length === 0 ? (
              <EmptyState
                title="没找到相关的记忆，换个词试试"
              ><Link href="/me/memories" className="link-button">看全部记忆</Link></EmptyState>
            ) : (
              <div className="m-stack-10 mt-14">
                {results.items.map((hit) => (
                  <div className="card" key={hit.memory_id}>
                    <div className="flex items-center gap-8" style={{ flexWrap: "wrap" }}>
                      <Pill tone="fog">{({place:"地点",commute_preference:"通勤",time_preference:"时间",experience:"经历"} as Record<string,string>)[hit.memory_type ?? ""] || "记忆"}</Pill>
                      {hit.status === "candidate" ? <Pill tone="amber">待确认</Pill> : null}
                      {hit.status === "active" ? <Pill tone="fog">已保存</Pill> : null}
                      {hit.status === "forgotten" ? <Pill tone="neutral">已忘掉</Pill> : null}
                    </div>
                    <p className="body-text mt-8" style={{ marginBottom: 0, overflowWrap: "anywhere" }}>
                      {hit.content}
                    </p>
                  </div>
                ))}
              </div>
            )
          ) : null}

          {results?.next_cursor ? <PrimaryButton onClick={() => void search(Number(results.next_cursor))} disabled={busy}>加载更多</PrimaryButton> : null}
          <Link href="/me/memories" className="link-button mt-6">
            查看个人记忆
          </Link>
        </>
      ) : null}
    </PageShell>
  );
}
