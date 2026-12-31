import type { ReactNode } from "react";
import type { IntakePendingContext, WorkflowError } from "@/lib/mobile/api";

/** Display confirmed writes even if a later operation is uncertain; allow editing only after a known non-write. */
export function IntakeFailureActions({ context, error, onEdit, onCheck, details }: {
  context?: IntakePendingContext | null;
  error?: WorkflowError | null;
  onEdit?: () => void;
  onCheck?: () => void;
  details?: ReactNode;
}) {
  const state = context?.write_state ?? "uncertain";
  const hasVerifiedList = Array.isArray(context?.business_receipts);
  const message = {
    applied: "已经替你存好了。",
    not_applied: context?.business_receipts?.length ? "草稿已留好，安排还未生效。" : "没能保存成功",
    uncertain: "暂时不确定有没有保存成功",
  }[state];
  return <>
    {error?.error_code === "model_context_window_exceeded" &&
      <p className="ask-failure__body">{error.public_message}</p>}
    <p className="ask-failure__body">{!hasVerifiedList && state === "applied" && context?.applied_receipts?.length
      ? `已经替你存好了：${context.applied_receipts.map((receipt) => receipt.summary).join("；")}`
      : message}</p>
    {!hasVerifiedList && state === "uncertain" && context?.applied_receipts?.map((receipt, i) => <p key={i}>{receipt.summary}</p>)}
    <div className="ask-failure__actions">
      {state === "uncertain" && onCheck && <button type="button" className="btn btn--secondary btn--small" onClick={onCheck}>查一下结果</button>}
      {state !== "not_applied" && <a className="link-button" href="/today">{state === "applied" ? "去看看" : "去「今天」看看"}</a>}
      {state === "not_applied" && onEdit && <button type="button" className="btn btn--secondary btn--small" onClick={onEdit}>改改再发</button>}
      {details}
    </div>
  </>;
}
