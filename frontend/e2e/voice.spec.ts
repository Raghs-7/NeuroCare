import { expect, test } from "@playwright/test";

test("Meera repeats unclear audio and reviews her transcript before sending", async ({
  page,
}) => {
  // Exercise Chromium's actual MediaRecorder and resampler with a synthetic tone.
  // The test never opens the device microphone or sends audio to a server.
  await page.addInitScript(() => {
    Object.defineProperty(navigator, "mediaDevices", {
      value: {
        async getUserMedia() {
          const context = new AudioContext();
          const source = context.createOscillator();
          const output = context.createMediaStreamDestination();
          source.connect(output);
          source.start();
          await context.resume();
          const track = output.stream.getAudioTracks()[0]!;
          const stop = track.stop.bind(track);
          track.stop = () => {
            stop();
            source.stop();
            void context.close();
          };
          return output.stream;
        },
      },
    });
  });
  const draft =
    "I have been feeling dizzy for a few days, and my vision is blurry.";
  const turns: string[] = [];
  let clips = 0;
  await page.route("**/api/v1/**", async (route) => {
    const request = route.request();
    const path = new URL(request.url()).pathname;
    if (path.endsWith("/speech/transcribe")) {
      expect(request.headers().authorization).toMatch(/^Bearer .+/);
      expect(request.headers()["content-type"]).toBe("audio/wav");
      const bytes = request.postDataBuffer()!;
      expect(bytes.toString("ascii", 0, 4)).toBe("RIFF");
      expect(bytes.readUInt16LE(22)).toBe(1);
      expect(bytes.readUInt32LE(24)).toBe(16000);
      expect(bytes.readUInt16LE(34)).toBe(16);
      expect(bytes.readUInt32LE(40)).toBe(bytes.length - 44);
      expect(bytes.length).toBeGreaterThan(44);
      const repeat = ++clips === 1;
      return route.fulfill({
        json: {
          text: repeat ? "" : draft,
          language: "en",
          confidence: repeat ? 0.2 : 0.9,
          repeat,
          urgent_message: null,
        },
      });
    }
    if (path.endsWith("/turns")) {
      turns.push(request.postDataJSON().text);
    }
    return route.continue();
  });
  await page.setViewportSize({ width: 375, height: 740 });
  await page.goto("/");
  await page.getByRole("checkbox").check();
  await page.getByRole("button", { name: "Start screening" }).click();
  const answer = page.getByRole("textbox", { name: "Your answer" });
  const profile = ["Meera", "35", "Female"];
  for (const text of profile) {
    await expect(answer).toBeEditable();
    await answer.fill(text);
    await answer.press("Enter");
  }
  await expect(page.getByRole("log")).toContainText("in your own words");
  async function record() {
    await page.getByRole("button", { name: "Record answer" }).click();
    const stop = page.getByRole("button", { name: "Stop recording" });
    await expect(stop).toBeVisible();
    await expect(answer).toHaveAttribute("readonly", "");
    await expect(page.getByText("0:01 / 0:30")).toBeVisible();
    await stop.click();
  }
  await record();
  await expect(page.getByRole("alert")).toContainText("Please repeat");
  await expect(answer).toHaveValue("");
  await record();
  await expect(answer).toHaveValue(draft);
  await expect(page.getByRole("status")).toContainText("Check the transcript");
  expect(turns).toEqual(profile);
  const corrected = draft.replace("a few", "three");
  await answer.fill(corrected);
  await page.getByRole("button", { name: "Send answer" }).click();
  await expect(page.getByRole("log")).toContainText(
    "how severe is your dizziness",
  );
  expect(turns).toEqual([...profile, corrected]);
  expect(
    await page.evaluate(() => document.documentElement.scrollWidth),
  ).toBeLessThanOrEqual(375);
});
