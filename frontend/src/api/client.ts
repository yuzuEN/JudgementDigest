import type {
  CaseType,
  CivilInput,
  CivilRole,
  CivilReport,
  RewriteResponse,
  CriminalReport,
  FollowupResponse,
  Guide,
  Health,
  LiveReasoning,
  Options,
} from "./types";

export class ApiError extends Error {
  constructor(public status: number, message: string) {
    super(message);
  }
}

/**
 * 這支手機（瀏覽器）的代號，存在 localStorage。後端用它計次：公開試用時大家掃 QR code 連進來，
 * 同一個 Wi-Fi 或經過通道時大家的 IP 都一樣，只看 IP 會互相擋到（backend/main.py 的 client_key）。
 * 只是隨機字串，不含任何個人資料；瀏覽器不能存（例如無痕模式）時每次重新產生。
 */
const DEVICE_KEY = "jd-device-id";
// 記在記憶體：localStorage 不能用時（無痕模式、Node 25 內建但沒設定檔案的 localStorage）同一頁仍用同一個代號，
// 不會每個請求都換一個（那樣每小時的次數上限就擋不住）
let device: string | null = null;
export function deviceId(): string {
  if (device) return device;
  try {
    const saved = localStorage.getItem(DEVICE_KEY);
    if (saved && /^[A-Za-z0-9-]{8,64}$/.test(saved)) return (device = saved);
  } catch { /* 無痕模式等不能用 localStorage */ }
  device = globalThis.crypto?.randomUUID?.() ?? `d-${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 12)}`;
  try { localStorage.setItem(DEVICE_KEY, device); } catch { /* 同上 */ }
  return device;
}

async function request<T>(path: string, body?: unknown): Promise<T> {
  let res: Response;
  try {
    res = await fetch(`/api${path}`, {
      method: body === undefined ? "GET" : "POST",
      headers: body === undefined ? { "X-Device-Id": deviceId() } : { "Content-Type": "application/json", "X-Device-Id": deviceId() },
      body: body === undefined ? undefined : JSON.stringify(body),
    });
  } catch {
    throw new ApiError(0, "連不上伺服器，請確認網路或稍後再試。");
  }
  if (!res.ok) {
    throw new ApiError(res.status, res.status === 422 ? "送出的內容格式不正確，請回上一步檢查。" : "伺服器發生錯誤，請稍後再試。");
  }
  return (await res.json()) as T;
}

// 每種結果只保留最近一次請求，包含進行中的請求；離開導讀再返回不重跑模型。
const reports = new Map<string, { key: string; promise: Promise<unknown> }>();
export function clearReportCache() { reports.clear(); }

function reportRequest<T>(path: string, body: unknown): Promise<T> {
  const key = JSON.stringify(body);
  const cached = reports.get(path);
  if (cached?.key === key) return cached.promise as Promise<T>;
  const promise = request<T>(path, body).catch((error) => {
    if (reports.get(path)?.promise === promise) reports.delete(path);
    throw error;
  });
  reports.set(path, { key, promise });
  return promise;
}

export const api = {
  health: () => request<Health>("/health"),
  options: () => request<Options>("/meta/options"),
  followup: (case_type: CaseType, mid: string | null, text: string, allow_llm = false, role: CivilRole = "plaintiff") =>
    request<FollowupResponse>("/intake/followup", { case_type, role, mid, text, allow_llm }),
  rewrite: (case_type: CaseType, mid: string | null, text: string, role: CivilRole = "plaintiff") =>
    request<RewriteResponse>("/intake/rewrite", { case_type, role, mid, text, allow_llm: true }),
  civilReport: (input: CivilInput) => reportRequest<CivilReport>("/civil/report", input),
  criminalReport: (text: string) => reportRequest<CriminalReport>("/criminal/predict", { text }),
  guide: (source: string, caseId: number) => request<Guide>(`/judgments/${source}/${caseId}/guide`),
  /** 開始當場標註（source：civil／criminal）；已經標好或正在標的不會重複花錢 */
  startReasoning: (source: string, caseId: number) => request<LiveReasoning>(`/judgments/${source}/${caseId}/reasoning`, {}),
  /** 查當場標註的進度；done 時一併回傳結果 */
  reasoningStatus: (source: string, caseId: number) => request<LiveReasoning>(`/judgments/${source}/${caseId}/reasoning`),
};
