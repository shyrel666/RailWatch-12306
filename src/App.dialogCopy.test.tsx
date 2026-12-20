// @vitest-environment jsdom
import { cleanup, render } from "@testing-library/react";
import { afterEach, expect, test } from "vitest";
import { DialogCopy } from "./App";

afterEach(() => cleanup());

test("DialogCopy renders structured facts card only when explicit facts are provided", () => {
  const { container } = render(
    <DialogCopy
      text="fallback"
      facts={[
        { label: "行程", value: "2026-12-20 · G531 · 北京南 → 上海虹桥 · 二等座" },
        { label: "单号", value: "DD0004070170000400", tone: "mono" },
        { label: "官网状态", value: "候补待支付（12/19 17:33 核对）", tone: "warn" },
      ]}
      notes={[
        "不会取消 12306 官网订单，仅解除本地锁定并保留原始记录。",
        "请确认已在 12306 核实该单已结束。",
      ]}
    />,
  );
  expect(container.querySelector(".dialog-facts")).not.toBeNull();
  expect([...container.querySelectorAll(".dialog-facts dt")].map(el => el.textContent)).toEqual(["行程", "单号", "官网状态"]);
  expect(container.querySelector(".dialog-facts dd.mono")?.textContent).toBe("DD0004070170000400");
  expect(container.querySelector(".dialog-facts dd.is-warn")?.textContent).toContain("候补待支付");
  expect([...container.querySelectorAll(".dialog-notes p")].map(el => el.textContent)).toHaveLength(2);
});

test("DialogCopy keeps startMonitor, semicolons, clearLocalData, and long prose as untouched plain text", () => {
  const startMonitorText = [
    "执行日期：2026-12-23",
    "路线：北京 → 上海",
    "乘客：张三；李四",
    "自动提交：开；自动候补：开",
    "持续订单核对：开启，生效后每60秒核对；可停止",
    "确认后按上述配置启动。核验和支付仍需在官方页面完成。",
  ].join("\n");
  const { container } = render(<DialogCopy text={startMonitorText} />);
  expect(container.querySelector(".dialog-facts")).toBeNull();
  expect(container.querySelector(".dialog-notes")).toBeNull();
  expect(container.querySelector(".dialog-copy")?.textContent).toBe(startMonitorText);
});
