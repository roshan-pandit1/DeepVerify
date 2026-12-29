import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import InvestigationWorkspace from "../src/components/InvestigationWorkspace";
import type { Investigation } from "../src/lib/investigation-api";

const {
  api,
  createImageInvestigation,
  createVideoInvestigation,
  downloadInvestigationReport,
  fetchEvidenceSnapshot,
  getInvestigationStreamUrl,
} = vi.hoisted(() => ({
  api: vi.fn(),
  createImageInvestigation: vi.fn(),
  createVideoInvestigation: vi.fn(),
  downloadInvestigationReport: vi.fn(),
  fetchEvidenceSnapshot: vi.fn(),
  getInvestigationStreamUrl: vi.fn(
    (claimId: string, after = 0) =>
      `http://127.0.0.1:8000/api/investigations/${encodeURIComponent(claimId)}/stream?after=${after}`,
  ),
}));
vi.mock("../src/lib/investigation-api", () => ({
  api,
  createImageInvestigation,
  createVideoInvestigation,
  downloadInvestigationReport,
  fetchEvidenceSnapshot,
  getInvestigationStreamUrl,
}));

function deferred<T>() {
  let resolve!: (value: T) => void;
  let reject!: (error: Error) => void;
  const promise = new Promise<T>((yes, no) => { resolve = yes; reject = no; });
  return { promise, resolve, reject };
}
function report(id: string, stage = "complete"): Investigation {
  return {
    claim_id: id,
    stage,
    provider: "duckduckgo",
    memory_text: `Claim ${id}`,
    created_at: "2026-01-01T00:00:00Z",
    error: null,
    assertions: [],
    searches: [],
    audit: [],
    related: [],
    job: null,
  };
}

const originalEventSource = (globalThis as { EventSource?: unknown }).EventSource;

beforeEach(() => {
  window.history.replaceState(null, "", "/");
  delete (globalThis as { EventSource?: unknown }).EventSource;
  api.mockReset();
  createImageInvestigation.mockReset();
  createVideoInvestigation.mockReset();
  downloadInvestigationReport.mockReset();
  fetchEvidenceSnapshot.mockReset();
  getInvestigationStreamUrl.mockClear();
  getInvestigationStreamUrl.mockImplementation(
    (claimId: string, after = 0) =>
      `http://127.0.0.1:8000/api/investigations/${encodeURIComponent(claimId)}/stream?after=${after}`,
  );
  api.mockImplementation((path: string) => {
    if (path === "/investigations") return Promise.resolve([report("A"), report("B")]);
    if (path === "/learning") {
      return Promise.resolve({
        status: "collecting reviewed feedback",
        active_ranker: "baseline-v1",
        effective_ranker: "baseline-v1",
        approved_live_examples: 0,
        memory: "local-onnx-v1",
        stance: "local-nli-v1",
        default_provider: "duckduckgo",
        training: "Batch only",
      });
    }
    throw new Error(`Unexpected path ${path}`);
  });
});
afterEach(() => {
  cleanup();
  vi.useRealTimers();
  if (originalEventSource !== undefined) {
    (globalThis as { EventSource?: unknown }).EventSource = originalEventSource;
  } else {
    delete (globalThis as { EventSource?: unknown }).EventSource;
  }
});

async function open() {
  render(<InvestigationWorkspace />);
  await screen.findByRole("button", { name: /Claim A/ });
}
function click(id: string) { fireEvent.click(screen.getByRole("button", { name: new RegExp(`Claim ${id}`) })); }

describe("investigation navigation", () => {
  it("keeps B when A finishes last even if transport ignores cancellation", async () => {
    const a = deferred<Investigation>(), b = deferred<Investigation>();
    await open();
    api.mockImplementation((path: string) => path.endsWith("/A") ? a.promise : b.promise);
    click("A"); click("B");
    await act(async () => b.resolve(report("B")));
    expect(screen.getByText(/ID: B/)).toBeTruthy();
    await act(async () => a.resolve(report("A")));
    expect(screen.getByText(/ID: B/)).toBeTruthy();
    expect(screen.queryByText(/ID: A/)).toBeNull();
    expect(window.location.search).toBe("?investigation=B");
  });

  it("new investigation invalidates pending responses and stale errors", async () => {
    const a = deferred<Investigation>();
    await open(); api.mockReturnValue(a.promise);
    click("A");
    fireEvent.click(screen.getByRole("button", { name: "New investigation" }));
    await act(async () => a.reject(new Error("obsolete failure")));
    expect(screen.queryByRole("alert")).toBeNull();
    expect(screen.queryByRole("status")).toBeNull();
    expect(screen.queryByLabelText("Investigation report")).toBeNull();
    expect(window.location.search).toBe("");
  });

  it("normal navigation surfaces errors and permits a later selection", async () => {
    await open();
    api.mockRejectedValueOnce(new Error("current failure")); click("A");
    expect(await screen.findByRole("alert")).toHaveProperty("textContent", "current failure");
    api.mockResolvedValueOnce(report("B")); click("B");
    await screen.findByText(/ID: B/);
    expect(screen.queryByRole("alert")).toBeNull();
  });

  it("ignores stale polling and aborts it on selection change", async () => {
    await open();
    vi.useFakeTimers();
    api.mockResolvedValueOnce(report("A", "queued"));
    await act(async () => click("A"));
    expect(screen.getByText(/ID: A/)).toBeTruthy();
    const poll = deferred<Investigation>();
    api.mockReturnValueOnce(poll.promise);
    await act(async () => { await vi.advanceTimersByTimeAsync(2000); });
    const pollSignal = api.mock.calls.at(-1)?.[4] as AbortSignal;
    api.mockResolvedValueOnce(report("B")); click("B");
    await act(async () => {});
    expect(pollSignal.aborted).toBe(true);
    await act(async () => poll.resolve(report("A")));
    expect(screen.getByText(/ID: B/)).toBeTruthy();
  });

  it("polls to completion and refreshes history without overlapping requests", async () => {
    await open();
    vi.useFakeTimers();
    api.mockResolvedValueOnce(report("A", "queued"));
    await act(async () => click("A"));
    expect(screen.getByText(/ID: A/)).toBeTruthy();
    const poll = deferred<Investigation>(); api.mockReturnValueOnce(poll.promise);
    await act(async () => { await vi.advanceTimersByTimeAsync(10000); });
    expect(api.mock.calls.filter(([p]) => p === "/investigations/A")).toHaveLength(2);
    await act(async () => poll.resolve(report("A")));
    expect(screen.getByText("complete")).toBeTruthy();
    expect(api.mock.calls.filter(([p]) => p === "/investigations").length).toBe(2);
  });

  it("aborts pending load on unmount", async () => {
    await open();
    const a = deferred<Investigation>(); api.mockReturnValueOnce(a.promise); click("A");
    const signal = api.mock.calls.at(-1)?.[4] as AbortSignal;
    cleanup(); expect(signal.aborted).toBe(true);
    await act(async () => a.resolve(report("A")));
    await waitFor(() => expect(screen.queryByLabelText("Investigation report")).toBeNull());
  });
});

describe("production workspace defaults and clean UI", () => {
  it("defaults to Claim / Text and live search, displays active ONNX model pills, and omits dev/demo banners", async () => {
    await open();
    const claimTab = screen.getByRole("tab", { name: "Claim / Text" });
    const urlTab = screen.getByRole("tab", { name: "Article URL" });
    expect(claimTab.getAttribute("aria-selected")).toBe("true");
    expect(urlTab.getAttribute("aria-selected")).toBe("false");

    expect(screen.getByText("local-onnx-v1")).toBeTruthy();
    expect(screen.getByText("local-nli-v1")).toBeTruthy();

    expect(screen.queryByText(/OFFLINE FIXTURE/i)).toBeNull();
    expect(screen.queryByText(/Synthetic development evidence/i)).toBeNull();
    expect(screen.queryByText(/Shared workspace:/i)).toBeNull();
    expect(screen.queryByText(/Automated stance is triage only/i)).toBeNull();

    fireEvent.change(screen.getByLabelText(/Claim or excerpt to verify/i), {
      target: { value: "The observatory opened in Oslo in 2024." },
    });
    api.mockImplementation((path: string, method?: string) => {
      if (path === "/investigations" && method === "POST") return Promise.resolve(report("NEW"));
      if (path === "/investigations/NEW") return Promise.resolve(report("NEW", "draft"));
      if (path === "/investigations") return Promise.resolve([report("NEW"), report("A")]);
      if (path === "/learning") {
        return Promise.resolve({
          status: "collecting reviewed feedback",
          active_ranker: "baseline-v1",
          effective_ranker: "baseline-v1",
          approved_live_examples: 0,
          memory: "local-onnx-v1",
          stance: "local-nli-v1",
          default_provider: "duckduckgo",
          training: "Batch only",
        });
      }
      throw new Error(`Unexpected ${method} ${path}`);
    });
    fireEvent.click(screen.getByRole("button", { name: /Extract assertions/i }));
    await screen.findByText(/ID: NEW/);
    const postCall = api.mock.calls.find(([p, m]) => p === "/investigations" && m === "POST");
    expect(postCall?.[2]).toEqual({
      text: "The observatory opened in Oslo in 2024.",
      input_type: "text",
      provider: "duckduckgo",
    });
  });

  it("shows a clean connection error with Retry button without raw env variable names", async () => {
    api.mockRejectedValueOnce(new Error("connection refused"));
    api.mockRejectedValueOnce(new Error("connection refused"));
    render(<InvestigationWorkspace />);
    const alert = await screen.findByRole("alert");
    expect(alert.textContent).toContain("Unable to reach the verification service");
    expect(alert.textContent).not.toContain("NEXT_PUBLIC_API_BASE_URL");

    const retryBtn = screen.getByRole("button", { name: "Retry" });
    fireEvent.click(retryBtn);
    await screen.findByRole("button", { name: /Claim A/ });
    expect(screen.queryByRole("alert")).toBeNull();
  });

  it("renders color-coded local-nli-v1 stance labels and confidence pills on evidence cards", async () => {
    await open();
    const withEvidence: Investigation = {
      ...report("NLI-1"),
      assertions: [
        {
          id: "a1",
          assertion_text: "The Aurora Observatory opened in Oslo in 2024.",
          entity_names_json: JSON.stringify(["Aurora Observatory", "Oslo"]),
          dates: JSON.stringify(["2024"]),
          locations: JSON.stringify(["Oslo"]),
          assessment: "insufficient evidence",
          explanation: "Awaiting human review.",
          evidence: [
            {
              id: "ev1",
              source_name: "Oslo Science Journal",
              source_url: "https://example.org/oslo",
              content_snippet: "The Aurora Observatory officially opened in Oslo in May 2024.",
              publication_date: "2024-05-12",
              retrieved_at: "2026-01-01T00:00:00Z",
              retrieval_method: "serpapi-google",
              passage_kind: "extracted article passage",
              predicted_stance: "supporting",
              effective_stance: "supporting",
              classification_method: "local-nli-v1",
              explanation:
                "Automated NLI prediction: supporting (confidence 0.997 >= 0.65); unreviewed classifier output never establishes sufficiency.",
              fixture: 0,
              ranker: "baseline-v1",
              feedback: [],
              source: null,
            },
          ],
        },
      ],
    };
    api.mockResolvedValueOnce(withEvidence);
    click("A");
    await screen.findByText("Oslo Science Journal ↗");
    const supportingBadge = screen.getByText("Supporting", { selector: "span" });
    expect(supportingBadge.className).toContain("stanceSupporting");
    expect(screen.getByText("99.7% confidence")).toBeTruthy();
    expect(screen.getByText("Insufficient Evidence")).toBeTruthy();
  });

  it("supports Video File upload, 50 MB validation, progress state, and editable assertions with transcript preview", async () => {
    await open();
    fireEvent.click(screen.getByRole("tab", { name: "Video File" }));
    expect(screen.getByRole("tab", { name: "Video File" }).getAttribute("aria-selected")).toBe("true");

    const fileInput = screen.getByLabelText(/Local video or audio file/i) as HTMLInputElement;

    // Client-side 50 MB size check
    const tooLarge = new File(["x"], "huge.mp4", { type: "video/mp4" });
    Object.defineProperty(tooLarge, "size", { value: 51 * 1024 * 1024 });
    fireEvent.change(fileInput, { target: { files: [tooLarge] } });
    expect((await screen.findByRole("alert")).textContent).toContain("50 MB limit");
    expect(createVideoInvestigation).not.toHaveBeenCalled();

    // Valid local video upload -> progress status -> draft assertion editor + transcript preview
    const validClip = new File(["video-bytes"], "briefing.mp4", { type: "video/mp4" });
    fireEvent.change(fileInput, { target: { files: [validClip] } });
    expect(screen.queryByRole("alert")).toBeNull();

    const uploadDeferred = deferred<Investigation>();
    createVideoInvestigation.mockReturnValueOnce(uploadDeferred.promise);
    fireEvent.click(screen.getByRole("button", { name: /Transcribe & extract assertions/i }));

    expect((await screen.findByRole("status")).textContent).toContain(
      "Extracting audio and transcribing locally...",
    );

    const transcribedReport: Investigation = {
      ...report("VID-1", "draft"),
      input_type: "VIDEO",
      media_filename: "briefing.mp4",
      duration_seconds: 9.5,
      transcript: "The Aurora Observatory opened in Oslo in 2024.",
      segments: [{ start: 0, end: 9.5, text: "The Aurora Observatory opened in Oslo in 2024." }],
      forensics: {
        overall_risk: "medium",
        summary:
          "Notable technical anomalies require closer inspection (Audio-Visual Duration Sync). Forensic signals are investigative technical indicators, not definitive proof of authenticity or manipulation.",
        metadata: {
          format: "mp4",
          video_codec: "h264",
          audio_codec: "aac",
          width: 1920,
          height: 1080,
          fps: 29.97,
          duration_seconds: 9.5,
          encoder: "Lavf61.1.100",
          av_drift_ms: 240.0,
          sampled_frames: 6,
        },
        signals: [
          {
            category: "metadata",
            name: "Container & Encoder Provenance",
            status: "warning",
            detail: "Re-encoded stream ('Lavf61.1.100') with stripped creation timestamp.",
            metric: null,
          },
          {
            category: "audio_visual",
            name: "Audio-Visual Duration Sync",
            status: "warning",
            detail: "Noticeable A/V duration drift (240.0 ms > 150 ms threshold).",
            metric: 240.0,
          },
          {
            category: "visual",
            name: "Error Level Analysis (ELA)",
            status: "normal",
            detail: "Uniform compression error distribution across sampled frames.",
            metric: 1.82,
          },
        ],
      },
      assertions: [
        {
          id: "va1",
          assertion_text: "The Aurora Observatory opened in Oslo in 2024.",
          entity_names_json: JSON.stringify(["Aurora Observatory", "Oslo"]),
          dates: JSON.stringify(["2024"]),
          locations: JSON.stringify(["Oslo"]),
          assessment: "insufficient evidence",
          explanation: "Awaiting retrieval",
          evidence: [],
        },
      ],
    };

    await act(async () => uploadDeferred.resolve(transcribedReport));
    expect(createVideoInvestigation).toHaveBeenCalledWith(validClip, "duckduckgo");
    expect(await screen.findByText(/ID: VID-1/)).toBeTruthy();
    expect(screen.getByRole("region", { name: "Media forensics" })).toBeTruthy();
    expect(screen.getByText("Medium Risk")).toBeTruthy();
    expect(screen.getByText(/1920×1080/)).toBeTruthy();
    expect(screen.getByText(/h264 \/ aac/)).toBeTruthy();
    expect(screen.getAllByText(/240\.0 ms/).length).toBeGreaterThanOrEqual(2);
    expect(screen.getByText("Container & Encoder Provenance")).toBeTruthy();
    expect(screen.getByText("Error Level Analysis (ELA)")).toBeTruthy();
    expect(screen.getByText(/Local media transcript/i)).toBeTruthy();
    expect((screen.getByLabelText("Assertion 1") as HTMLTextAreaElement).value).toBe(
      "The Aurora Observatory opened in Oslo in 2024.",
    );
    expect(screen.getByRole("button", { name: /Save assertions & search sources/i })).toBeTruthy();
  });

  it("renders Export buttons (Markdown, JSON, PDF) on loaded reports and triggers file downloads", async () => {
    await open();
    api.mockResolvedValueOnce(report("EXP-123456"));
    click("A");
    await screen.findByText(/ID: EXP-123456/);

    const exportGroup = screen.getByRole("group", { name: "Export report" });
    expect(exportGroup).toBeTruthy();

    const mdBtn = screen.getByRole("button", { name: "Markdown" });
    const jsonBtn = screen.getByRole("button", { name: "JSON" });
    const pdfBtn = screen.getByRole("button", { name: "PDF" });
    expect(mdBtn).toBeTruthy();
    expect(jsonBtn).toBeTruthy();
    expect(pdfBtn).toBeTruthy();

    downloadInvestigationReport.mockResolvedValueOnce("deepverify-EXP-1234.md");
    fireEvent.click(mdBtn);
    await waitFor(() => expect(downloadInvestigationReport).toHaveBeenCalledWith("EXP-123456", "markdown"));
    expect((await screen.findByRole("status")).textContent).toContain("deepverify-EXP-1234.md");

    downloadInvestigationReport.mockResolvedValueOnce("deepverify-EXP-1234.json");
    fireEvent.click(jsonBtn);
    await waitFor(() => expect(downloadInvestigationReport).toHaveBeenCalledWith("EXP-123456", "json"));

    const pdfDeferred = deferred<string>();
    downloadInvestigationReport.mockReturnValueOnce(pdfDeferred.promise);
    fireEvent.click(pdfBtn);
    expect(screen.getByRole("button", { name: "PDF…" }).hasAttribute("disabled")).toBe(true);
    await act(async () => pdfDeferred.resolve("deepverify-EXP-1234.pdf"));
    expect(downloadInvestigationReport).toHaveBeenCalledWith("EXP-123456", "pdf");
    expect((await screen.findByRole("status")).textContent).toContain("deepverify-EXP-1234.pdf");

    // Verify export error surfaces cleanly
    downloadInvestigationReport.mockRejectedValueOnce(new Error("Export service unavailable"));
    fireEvent.click(screen.getByRole("button", { name: "PDF" }));
    expect((await screen.findByRole("alert")).textContent).toContain("Export service unavailable");
  });

  it("offers Retry with DuckDuckGo when an investigation is stuck on serpapi while default_provider is duckduckgo", async () => {
    await open();
    const staleSerpReport: Investigation = {
      ...report("STALE-SERP", "partial"),
      provider: "serpapi",
      error: "Some searches are unavailable or failed. Inspect search audit, configure the provider, then retry.",
      assertions: [
        {
          id: "sa1",
          assertion_text: "The Eiffel Tower is located in Paris, France.",
          entity_names_json: JSON.stringify(["Eiffel Tower", "Paris", "France"]),
          dates: JSON.stringify([]),
          locations: JSON.stringify(["Paris", "France"]),
          assessment: "insufficient evidence",
          explanation: "Awaiting retrieval.",
          evidence: [],
        },
      ],
      searches: [
        {
          id: "s1",
          assertion_id: "sa1",
          query: "The Eiffel Tower is located in Paris, France.",
          provider: "serpapi",
          retrieved_at: "2026-12-27T16:38:21Z",
          state: "unavailable",
          error: "SerpAPI retrieval failed.",
        },
      ],
    };

    api.mockResolvedValueOnce(staleSerpReport);
    click("A");
    await screen.findByText(/ID: STALE-SERP/);
    expect(screen.getByText(/Search: SerpAPI/)).toBeTruthy();

    const retryDdgBtn = screen.getByRole("button", { name: "Retry with DuckDuckGo" });
    expect(retryDdgBtn).toBeTruthy();

    const switchedReport: Investigation = {
      ...staleSerpReport,
      provider: "duckduckgo",
      stage: "complete",
      error: null,
    };

    api.mockImplementation((path: string, method?: string) => {
      if (path === "/investigations/STALE-SERP/run" && method === "POST") {
        return Promise.resolve(switchedReport);
      }
      if (path === "/investigations/STALE-SERP") {
        return Promise.resolve(switchedReport);
      }
      if (path === "/investigations") {
        return Promise.resolve([switchedReport, report("B")]);
      }
      if (path === "/learning") {
        return Promise.resolve({
          status: "collecting reviewed feedback",
          active_ranker: "baseline-v1",
          effective_ranker: "baseline-v1",
          approved_live_examples: 0,
          memory: "local-onnx-v1",
          stance: "local-nli-v1",
          default_provider: "duckduckgo",
          training: "Batch only",
        });
      }
      throw new Error(`Unexpected ${method} ${path}`);
    });

    fireEvent.click(retryDdgBtn);
    await waitFor(() => {
      const runCall = api.mock.calls.find(
        ([p, m]) => p === "/investigations/STALE-SERP/run" && m === "POST",
      );
      expect(runCall?.[2]).toEqual({ provider: "duckduckgo" });
    });
    expect(await screen.findByText(/Search: DuckDuckGo/)).toBeTruthy();
    expect(screen.queryByRole("button", { name: "Retry with DuckDuckGo" })).toBeNull();
  });

  it("displays low-confidence transcript warning banner and renders wrapped Related investigations cards", async () => {
    await open();
    const noisyVideoReport: Investigation = {
      ...report("NOISY-VID", "draft"),
      input_type: "VIDEO",
      media_filename: "clip.mp4",
      transcript: "In fact this is a book in the book where the book was in the book.",
      segments: [{ start: 0, end: 5.2, text: "In fact this is a book in the book where the book was in the book." }],
      language: "hi",
      language_probability: 0.54,
      avg_logprob: -1.28,
      low_confidence: true,
      quality_note:
        "Low acoustic transcription confidence detected (noisy or music-heavy audio). Detected non-English audio ('HI'); verify or translate extracted assertions before English web search.",
      assertions: [
        {
          id: "na1",
          assertion_text: "In fact this is a book in the book.",
          entity_names_json: JSON.stringify([]),
          dates: JSON.stringify([]),
          locations: JSON.stringify([]),
          assessment: "insufficient evidence",
          explanation: "Awaiting retrieval.",
          evidence: [],
        },
      ],
      related: [
        {
          claim_id: "B",
          stage: "complete",
          provider: "duckduckgo",
          memory_text:
            "A related prior investigation with a very-long-unbroken-claim-summary-segment-that-must-wrap-inside-the-card-container",
          created_at: "2026-01-02T00:00:00Z",
          method: "local-onnx-v1",
          reuse: "Related research reference only",
          similarity: 0.84,
        },
      ],
    };

    api.mockResolvedValueOnce(noisyVideoReport);
    click("A");
    await screen.findByText(/ID: NOISY-VID/);

    const warningBanner = screen.getByTestId("transcript-quality-warning");
    expect(warningBanner.textContent).toContain("Review transcript before searching:");
    expect(warningBanner.textContent).toContain("Detected non-English audio ('HI')");
    // When quality_note already mentions translate/model remediation, do not repeat the static hint twice
    expect(warningBanner.textContent?.match(/translate/gi)?.length).toBe(1);
    expect(warningBanner.textContent).not.toContain("WHISPER_MODEL=small");
    expect(screen.getByText(/Language: HI \(54%\)/)).toBeTruthy();

    const relatedBtn = screen.getByRole("button", { name: /84% match/ });
    expect(relatedBtn).toBeTruthy();
    api.mockResolvedValueOnce(report("B"));
    fireEvent.click(relatedBtn);
    await screen.findByText(/ID: B/);
  });

  it("sends task=translate when Translate toggle is checked and renders language, Translated badge, and low-confidence warning immediately on upload", async () => {
    await open();
    fireEvent.click(screen.getByRole("tab", { name: "Video File" }));

    const fileInput = screen.getByLabelText(/Local video or audio file/i) as HTMLInputElement;
    const whatsappClip = new File(["video-bytes"], "whatsapp-hindi.mp4", { type: "video/mp4" });
    fireEvent.change(fileInput, { target: { files: [whatsappClip] } });

    const translateCheckbox = screen.getByLabelText(
      /Translate non-English speech to English/i,
    ) as HTMLInputElement;
    expect(translateCheckbox.checked).toBe(false);
    fireEvent.click(translateCheckbox);
    expect(translateCheckbox.checked).toBe(true);

    const langSelect = screen.getByLabelText(/Spoken language/i) as HTMLSelectElement;
    fireEvent.change(langSelect, { target: { value: "hi" } });

    const uploadedDraft: Investigation = {
      ...report("WA-HINDI-1", "draft"),
      input_type: "VIDEO",
      media_filename: "whatsapp-hindi.mp4",
      duration_seconds: 40.6,
      task: "translate",
      language: "hi",
      language_probability: 0.88,
      low_confidence: true,
      quality_note:
        "Transcript ends early at 18.0s of a 40.6s clip while audio continues; softer or background-masked speech may have been skipped.",
      transcript_quality: {
        task: "translate",
        language: "hi",
        language_probability: 0.88,
        low_confidence: true,
        quality_note:
          "Transcript ends early at 18.0s of a 40.6s clip while audio continues; softer or background-masked speech may have been skipped.",
      },
      transcript: "The speaker discussed regional education programs. Officials announced new training centers.",
      segments: [
        { start: 0, end: 9.2, text: "The speaker discussed regional education programs." },
        { start: 9.2, end: 18.0, text: "Officials announced new training centers." },
      ],
      assertions: [
        {
          id: "wa1",
          assertion_text: "The speaker discussed regional education programs.",
          entity_names_json: JSON.stringify([]),
          dates: JSON.stringify([]),
          locations: JSON.stringify([]),
          assessment: "insufficient evidence",
          explanation: "Awaiting retrieval.",
          evidence: [],
        },
        {
          id: "wa2",
          assertion_text: "Officials announced new training centers.",
          entity_names_json: JSON.stringify([]),
          dates: JSON.stringify([]),
          locations: JSON.stringify([]),
          assessment: "insufficient evidence",
          explanation: "Awaiting retrieval.",
          evidence: [],
        },
      ],
    };

    createVideoInvestigation.mockResolvedValueOnce(uploadedDraft);
    fireEvent.click(screen.getByRole("button", { name: /Transcribe & extract assertions/i }));

    await screen.findByText(/ID: WA-HINDI-1/);
    expect(createVideoInvestigation).toHaveBeenCalledWith(whatsappClip, {
      provider: "duckduckgo",
      task: "translate",
      language: "hi",
    });

    // Immediately visible on the fresh POST upload draft view without reload
    expect(screen.getByText("Language: HI (88%)")).toBeTruthy();
    expect(screen.getByText("Translated to English")).toBeTruthy();
    const warning = screen.getByTestId("transcript-quality-warning");
    expect(warning.textContent).toContain("18.0s of a 40.6s clip");
    expect(warning.textContent).toContain("WHISPER_MODEL=small");
    expect((screen.getByLabelText("Assertion 1") as HTMLTextAreaElement).value).toBe(
      "The speaker discussed regional education programs.",
    );
    expect((screen.getByLabelText("Assertion 2") as HTMLTextAreaElement).value).toBe(
      "Officials announced new training centers.",
    );
  });

  it("supports Image File forensics upload (forensics-only and with optional claim) and renders image-specific metadata pills", async () => {
    await open();
    fireEvent.click(screen.getByRole("tab", { name: "Image File" }));
    expect(screen.getByRole("tab", { name: "Image File" }).getAttribute("aria-selected")).toBe("true");

    const imageInput = screen.getByLabelText(/Local image file/i) as HTMLInputElement;

    // 20 MB client-side validation
    const hugeImg = new File(["x"], "huge.png", { type: "image/png" });
    Object.defineProperty(hugeImg, "size", { value: 21 * 1024 * 1024 });
    fireEvent.change(imageInput, { target: { files: [hugeImg] } });
    expect((await screen.findByRole("alert")).textContent).toContain("20 MB limit");
    expect(createImageInvestigation).not.toHaveBeenCalled();

    // 1. Forensics-only image upload (no claim text)
    const photo = new File(["jpeg-bytes"], "press-photo.jpg", { type: "image/jpeg" });
    fireEvent.change(imageInput, { target: { files: [photo] } });
    expect(screen.queryByRole("alert")).toBeNull();

    const forensicsOnlyReport: Investigation = {
      ...report("IMG-ONLY-1", "complete"),
      input_type: "IMAGE",
      media_filename: "press-photo.jpg",
      forensics: {
        overall_risk: "high",
        media_type: "image",
        summary:
          "High-priority synthetic provenance or localized manipulation indicators detected (EXIF & AI Provenance). Forensic signals are investigative technical indicators, not definitive proof of authenticity or manipulation.",
        metadata: {
          media_type: "image",
          format: "png",
          color_mode: "RGB",
          width: 1024,
          height: 1024,
          camera_model: null,
          software: "Stable Diffusion",
          exif_present: false,
          ai_signature: "Stable Diffusion (parameters chunk)",
          video_codec: null,
          audio_codec: null,
          fps: null,
          duration_seconds: null,
          encoder: "Stable Diffusion (parameters chunk)",
          av_drift_ms: null,
          sampled_frames: 1,
        },
        signals: [
          {
            category: "metadata",
            name: "EXIF & AI Provenance",
            status: "elevated",
            detail: "Embedded metadata contains an explicit AI synthesis signature ('Stable Diffusion (parameters chunk)').",
            metric: null,
          },
          {
            category: "visual",
            name: "Error Level Analysis (ELA)",
            status: "normal",
            detail: "Uniform recompression error distribution across image regions.",
            metric: 1.45,
          },
        ],
      },
      assertions: [],
    };

    createImageInvestigation.mockResolvedValueOnce(forensicsOnlyReport);
    fireEvent.click(screen.getByRole("button", { name: /Analyze image forensics/i }));

    await screen.findByText(/ID: IMG-ONLY-1/);
    expect(createImageInvestigation).toHaveBeenCalledWith(photo, {
      provider: "duckduckgo",
      claimText: undefined,
    });

    // Image-specific pills render cleanly without video-only FPS / Codecs / A/V Drift
    expect(screen.getByText("High Risk")).toBeTruthy();
    expect(screen.getByText(/1024×1024/)).toBeTruthy();
    expect(screen.getByText("PNG")).toBeTruthy();
    expect(screen.getByText("RGB")).toBeTruthy();
    expect(screen.getByText("EXIF: Stripped")).toBeTruthy();
    expect(screen.getByText("Stable Diffusion (parameters chunk)")).toBeTruthy();
    expect(screen.queryByText("FPS:")).toBeNull();
    expect(screen.queryByText("A/V Drift:")).toBeNull();
    expect(screen.getByText(/Local image forensic inspection is complete/i)).toBeTruthy();
    expect(screen.getByRole("button", { name: /Add claim assertion to fact-check/i })).toBeTruthy();

    // 2. Image upload WITH optional accompanying claim text -> transitions to draft assertion editor
    const captionedPhoto = new File(["jpeg-bytes"], "oslo.jpg", { type: "image/jpeg" });
    fireEvent.change(imageInput, { target: { files: [captionedPhoto] } });
    fireEvent.change(screen.getByLabelText(/Claim or caption to fact-check/i), {
      target: { value: "The Aurora Observatory opened in Oslo in 2024." },
    });

    const draftImageReport: Investigation = {
      ...forensicsOnlyReport,
      claim_id: "IMG-CLAIM-2",
      stage: "draft",
      assertions: [
        {
          id: "ia1",
          assertion_text: "The Aurora Observatory opened in Oslo in 2024.",
          entity_names_json: JSON.stringify(["Aurora Observatory", "Oslo"]),
          dates: JSON.stringify(["2024"]),
          locations: JSON.stringify(["Oslo"]),
          assessment: "insufficient evidence",
          explanation: "Awaiting retrieval.",
          evidence: [],
        },
      ],
    };

    createImageInvestigation.mockResolvedValueOnce(draftImageReport);
    fireEvent.click(screen.getByRole("button", { name: /Analyze image & extract assertions/i }));

    await screen.findByText(/ID: IMG-CLAIM-2/);
    expect(createImageInvestigation).toHaveBeenLastCalledWith(captionedPhoto, {
      provider: "duckduckgo",
      claimText: "The Aurora Observatory opened in Oslo in 2024.",
    });
    expect((screen.getByLabelText("Assertion 1") as HTMLTextAreaElement).value).toBe(
      "The Aurora Observatory opened in Oslo in 2024.",
    );
  });
});

class MockEventSource {
  static instances: MockEventSource[] = [];
  url: string;
  closed = false;
  onmessage: ((event: MessageEvent) => void) | null = null;
  onerror: ((event: Event) => void) | null = null;
  private listeners: Record<string, Array<(event: Event) => void>> = {};

  constructor(url: string) {
    this.url = url;
    MockEventSource.instances.push(this);
  }

  addEventListener(type: string, listener: (event: Event) => void) {
    if (!this.listeners[type]) this.listeners[type] = [];
    this.listeners[type].push(listener);
  }

  removeEventListener(type: string, listener: (event: Event) => void) {
    this.listeners[type] = (this.listeners[type] || []).filter(fn => fn !== listener);
  }

  close() {
    this.closed = true;
  }

  emit(eventType: string, id: number, payload: Record<string, unknown> = {}, stage = "retrieving") {
    const data = JSON.stringify({
      id,
      claim_id: "A",
      event_type: eventType,
      stage,
      created_at: "2026-01-01T00:00:01Z",
      payload,
    });
    const evt = new MessageEvent(eventType, { data, lastEventId: String(id) });
    for (const fn of this.listeners[eventType] || []) {
      fn(evt);
    }
    if (!this.listeners[eventType]?.length && this.onmessage) {
      this.onmessage(evt);
    }
  }

  fail() {
    if (this.onerror) {
      this.onerror(new Event("error"));
    }
  }
}

describe("live SSE progress streaming and immutable evidence snapshots", () => {
  beforeEach(() => {
    MockEventSource.instances = [];
    (globalThis as unknown as { EventSource: typeof MockEventSource }).EventSource = MockEventSource;
  });

  it("streams live stage transitions, progressively refreshes evidence, and closes EventSource on terminal event", async () => {
    await open();
    vi.useFakeTimers();

    const retrievingWithEvidence: Investigation = {
      ...report("A", "retrieving"),
      assertions: [
        {
          id: "a1",
          assertion_text: "The Aurora Observatory opened in Oslo in 2024.",
          entity_names_json: JSON.stringify(["Aurora Observatory", "Oslo"]),
          dates: JSON.stringify(["2024"]),
          locations: JSON.stringify(["Oslo"]),
          assessment: "insufficient evidence",
          explanation: "Retrieving sources…",
          evidence: [
            {
              id: "ev-live-1",
              source_name: "Oslo Science Journal",
              source_url: "https://example.org/oslo",
              content_snippet: "The Aurora Observatory officially opened in Oslo in May 2024.",
              publication_date: "2024-05-12",
              retrieved_at: "2026-01-01T00:00:02Z",
              retrieval_method: "duckduckgo-web",
              passage_kind: "extracted article passage",
              predicted_stance: "supporting",
              effective_stance: "supporting",
              classification_method: "local-nli-v1",
              explanation: "Automated NLI prediction: supporting (confidence 0.992 >= 0.65).",
              fixture: 0,
              ranker: "baseline-v1",
              feedback: [],
              snapshot_status: "archived",
              snapshot_sha256: "a1b2c3d4e5f60718293a4b5c6d7e8f90a1b2c3d4e5f60718293a4b5c6d7e8f90",
              snapshot_captured_at: "2026-01-01T00:00:02Z",
              snapshot_byte_size: 1536,
              snapshot_truncated: false,
              source: null,
            },
          ],
        },
      ],
    };

    const completedFinal: Investigation = {
      ...retrievingWithEvidence,
      stage: "complete",
    };

    let fetchCount = 0;
    api.mockImplementation((path: string) => {
      if (path === "/investigations/A") {
        fetchCount += 1;
        if (fetchCount === 1) return Promise.resolve(report("A", "queued"));
        if (fetchCount === 2) return Promise.resolve(retrievingWithEvidence);
        return Promise.resolve(completedFinal);
      }
      if (path === "/investigations") return Promise.resolve([completedFinal, report("B")]);
      if (path === "/learning") {
        return Promise.resolve({
          status: "collecting reviewed feedback",
          active_ranker: "baseline-v1",
          effective_ranker: "baseline-v1",
          approved_live_examples: 0,
          memory: "local-onnx-v1",
          stance: "local-nli-v1",
          default_provider: "duckduckgo",
          training: "Batch only",
        });
      }
      throw new Error(`Unexpected path ${path}`);
    });

    await act(async () => click("A"));
    expect(MockEventSource.instances).toHaveLength(1);
    const es = MockEventSource.instances[0];
    expect(es.url).toBe("http://127.0.0.1:8000/api/investigations/A/stream?after=0");
    expect(screen.getByText("Live stream")).toBeTruthy();

    // Stage 1: Searching
    await act(async () => {
      es.emit("searching", 2, { provider: "duckduckgo", assertion_index: 1, assertion_total: 1 });
    });
    expect(screen.getByTestId("live-progress-banner").textContent).toContain(
      "Searching DuckDuckGo (assertion 1 of 1)",
    );

    // Stage 2: Extracting & archiving
    await act(async () => {
      es.emit("extracting", 3, { title: "Oslo Science Journal" });
    });
    expect(screen.getByTestId("live-progress-banner").textContent).toContain(
      'Extracting & archiving "Oslo Science Journal"',
    );

    // Stage 3: Scoring -> triggers throttled progressive sync
    await act(async () => {
      es.emit("evidence_scored", 5, {
        title: "Oslo Science Journal",
        predicted_stance: "supporting",
      });
    });
    expect(screen.getByTestId("live-progress-banner").textContent).toContain(
      'Scored "Oslo Science Journal" (Supporting)',
    );
    await act(async () => {
      await vi.advanceTimersByTimeAsync(200);
    });
    expect(screen.getByText("Oslo Science Journal ↗")).toBeTruthy();

    // Stage 4: Terminal complete -> closes EventSource immediately and syncs final state
    await act(async () => {
      es.emit("complete", 6, { phase: "complete" }, "complete");
    });
    expect(es.closed).toBe(true);
    expect(screen.getByText("complete")).toBeTruthy();
    expect(screen.queryByTestId("live-progress-banner")).toBeNull();
  });

  it("closes active EventSource cleanly on claim switch and unmount", async () => {
    await open();
    api.mockImplementation((path: string) => {
      if (path === "/investigations/A") return Promise.resolve(report("A", "retrieving"));
      if (path === "/investigations/B") return Promise.resolve(report("B", "complete"));
      if (path === "/investigations") return Promise.resolve([report("A", "retrieving"), report("B")]);
      if (path === "/learning") {
        return Promise.resolve({
          status: "collecting reviewed feedback",
          active_ranker: "baseline-v1",
          effective_ranker: "baseline-v1",
          approved_live_examples: 0,
          memory: "local-onnx-v1",
          stance: "local-nli-v1",
          default_provider: "duckduckgo",
          training: "Batch only",
        });
      }
      throw new Error(`Unexpected path ${path}`);
    });

    await act(async () => click("A"));
    expect(MockEventSource.instances).toHaveLength(1);
    const firstStream = MockEventSource.instances[0];
    expect(firstStream.closed).toBe(false);

    // Switching to Claim B closes Claim A's stream
    await act(async () => click("B"));
    expect(firstStream.closed).toBe(true);

    // Switching back to Claim A opens a new stream, and unmount closes it
    await act(async () => click("A"));
    expect(MockEventSource.instances).toHaveLength(2);
    const secondStream = MockEventSource.instances[1];
    expect(secondStream.closed).toBe(false);

    cleanup();
    expect(secondStream.closed).toBe(true);
  });

  it("falls back automatically to polling after 3 consecutive SSE errors without surfacing an error alert", async () => {
    await open();
    vi.useFakeTimers();

    let callNum = 0;
    api.mockImplementation((path: string) => {
      if (path === "/investigations/A") {
        callNum += 1;
        return Promise.resolve(callNum === 1 ? report("A", "queued") : report("A", "complete"));
      }
      if (path === "/investigations") return Promise.resolve([report("A"), report("B")]);
      if (path === "/learning") {
        return Promise.resolve({
          status: "collecting reviewed feedback",
          active_ranker: "baseline-v1",
          effective_ranker: "baseline-v1",
          approved_live_examples: 0,
          memory: "local-onnx-v1",
          stance: "local-nli-v1",
          default_provider: "duckduckgo",
          training: "Batch only",
        });
      }
      throw new Error(`Unexpected path ${path}`);
    });

    await act(async () => click("A"));
    expect(MockEventSource.instances).toHaveLength(1);
    const es = MockEventSource.instances[0];

    await act(async () => {
      es.fail();
      es.fail();
      es.fail();
    });

    expect(es.closed).toBe(true);
    expect(screen.queryByRole("alert")).toBeNull();
    expect(screen.getByText("Auto-refresh")).toBeTruthy();

    // Polling timer takes over and completes cleanly at 2000ms
    await act(async () => {
      await vi.advanceTimersByTimeAsync(2000);
    });
    expect(screen.getByText("complete")).toBeTruthy();
    expect(screen.queryByRole("alert")).toBeNull();
  });

  it("lazy-fetches archived evidence snapshot on click, displays SHA-256 and truncation notice, and handles errors", async () => {
    await open();
    const fullSha = "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855";
    const reportWithSnapshots: Investigation = {
      ...report("SNAP-1", "complete"),
      assertions: [
        {
          id: "sa1",
          assertion_text: "The Aurora Observatory opened in Oslo in 2024.",
          entity_names_json: JSON.stringify(["Aurora Observatory", "Oslo"]),
          dates: JSON.stringify(["2024"]),
          locations: JSON.stringify(["Oslo"]),
          assessment: "insufficient evidence",
          explanation: "Awaiting human review.",
          evidence: [
            {
              id: "ev-arch",
              source_name: "Nordic Archive Report",
              source_url: "https://example.org/nordic-report",
              content_snippet: "The Aurora Observatory opened in Oslo in May 2024.",
              publication_date: "2024-05-12",
              retrieved_at: "2026-01-01T00:00:00Z",
              retrieval_method: "duckduckgo-web",
              passage_kind: "extracted article passage",
              predicted_stance: "supporting",
              effective_stance: "supporting",
              classification_method: "local-nli-v1",
              explanation: "Automated NLI prediction: supporting (confidence 0.960 >= 0.65).",
              fixture: 0,
              ranker: "baseline-v1",
              feedback: [],
              snapshot_status: "archived",
              snapshot_sha256: fullSha,
              snapshot_captured_at: "2026-01-01T00:00:05Z",
              snapshot_byte_size: 524288,
              snapshot_truncated: true,
              source: null,
            },
            {
              id: "ev-unavail",
              source_name: "Legacy Snippet Source",
              source_url: "https://example.org/legacy",
              content_snippet: "Snippet-only fallback entry.",
              publication_date: null,
              retrieved_at: "2026-01-01T00:00:00Z",
              retrieval_method: "duckduckgo-web",
              passage_kind: "search snippet fallback",
              predicted_stance: "needing review",
              effective_stance: "needing review",
              classification_method: "local-nli-v1",
              explanation: "Snippet fallback.",
              fixture: 0,
              ranker: "baseline-v1",
              feedback: [],
              snapshot_status: "unavailable",
              snapshot_sha256: null,
              source: null,
            },
          ],
        },
      ],
    };

    api.mockResolvedValueOnce(reportWithSnapshots);
    click("A");
    await screen.findByText("Nordic Archive Report ↗");

    // Compact badge + Truncated pill + unavailable label render immediately with zero N+1 snapshot calls
    expect(screen.getByText(`Archived · SHA-256 ${fullSha.slice(0, 12)}…`)).toBeTruthy();
    expect(screen.getByText("Truncated")).toBeTruthy();
    expect(screen.getByText("Snapshot unavailable")).toBeTruthy();
    expect(fetchEvidenceSnapshot).not.toHaveBeenCalled();

    // First click fails -> surfaces inline drawer error + Retry snapshot button
    fetchEvidenceSnapshot.mockRejectedValueOnce(new Error("Snapshot disk read unavailable"));
    fireEvent.click(screen.getByRole("button", { name: "View snapshot" }));
    expect(fetchEvidenceSnapshot).toHaveBeenCalledTimes(1);
    expect(await screen.findByText("Snapshot disk read unavailable")).toBeTruthy();

    // Retry succeeds -> displays full SHA-256, truncation notice, and immutable archived text
    fetchEvidenceSnapshot.mockResolvedValueOnce({
      evidence_id: "ev-arch",
      claim_id: "SNAP-1",
      status: "archived",
      url: "https://example.org/nordic-report",
      final_url: "https://example.org/nordic-report/final",
      captured_at: "2026-01-01T00:00:05Z",
      http_status: 200,
      content_type: "text/html",
      byte_size: 524288,
      truncated: true,
      sha256: fullSha,
      text: "Immutable archived article text from Oslo Observatory opening ceremony in May 2024.",
    });

    fireEvent.click(screen.getByRole("button", { name: "Retry snapshot" }));
    expect(fetchEvidenceSnapshot).toHaveBeenCalledTimes(2);
    expect(await screen.findByText(`SHA-256: ${fullSha}`)).toBeTruthy();
    expect(
      screen.getByText(/Archived text was truncated at the workspace snapshot byte cap/i),
    ).toBeTruthy();
    expect(
      screen.getByText(/Immutable archived article text from Oslo Observatory opening ceremony/i),
    ).toBeTruthy();

    // Copy SHA-256 button updates feedback label
    fireEvent.click(screen.getByRole("button", { name: "Copy SHA-256" }));
    expect(await screen.findByRole("button", { name: "Copied" })).toBeTruthy();

    // Hide and re-open uses cached snapshot without refetching
    fireEvent.click(screen.getByRole("button", { name: "Hide snapshot" }));
    fireEvent.click(screen.getByRole("button", { name: "View snapshot" }));
    expect(fetchEvidenceSnapshot).toHaveBeenCalledTimes(2);
  });
});
