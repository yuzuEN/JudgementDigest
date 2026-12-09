import "@testing-library/jest-dom/vitest";
import { cleanup } from "@testing-library/react";
import { afterEach, vi } from "vitest";
import { clearReportCache } from "../api/client";

afterEach(() => {
  cleanup();
  clearReportCache();
  vi.restoreAllMocks();
  window.sessionStorage.clear();   // 填寫內容會存在 sessionStorage，測試之間不要互相影響
});

// Node 25 起內建 localStorage（沒有設定檔案時是 undefined），會蓋掉 jsdom 的，window.localStorage 就不能用。
// 這時改用記憶體版本，測試的行為和瀏覽器相同（Node 22 以前、或 jsdom 的 localStorage 能用時不會走到這裡）
function usable(s: Storage | undefined) {
  try { return typeof s?.getItem === "function"; } catch { return false; }
}
if (!usable(window.localStorage)) {
  class MemoryStorage implements Storage {
    private data = new Map<string, string>();
    get length() { return this.data.size; }
    clear() { this.data.clear(); }
    getItem(key: string) { return this.data.has(key) ? this.data.get(key)! : null; }
    key(index: number) { return [...this.data.keys()][index] ?? null; }
    removeItem(key: string) { this.data.delete(key); }
    setItem(key: string, value: string) { this.data.set(key, String(value)); }
  }
  const storage = new MemoryStorage();
  for (const target of [globalThis, window]) {
    Object.defineProperty(target, "localStorage", { value: storage, configurable: true, writable: true });
  }
}

// jsdom 沒有 PointerEvent，Base UI 的勾選框、選單會用到
if (!("PointerEvent" in window)) {
  class PointerEvent extends MouseEvent {
    pointerId: number; pointerType: string;
    constructor(type: string, init: PointerEventInit = {}) {
      super(type, init);
      this.pointerId = init.pointerId ?? 0;
      this.pointerType = init.pointerType ?? "mouse";
    }
  }
  Object.assign(window, { PointerEvent });
}
