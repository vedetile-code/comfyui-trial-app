import { test, expect } from "@playwright/test";

const TINY_PNG_B64 = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+a8b8AAAAASUVORK5CYII=";
const TINY_PNG_BUF = Buffer.from(TINY_PNG_B64, "base64");

function mockTrialRoute(page: import("@playwright/test").Page) {
  let trialHeaders: Record<string, string> = {};
  const ready = page.route("**/api/trial", async (route) => {
    trialHeaders = route.request().headers();
    await route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify({
        tid: "test-tid-123",
        chats_remaining: 30,
        images_remaining: 5,
        chat_limit: 30,
        image_limit: 5,
        reset_in_seconds: 86400,
        trial_token: "signed.trial.token",
      }),
    });
  });
  return { ready, getHeaders: () => trialHeaders };
}

test("initial page load renders /api/trial badge and sends X-Device-FP", async ({ page }) => {
  const trialMock = mockTrialRoute(page);
  await trialMock.ready;

  await page.goto("/");
  const badge = page.getByTestId("trial-badge");
  await expect(badge).toBeVisible();
  await expect(badge).toContainText("5/5");
  await expect(badge).toContainText("30/30");
  expect(trialMock.getHeaders()["x-device-fp"]).toBeTruthy();
});

test("age-gate modal opens, cancels via Escape, and confirms via POST /api/age-confirm", async ({ page }) => {
  await mockTrialRoute(page).ready;

  let ageConfirmBody: unknown = null;
  let ageConfirmHeaders: Record<string, string> = {};
  await page.route("**/api/age-confirm", async (route) => {
    ageConfirmBody = route.request().postDataJSON();
    ageConfirmHeaders = route.request().headers();
    await route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify({
        ok: true,
        age_token: "signed.age.token",
        trial_token: "signed.trial.token",
        expires_in: 2592000,
        provider: "none",
        request_id: "req-age-1",
      }),
    });
  });

  await page.goto("/");
  const modeBtn = page.getByRole("button", { name: /Content mode: Standard/i });
  await expect(modeBtn).toBeVisible();

  // Open modal and cancel with Escape
  await modeBtn.click();
  const dialog = page.getByRole("dialog", { name: /Age confirmation/i });
  await expect(dialog).toBeVisible();
  await page.keyboard.press("Escape");
  await expect(dialog).toBeHidden();
  await expect(modeBtn).toHaveText("Standard");

  // Re-open and confirm
  await modeBtn.click();
  await expect(dialog).toBeVisible();
  await dialog.getByRole("button", { name: /I am 18 or older/i }).click();
  await expect(dialog).toBeHidden();

  await expect(page.getByRole("button", { name: /Content mode: Unfiltered 18+/i })).toHaveText(
    "Unfiltered (18+)"
  );
  expect(ageConfirmBody).toEqual({ confirm18: true });
  expect(ageConfirmHeaders["x-device-fp"]).toBeTruthy();
  expect(ageConfirmHeaders["authorization"]).toBe("Trial signed.trial.token");
});

test("chat SSE stream renders thinking pill, progress bar, and url-delivered image card", async ({
  page,
}) => {
  await mockTrialRoute(page).ready;

  let chatHeaders: Record<string, string> = {};
  await page.route("**/api/image/img-42*", async (route) => {
    await route.fulfill({
      status: 200,
      contentType: "image/png",
      body: TINY_PNG_BUF,
    });
  });

  await page.route("**/api/chat", async (route) => {
    chatHeaders = route.request().headers();
    const sseBody = [
      ": heartbeat",
      "",
      "event: session",
      'data: {"trial":{"tid":"test-tid-123","chats_remaining":29,"images_remaining":5,"chat_limit":30,"image_limit":5,"reset_in_seconds":86400},"trial_token":"signed.trial.token","effective_content_mode":"standard"}',
      "",
      "event: thinking",
      'data: {"text":"Expanding mountain sunset prompt."}',
      "",
      "event: token",
      'data: {"text":"Here is your sunset image."}',
      "",
      "event: tool_start",
      'data: {"name":"generate_image"}',
      "",
      "event: progress",
      'data: {"value":4,"max":8}',
      "",
      "event: image_complete",
      'data: {"delivery":"url","image_url":"/api/image/img-42?exp=9999999999&sig=abc","image":"/api/image/img-42?exp=9999999999&sig=abc","seed":777,"width":1024,"height":1024,"prompt":"alpine sunset over lake","aspect_ratio":"1:1","mime":"image/png","trial":{"tid":"test-tid-123","chats_remaining":29,"images_remaining":4,"chat_limit":30,"image_limit":5,"reset_in_seconds":86400}}',
      "",
      "event: done",
      "data: {}",
      "",
    ].join("\n");

    await route.fulfill({
      status: 200,
      contentType: "text/event-stream",
      body: sseBody,
    });
  });

  await page.goto("/");
  await page.getByLabel("Message prompt").fill("draw an alpine sunset");
  await page.getByRole("button", { name: "Send message" }).click();

  await expect(page.getByText("Thought process")).toBeVisible();
  await expect(page.getByText("Here is your sunset image.")).toBeVisible();

  const img = page.getByRole("img", { name: /Generated image: alpine sunset over lake/i });
  await expect(img).toBeVisible();
  await expect(page.getByText("seed 777")).toBeVisible();
  await expect(page.getByTestId("trial-badge")).toContainText("4/5");

  expect(chatHeaders["x-device-fp"]).toBeTruthy();
  expect(chatHeaders["idempotency-key"]).toBeTruthy();
  expect(chatHeaders["authorization"]).toBe("Trial signed.trial.token");
});

test("SAFETY_BLOCKED error renders cleanly in alert banner", async ({ page }) => {
  await mockTrialRoute(page).ready;

  await page.route("**/api/chat", async (route) => {
    await route.fulfill({
      status: 400,
      contentType: "application/json",
      body: JSON.stringify({
        code: "SAFETY_BLOCKED",
        message: "This request cannot be fulfilled under our safety policy.",
        request_id: "req-safe-1",
      }),
    });
  });

  await page.goto("/");
  await page.getByLabel("Message prompt").fill("disallowed test prompt");
  await page.getByRole("button", { name: "Send message" }).click();

  const errAlert = page.getByTestId("message-error");
  await expect(errAlert).toBeVisible();
  await expect(errAlert).toContainText("cannot be fulfilled under our safety policy");
});
