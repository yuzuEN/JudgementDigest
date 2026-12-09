import { type Dispatch, type SetStateAction, useEffect, useState } from "react";
import { api } from "../../api/client";
import type { Guide, LiveReasoning } from "../../api/types";
import type { LiveView } from "./Reasoning";

/** 當場標註：標註中每幾秒查一次；查超過 POLL_MAX 次（約 5 分鐘）就請使用者稍後重新整理 */
export const POLL_MS = 4000;
const POLL_MAX = 75;

/**
 * 當場標註「法院怎麼認定」（backend/live_reasoning.py），民事、刑事共用：
 * 還沒標或上次失敗 → 打開導讀時自動開始一次；標註中 → 每 POLL_MS 查一次，標好了就把結果放進 guide。
 * 已經標好的判決不會再呼叫。回傳卡片要顯示的狀態，以及「再試一次」。
 */
export function useLiveReasoning(source: string, caseId: number, guide: Guide | null,
  setGuide: Dispatch<SetStateAction<Guide | null>>) {
  const [live, setLive] = useState<LiveView | null>(null);
  useEffect(() => {
    if (!guide || guide.reasoning) { setLive(null); return; }
    const initial = guide.reasoning_status ?? null;
    let cancelled = false;
    let timer: ReturnType<typeof setTimeout> | undefined;
    let polls = 0;
    const fail = () => { if (!cancelled) setLive("failed"); };
    const apply = (r: LiveReasoning) => {
      if (cancelled) return;
      if (r.status === "done" && r.reasoning) {
        setGuide((g) => (g ? { ...g, reasoning: r.reasoning, reasoning_status: "done" } : g));
        return;
      }
      setLive(r.status);
      if (r.status !== "pending") return;
      if (polls++ >= POLL_MAX) { setLive("slow"); return; }
      timer = setTimeout(() => api.reasoningStatus(source, caseId).then(apply).catch(fail), POLL_MS);
    };
    if (initial === "none" || initial === "failed") {
      setLive("pending");
      api.startReasoning(source, caseId).then(apply).catch(fail);
    } else {
      apply({ status: initial ?? "unavailable" });
    }
    return () => { cancelled = true; clearTimeout(timer); };
  }, [source, caseId, guide, setGuide]);
  // 「再試一次」：把狀態改回 none，上面的 effect 會重新開始
  const retry = () => setGuide((g) => (g ? { ...g, reasoning_status: "none" } : g));
  return { live, retry };
}
