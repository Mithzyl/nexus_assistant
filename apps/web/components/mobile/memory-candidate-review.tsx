"use client";

import { useRef, useState } from "react";
import { ApiError, apiRequest, pa } from "@/lib/mobile/api";
import { newOperationKey } from "@/lib/mobile/matters-api";

export type CandidateChoice = "confirm" | "forget";

interface Props {
  entryId: string;
  version: number;
  onReviewed: (choice?: CandidateChoice) => void;
}

/** Submit one owner decision for the displayed revision. Preserve the key after an uncertain result. */
export function MemoryCandidateReview({ entryId, version, onReviewed }: Props) {
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const inflight = useRef(false);
  const previous = useRef<{ signature: string; key: string } | null>(null);

  /** Refresh changed candidates before allowing a decision on their latest text. */
  async function decide(action: CandidateChoice) {
    if (inflight.current) return;
    inflight.current = true;
    setBusy(true);
    setError("");
    const signature = [entryId, version, action].join("/");
    if (previous.current?.signature !== signature) {
      previous.current = { signature, key: newOperationKey("review-memory") };
    }
    try {
      await apiRequest(pa("/memory/commands"), {
        method: "POST", body: { action, entry_id: entryId, expected_version: version, key: previous.current.key },
      });
      previous.current = null;
      onReviewed(action);
    } catch (caught) {
      if (caught instanceof ApiError && caught.status === 409) {
        previous.current = null;
        onReviewed();
      } else {
        setError("暂时没能保存选择，可以再试一次。");
      }
    } finally {
      inflight.current = false;
      setBusy(false);
    }
  }

  return <div className="action-row action-row--compact" aria-label="确认记忆">
    <button type="button" className="btn btn--primary btn--small" disabled={busy} onClick={() => void decide("confirm")}>记住</button>
    <button type="button" className="btn btn--secondary btn--small" disabled={busy} onClick={() => void decide("forget")}>拒绝</button>
    {error ? <span role="alert">{error}</span> : null}
  </div>;
}
