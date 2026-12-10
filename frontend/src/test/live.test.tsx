import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import { deviceId } from "../api/client";
import Reading, { POLL_MS } from "../pages/Reading";
import { GUIDE, mockApi, renderAt } from "./helpers";

/** 當場標註「法院怎麼認定」（backend/live_reasoning.py）：打開導讀 → 自動開始 → 輪詢 → 出現結果。 */

const REASONING = {
  labeler: "llm-p6.3", manual_version: "v0.9", items: [
    { label: "CONCL", polarity: "有理由", quote: "原告之請求有理由", paragraph: 3, start: 3, end: 11 },
    { label: "EXP", quote: "依一般社會通念", paragraph: 2, start: 0, end: 7 },
  ] };

const open = () => renderAt("/judgment/:source/:caseId", <Reading />, "/judgment/civil/11");
const card = async () => (await screen.findByRole("heading", { name: "法院怎麼認定" })).closest("[aria-labelledby=reasoning-title]") as HTMLElement;

afterEach(() => { vi.useRealTimers(); });

describe("當場標註", () => {
  it("還沒標 → 自動開始、顯示分析中，輪詢到結果後出現項目（EXP 不顯示）", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    let polls = 0;
    const { calls } = mockApi({
      "GET /judgments/civil/11/guide": () => ({ ...GUIDE, reasoning: null, reasoning_status: "none" }),
      "POST /judgments/civil/11/reasoning": () => ({ status: "pending", reasoning: null }),
      "GET /judgments/civil/11/reasoning": () => (++polls < 2 ? { status: "pending" } : { status: "done", reasoning: REASONING }),
    });
    open();
    expect(within(await card()).getByRole("status")).toHaveTextContent("AI 正在閱讀這件判決");
    expect(calls.filter((c) => c.key === "POST /judgments/civil/11/reasoning")).toHaveLength(1);
    await vi.advanceTimersByTimeAsync(POLL_MS);       // 第一次查：還在標
    await vi.advanceTimersByTimeAsync(POLL_MS);       // 第二次查：好了
    // 結果出來時卡片整個換成清單（不同的元素），每次都重新找
    await waitFor(() => expect(document.querySelector("[aria-labelledby=reasoning-title]")).toHaveTextContent("原告之請求有理由"));
    const c = document.querySelector("[aria-labelledby=reasoning-title]") as HTMLElement;
    expect(within(c).getAllByRole("heading", { level: 3 }).map((h) => h.textContent)).toEqual(["法院的結論"]);
    expect(c).not.toHaveTextContent("依一般社會通念");     // EXP 不再顯示
    expect(within(c).queryByRole("status")).not.toBeInTheDocument();
    expect(calls.filter((x) => x.key === "GET /judgments/civil/11/reasoning")).toHaveLength(2);
  });

  it("已經標好的判決直接顯示，不會開始標註", async () => {
    const { calls } = mockApi({ "GET /judgments/civil/11/guide": () => ({ ...GUIDE, reasoning: REASONING, reasoning_status: "done" }) });
    open();
    expect(await card()).toHaveTextContent("原告之請求有理由");
    expect(calls.some((x) => x.key.includes("/reasoning"))).toBe(false);
  });

  it.each([
    ["limited", "這支手機這一小時的整理次數已經用完"],
    ["budget", "今天的整理額度已經用完"],
  ])("超過上限（%s）時說明原因，不再輪詢", async (status, text) => {
    const { calls } = mockApi({
      "GET /judgments/civil/11/guide": () => ({ ...GUIDE, reasoning: null, reasoning_status: "none" }),
      "POST /judgments/civil/11/reasoning": () => ({ status, reasoning: null }),
    });
    open();
    await waitFor(async () => expect(within(await card()).getByRole("status")).toHaveTextContent(text));
    expect(calls.filter((x) => x.key === "GET /judgments/civil/11/reasoning")).toHaveLength(0);
  });

  it("失敗時可以再試一次", async () => {
    let starts = 0;
    const { calls } = mockApi({
      "GET /judgments/civil/11/guide": () => ({ ...GUIDE, reasoning: null, reasoning_status: "none" }),
      "POST /judgments/civil/11/reasoning": () => (++starts === 1 ? { status: "failed" } : { status: "done", reasoning: REASONING }),
    });
    const user = userEvent.setup();
    open();
    await user.click(await screen.findByRole("button", { name: "再試一次" }));
    expect(await card()).toHaveTextContent("原告之請求有理由");
    expect(calls.filter((x) => x.key === "POST /judgments/civil/11/reasoning")).toHaveLength(2);
  });

  it("功能沒開（unavailable）或舊版後端（沒有狀態）時不顯示卡片", async () => {
    mockApi({ "GET /judgments/civil/11/guide": () => ({ ...GUIDE, reasoning: null, reasoning_status: "unavailable" }) });
    open();
    await screen.findByRole("heading", { name: "判決資料" });
    expect(screen.queryByRole("heading", { name: "法院怎麼認定" })).not.toBeInTheDocument();
  });

  it("每個請求都帶裝置代號，同一支手機每次都一樣", async () => {
    const { spy } = mockApi({ "GET /judgments/civil/11/guide": () => GUIDE });
    open();
    await screen.findByRole("heading", { name: "判決資料" });
    const headers = spy.mock.calls[0][1]?.headers as Record<string, string>;
    expect(headers["X-Device-Id"]).toMatch(/^[A-Za-z0-9-]{8,64}$/);
    expect(deviceId()).toBe(headers["X-Device-Id"]);
  });
});

/** 刑事：段落是 criminal.paragraphs，卡片只顯示刑事抽查過的標籤（RULE、EXP 不顯示） */
const CRIMINAL_GUIDE = {
  ...GUIDE, paragraphs: [], labeler: "criminal-rule-v1",
  criminal: { source: "judgment" as const, judgment_date: "2024-01-01", paragraphs: [
    { function: "verdict" as const, label: "主文", text: "被告犯竊盜罪，處拘役參拾日。" },
    { function: "evidence" as const, label: "證據", text: "上揭犯罪事實，業據被告坦承不諱，足認被告之自白與事實相符。" },
    { function: "court" as const, label: "論罪科刑", text: "核被告所為，係犯刑法第320條第1項之竊盜罪。審酌被告犯後坦承犯行等一切情狀。" },
  ] },
};
/** 引文在第 i 段的位置（測試資料用 indexOf 算，不手寫數字） */
const at = (paragraph: number, quote: string) => {
  const start = CRIMINAL_GUIDE.criminal.paragraphs[paragraph].text.indexOf(quote);
  return { quote, paragraph, start, end: start + quote.length };
};
const CRIMINAL_REASONING = {
  labeler: "llm-p6.8c", manual_version: "v0.14c", items: [
    { label: "EV", polarity: "不利被告", ...at(1, "足認被告之自白與事實相符") },
    { label: "SUB", ...at(2, "核被告所為，係犯刑法第320條第1項之竊盜罪") },
    { label: "SENT", ...at(2, "審酌被告犯後坦承犯行等一切情狀") },
    { label: "RULE", ...at(2, "竊盜罪") },
    { label: "EXP", ...at(1, "坦承不諱") },
  ] };
const openCriminal = () => renderAt("/judgment/:source/:caseId", <Reading />, "/judgment/criminal/31");

describe("刑事的當場標註", () => {
  it("還沒標 → 自動開始，結果出來後依刑事的分組顯示，點一下標出原文", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    const { calls } = mockApi({
      "GET /judgments/criminal/31/guide": () => ({ ...CRIMINAL_GUIDE, reasoning: null, reasoning_status: "none" }),
      "POST /judgments/criminal/31/reasoning": () => ({ status: "pending", reasoning: null }),
      "GET /judgments/criminal/31/reasoning": () => ({ status: "done", reasoning: CRIMINAL_REASONING }),
    });
    const user = userEvent.setup({ advanceTimers: vi.advanceTimersByTime });
    openCriminal();
    expect(within(await card()).getByRole("status")).toHaveTextContent("AI 正在閱讀這件判決");
    await vi.advanceTimersByTimeAsync(POLL_MS);
    await waitFor(() => expect(document.querySelector("[aria-labelledby=reasoning-title]")).toHaveTextContent("係犯刑法第320條"));
    const c = document.querySelector("[aria-labelledby=reasoning-title]") as HTMLElement;
    expect(within(c).getAllByRole("heading", { level: 3 }).map((h) => h.textContent))
      .toEqual(["法律上怎麼認定", "證據怎麼評價", "刑度怎麼決定"]);
    expect(c).not.toHaveTextContent("坦承不諱」");                 // EXP 不顯示
    expect(c).toHaveTextContent("請特別對照原文");                  // EV 附註
    expect(c.closest("aside")).toHaveClass("lg:self-stretch");     // 左欄要和全文一樣高，卡片才黏得住（同民事）
    expect(within(c).getByRole("link", { name: /刑度怎麼決定的說明/ })).toHaveAttribute("href", `/guide#${encodeURIComponent("刑度怎麼決定")}`);
    expect(calls.filter((x) => x.key === "POST /judgments/criminal/31/reasoning")).toHaveLength(1);
    await user.click(within(c).getByRole("button", { name: /審酌被告犯後坦承犯行/ }));
    // 慢的機器上，點下去之後畫面不一定馬上更新：等標示出現（最多 3 秒）
    await waitFor(() => expect(document.querySelector("#para-2 mark")).toHaveTextContent("審酌被告犯後坦承犯行等一切情狀"),
      { timeout: 3000 });
    expect(document.querySelector("#para-1 mark")).toBeNull();
  });

  it("沒有全文的判決（狀態是 null）不顯示卡片、不開始標註", async () => {
    const { calls } = mockApi({
      "GET /judgments/criminal/31/guide": () => ({ ...CRIMINAL_GUIDE, criminal: null, reasoning: null, reasoning_status: null }),
    });
    openCriminal();
    await screen.findByRole("heading", { name: "判決資料" });
    expect(screen.queryByRole("heading", { name: "法院怎麼認定" })).not.toBeInTheDocument();
    expect(calls.some((x) => x.key.includes("/reasoning"))).toBe(false);
  });
});
