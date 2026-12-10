import { ArrowLeftIcon, CheckIcon } from "lucide-react";
import { Fragment, useState } from "react";
import { cn } from "@/lib/utils";
import { Card } from "@/components/ui/card";
import type { CriminalGuideFunction, Guide } from "../api/types";
import { MidLabels } from "../components/casey/MidLabels";
import { Disclosure } from "../components/casey/Disclosure";
import { InfoRow, JumpLinks, OriginalLink } from "../components/casey/ReadingParts";
import { type LiveView, MarkedText, partIn, ReasoningCard, shownGroups } from "../components/casey/Reasoning";
import { LoadingPanel } from "../components/casey/ResultTabs";
import { InfoLink } from "../components/Common";
import { SampleTag } from "../components/casey/Sample";
import { ErrorBox } from "../components/Common";
import { Layout, PAGE } from "../components/Layout";
import { LinkButton } from "../components/LinkButton";

type Marked = Exclude<CriminalGuideFunction, "info" | "other">;

/** 可以上色的段落；案件資訊、署名與上訴說明不上色。和民事一樣，每段開頭一定有文字標籤，不只靠顏色。 */
const FUNCTIONS: { id: Marked; label: string; on: string; swatch: string }[] = [
  { id: "verdict", label: "主文", on: "bg-passage-issue", swatch: "bg-passage-issue" },
  { id: "facts", label: "犯罪事實", on: "bg-passage-claim", swatch: "bg-passage-claim" },
  { id: "evidence", label: "證據", on: "bg-passage-evidence", swatch: "bg-passage-evidence" },
  { id: "court", label: "論罪科刑", on: "bg-passage-court border-2 border-foreground", swatch: "bg-passage-court" },
  { id: "laws", label: "法條", on: "bg-passage-defense", swatch: "bg-passage-defense" },
  { id: "table", label: "附表", on: "bg-muted", swatch: "bg-muted" },
];
const isMarked = (fn: CriminalGuideFunction): fn is Marked => fn !== "info" && fn !== "other";

/**
 * 刑事判決導讀。「法院怎麼認定」的狀態與選取由 Reading 管（和民事共用當場標註與捲動）：
 * reasoning 的 paragraph 是 criminal.paragraphs 的序號，段落的 id 是 para-序號。
 */
export default function CriminalReading({ guide, error, onRetry, live = null, onRetryLive, active = null, onSelect = () => {} }: {
  guide: Guide | null; error: string; onRetry: () => void;
  live?: LiveView | null; onRetryLive?: () => void;
  active?: number | null; onSelect?: (index: number) => void;
}) {
  const [on, setOn] = useState<Record<Marked, boolean>>({ verdict: true, facts: true, evidence: true, court: true, laws: true, table: true });
  const detail = guide?.criminal;
  const paragraphs = detail?.paragraphs ?? [];
  const counts = paragraphs.reduce<Record<string, number>>((acc, p) => ({ ...acc, [p.function]: (acc[p.function] ?? 0) + 1 }), {});
  const shown = FUNCTIONS.filter((f) => counts[f.id]);
  const activeItem = active === null ? null : guide?.reasoning?.items[active] ?? null;

  return (
    <Layout stage={7} scene={{ who: "explainer", line: "在導讀中，判決書會根據不同功能段落做顏色區分。" }}>
      <main className={cn(PAGE, "flex flex-col gap-7 pt-7 pb-14 phone:gap-5 phone:pt-4 phone:pb-8")}>
        <div className="flex flex-col gap-3">
          <LinkButton variant="outline" to="/result/criminal?tab=cases" className="no-print w-fit border-input text-foreground">
            <ArrowLeftIcon data-icon="inline-start" />回結果
          </LinkButton>
          {guide && (
            <div className="flex items-start justify-between gap-4">
              <h1 className="text-display leading-[1.4] font-extrabold text-balance sm:text-[32px]">{guide.case.case_number}</h1>
              <OriginalLink url={guide.case.url} caseNumber={guide.case.case_number} />
            </div>
          )}
          {/* 手機捷徑：只跳到「法院怎麼認定」；沒有標註時不顯示 */}
          {guide && shownGroups(guide.reasoning, "criminal").length > 0 && <JumpLinks links={[{ id: "reasoning-card", label: "法院怎麼認定" }]} />}
        </div>

        {error && <ErrorBox message={error} onRetry={onRetry} hint="請重新載入判決，或返回結果頁查看其他判決。" />}
        {!guide && !error && <LoadingPanel>正在整理這件判決…</LoadingPanel>}
        {guide && (
          <div className="flex flex-wrap items-start gap-7">
            <aside className="flex w-full min-w-0 flex-[1_1_280px] flex-col gap-4 sm:max-w-[360px] lg:self-stretch">
              <Card className="gap-4 px-[18px] sm:px-6.5" aria-labelledby="criminal-basic-title">
                <h2 id="criminal-basic-title" className="text-xl font-bold">判決資料</h2>
                {/* 和「你填的資料」一樣：名稱在左、內容在右；罪名一個一個標籤直排 */}
                <dl className="m-0 flex flex-col gap-2.5 text-hint">
                  <InfoRow label="法院">{guide.case.court || "未提供"}</InfoRow>
                  <InfoRow label="裁判日期">{detail?.judgment_date || "未提供"}</InfoRow>
                  <InfoRow label="罪名">{guide.case.mid ? <MidLabels mids={guide.case.mid.split("、")} vertical /> : "未提供"}</InfoRow>
                  {/* 應執行刑：數罪併罰時法院合併定的刑；只有一罪時就是那一罪的宣告刑；抽不到時留空 */}
                  <InfoRow label={<span className="inline-flex items-center gap-0.5">應執行刑<InfoLink to="應執行刑" label="應執行刑說明" /></span>}>
                    {guide.case.sentence || <span className="font-medium text-muted-foreground">—</span>}
                  </InfoRow>
                </dl>
              </Card>

              {shown.length > 0 && (
                <Card className="gap-3 px-[18px] sm:px-6.5" aria-labelledby="legend-title">
                  <h2 id="legend-title" className="text-xl font-bold">段落標色</h2>
                  <p className="text-hint text-muted-foreground">選擇要上色的類別。取消後仍會保留文字標籤。</p>
                  <div className="grid gap-2 phone:grid-cols-2">
                    {shown.map((f) => (
                      <button key={f.id} type="button" aria-pressed={on[f.id]} onClick={() => setOn({ ...on, [f.id]: !on[f.id] })}
                        className={cn("flex min-h-12 items-center gap-3 rounded-[14px] border-2 bg-card px-3.5 py-2 text-left phone:gap-2 phone:px-2.5",
                          on[f.id] ? "border-primary" : "border-input")}>
                        <span aria-hidden="true" className={cn("grid size-6 flex-none place-items-center rounded-[7px] border-2",
                          on[f.id] ? "border-primary bg-primary text-primary-foreground" : "border-input bg-card")}>
                          {on[f.id] && <CheckIcon className="size-4" strokeWidth={3} />}
                        </span>
                        <span aria-hidden="true" className={cn("size-[18px] flex-none rounded-[5px] border-[1.5px] border-foreground", on[f.id] ? f.swatch : "bg-transparent")} />
                        <span className="font-bold">{f.label}</span>
                        <span className="ml-auto text-sm text-muted-foreground phone:hidden">{counts[f.id]} 段</span>
                      </button>
                    ))}
                  </div>
                </Card>
              )}

              {detail?.source === "judgment" && (
                <ReasoningCard reasoning={guide.reasoning} active={active} onSelect={onSelect} live={live} onRetry={onRetryLive}
                  domain="criminal" />
              )}

            </aside>

            <Card className={cn("min-w-0 flex-[999_1_500px] gap-4 px-[18px] sm:px-6.5", active !== null && "max-lg:pb-24")}
              aria-labelledby="full-title">
              <div className="flex flex-wrap items-center justify-between gap-2">
                <h2 id="full-title" className="scroll-mt-4 text-xl font-bold">{detail?.source === "dataset" ? "犯罪事實" : "判決全文"}</h2>
                {guide.mock && <SampleTag />}
              </div>
              {guide.mock && <p className="text-hint text-sample-fg">這是示例判決，內容為示意，不是真實判決。</p>}
              {detail?.source === "dataset" && (
                <p className="rounded-[12px] border bg-muted p-4 text-hint leading-relaxed">
                  這件判決沒有收錄全文，以下只有資料集裡的犯罪事實；「××」是資料集原本遮掉的罪名、法條。主文與理由請看司法院原文。
                </p>
              )}
              {!detail && (
                <div role="status" className="rounded-[12px] border bg-muted p-4">
                  <p className="font-bold">這件判決沒有收錄全文</p>
                  <p className="mt-1 text-hint text-muted-foreground">目前只有摘要，完整內容請看司法院原文。</p>
                  {guide.case.summary && <p className="mt-3 leading-loose phone:leading-relaxed">摘要：{guide.case.summary}</p>}
                </div>
              )}
              {paragraphs.map((p, i) => {
                const f = isMarked(p.function) ? FUNCTIONS.find((x) => x.id === p.function)! : null;
                const lit = f ? on[f.id] : false;
                const newPart = p.part && p.part !== paragraphs[i - 1]?.part;
                return (
                  <Fragment key={i}>
                    {newPart && p.part !== "資料集節錄" && <h3 className="mt-4 border-t pt-5 text-lg font-bold">{p.part}</h3>}
                    <section id={`para-${i}`} data-fn={p.function} data-on={f ? lit : undefined}
                      className={cn("para flex flex-col gap-1.5 rounded-[12px] px-4 py-3.5 transition-colors motion-reduce:transition-none",
                        !f ? "text-muted-foreground" : lit ? f.on : "border border-dashed border-input bg-transparent")}>
                      <span className="text-sm font-extrabold tracking-[.06em]">{p.label}</span>
                      <p className={cn("leading-loose phone:leading-relaxed break-words", p.pre && "whitespace-pre-wrap", p.function === "table" && "overflow-x-auto text-hint")}>
                        <MarkedText text={p.text} item={partIn(activeItem, i)} />
                      </p>
                    </section>
                  </Fragment>
                );
              })}
            </Card>
          </div>
        )}
        {/* 標示與遮名的說明：放在最下面、預設收起 */}
        {guide && (
          <Disclosure summary={<h2 id="about-title" className="text-lg font-bold">關於這些標示</h2>}>
            <p className="text-hint text-muted-foreground">段落依判決書的標題與編號自動切分、標示，可能有誤，請以判決原文為準。</p>
            <p className="text-sm text-muted-foreground">被告、辯護人等當事人依判決的當事人欄位換成【被告】【代理人】；法官、書記官、檢察官換成職稱；其他人名由自動人名辨識找出，換成【關係人】。自動遮名可能有遺漏。</p>
          </Disclosure>
        )}
      </main>
    </Layout>
  );
}
