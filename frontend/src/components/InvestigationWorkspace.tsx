"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import Image from "next/image";
import Link from "next/link";
import {
  api,
  createImageInvestigation,
  createVideoInvestigation,
  downloadInvestigationReport,
  fetchEvidenceSnapshot,
  getInvestigationStreamUrl,
  type Evidence,
  type EvidenceSnapshot,
  type ExportFormat,
  type ForensicSignal,
  type Investigation,
  type InvestigationStreamEvent,
  type InvestigationStreamEventType,
  type Learning,
  type MediaForensicsReport,
  type Summary,
} from "@/lib/investigation-api";
import styles from "./InvestigationWorkspace.module.css";

const MAX_VIDEO_BYTES = 50 * 1024 * 1024;
const MAX_IMAGE_BYTES = 20 * 1024 * 1024;
const ALLOWED_MEDIA_EXTENSIONS = [".mp4", ".mov", ".webm", ".mkv", ".mp3", ".wav", ".m4a"];
const ALLOWED_IMAGE_EXTENSIONS = [".jpg", ".jpeg", ".png", ".webp", ".bmp", ".tiff", ".tif"];

function labels(value: string) {
  return (JSON.parse(value) as string[]).join(", ") || "None detected";
}

function date(value: string) {
  return new Date(value).toLocaleString();
}

function formatTimestamp(seconds: number): string {
  const whole = Math.max(0, Math.floor(seconds));
  const mins = Math.floor(whole / 60);
  const secs = whole % 60;
  return `${mins}:${secs.toString().padStart(2, "0")}`;
}

export function formatStanceLabel(stance: string): string {
  switch (stance) {
    case "supporting":
    case "supported":
      return stance === "supported" ? "Supported" : "Supporting";
    case "contradicting":
    case "contradicted":
      return stance === "contradicted" ? "Contradicted" : "Contradicting";
    case "unrelated":
      return "Unrelated";
    case "mixed":
      return "Mixed Evidence";
    case "needing review":
      return "Needs Review";
    case "insufficient evidence":
      return "Insufficient Evidence";
    default:
      return stance;
  }
}

export function stanceBadgeClass(stance: string): string {
  switch (stance) {
    case "supporting":
    case "supported":
      return `${styles.stanceBadge} ${styles.stanceSupporting}`;
    case "contradicting":
    case "contradicted":
      return `${styles.stanceBadge} ${styles.stanceContradicting}`;
    case "unrelated":
      return `${styles.stanceBadge} ${styles.stanceUnrelated}`;
    default:
      return `${styles.stanceBadge} ${styles.stanceReview}`;
  }
}

function extractConfidence(explanation: string): string | null {
  const match = explanation.match(/confidence\s+(0\.\d+|1\.0+)/i);
  if (!match) return null;
  const pct = Number(match[1]) * 100;
  return Number.isFinite(pct) ? `${pct.toFixed(1)}% confidence` : null;
}

function formatPassageKind(kind: string): string {
  if (kind === "extracted article passage") return "Article Passage";
  if (kind === "search snippet fallback" || kind === "search snippet") return "Search Snippet";
  return "Source Excerpt";
}

function formatProviderName(provider: string): string {
  if (provider === "duckduckgo") return "DuckDuckGo";
  if (provider === "serpapi") return "SerpAPI";
  if (provider === "offline") return "Offline";
  return provider;
}

function formatBytes(bytes: number | null | undefined): string {
  if (typeof bytes !== "number" || !Number.isFinite(bytes) || bytes < 0) return "0 B";
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  return `${(bytes / (1024 * 1024)).toFixed(2)} MB`;
}

type LiveStreamPhase = "queued" | "searching" | "extracting" | "scoring";

const STREAM_EVENT_NAMES: readonly InvestigationStreamEventType[] = [
  "queued",
  "stage",
  "searching",
  "search_done",
  "extracting",
  "archiving",
  "evidence_added",
  "evidence_scored",
  "complete",
  "partial",
  "failed",
];

function describeStreamEvent(event: InvestigationStreamEvent): {
  phase: LiveStreamPhase;
  detail: string;
} {
  const payload = event.payload || {};
  const idx = typeof payload.assertion_index === "number" ? payload.assertion_index : null;
  const total = typeof payload.assertion_total === "number" ? payload.assertion_total : null;
  const assertionNote = idx && total ? ` (assertion ${idx} of ${total})` : "";
  const title = typeof payload.title === "string" && payload.title.trim() ? payload.title.trim() : null;
  const provider =
    typeof payload.provider === "string" && payload.provider.trim()
      ? formatProviderName(payload.provider.trim())
      : "web sources";

  switch (event.event_type) {
    case "queued":
      return { phase: "queued", detail: `Queued for live retrieval via ${provider}…` };
    case "stage":
      return { phase: "searching", detail: "Worker acquired job; preparing live search…" };
    case "searching":
      return { phase: "searching", detail: `Searching ${provider}${assertionNote}…` };
    case "search_done": {
      const count = typeof payload.result_count === "number" ? payload.result_count : 0;
      return {
        phase: "searching",
        detail: `Search completed${assertionNote} (${count} candidate source${count === 1 ? "" : "s"}).`,
      };
    }
    case "extracting":
      return {
        phase: "extracting",
        detail: title ? `Extracting & archiving "${title.slice(0, 72)}"…` : "Extracting & archiving source text…",
      };
    case "archiving":
      return {
        phase: "extracting",
        detail: "Verified immutable SHA-256 source text snapshot.",
      };
    case "evidence_added":
      return {
        phase: "extracting",
        detail: title ? `Archived evidence passage from "${title.slice(0, 72)}".` : "Archived source evidence passage.",
      };
    case "evidence_scored": {
      const stance = typeof payload.predicted_stance === "string" ? formatStanceLabel(payload.predicted_stance) : null;
      return {
        phase: "scoring",
        detail: title
          ? `Scored "${title.slice(0, 64)}"${stance ? ` (${stance})` : ""}.`
          : "Scored source relevance and NLI stance.",
      };
    }
    default:
      return { phase: "scoring", detail: "Finalizing investigation assessment…" };
  }
}

function formatRiskLabel(risk: MediaForensicsReport["overall_risk"]): string {
  switch (risk) {
    case "low":
      return "Low Risk";
    case "medium":
      return "Medium Risk";
    case "high":
      return "High Risk";
    default:
      return "Inconclusive";
  }
}

function riskBadgeClass(risk: MediaForensicsReport["overall_risk"]): string {
  switch (risk) {
    case "low":
      return `${styles.stanceBadge} ${styles.stanceSupporting}`;
    case "medium":
      return `${styles.stanceBadge} ${styles.stanceReview}`;
    case "high":
      return `${styles.stanceBadge} ${styles.stanceContradicting}`;
    default:
      return `${styles.stanceBadge} ${styles.stanceUnrelated}`;
  }
}

function formatSignalCategory(category: ForensicSignal["category"]): string {
  switch (category) {
    case "metadata":
      return "Metadata";
    case "audio_visual":
      return "Audio/Visual";
    case "visual":
      return "Visual";
  }
}

function formatSignalStatus(status: ForensicSignal["status"]): string {
  switch (status) {
    case "normal":
      return "Normal";
    case "warning":
      return "Warning";
    case "elevated":
      return "Elevated";
    default:
      return "Unavailable";
  }
}

function signalStatusClass(status: ForensicSignal["status"]): string {
  switch (status) {
    case "normal":
      return `${styles.stanceBadge} ${styles.stanceSupporting}`;
    case "warning":
      return `${styles.stanceBadge} ${styles.stanceReview}`;
    case "elevated":
      return `${styles.stanceBadge} ${styles.stanceContradicting}`;
    default:
      return `${styles.stanceBadge} ${styles.stanceUnrelated}`;
  }
}

export default function InvestigationWorkspace() {
  const [text, setText] = useState("");
  const [videoFile, setVideoFile] = useState<File | null>(null);
  const [translateToEnglish, setTranslateToEnglish] = useState(false);
  const [videoLanguage, setVideoLanguage] = useState("auto");
  const [transcribing, setTranscribing] = useState(false);
  const [imageFile, setImageFile] = useState<File | null>(null);
  const [imagePreviewUrl, setImagePreviewUrl] = useState<string | null>(null);
  const [imageClaimText, setImageClaimText] = useState("");
  const [analyzingImage, setAnalyzingImage] = useState(false);
  const [addingImageAssertion, setAddingImageAssertion] = useState(false);
  const [inputType, setInputType] = useState<"text" | "url" | "video" | "image">("text");
  const [current, setCurrent] = useState<Investigation | null>(null);
  const [edits, setEdits] = useState<string[]>([]);
  const [history, setHistory] = useState<Summary[]>([]);
  const [learning, setLearning] = useState<Learning | null>(null);
  const [busy, setBusy] = useState(false);
  const [exportingFormat, setExportingFormat] = useState<ExportFormat | null>(null);
  const [error, setError] = useState("");
  const [connectionFailed, setConnectionFailed] = useState(false);
  const [notice, setNotice] = useState("");
  const [loading, setLoading] = useState(false);
  const [liveProgress, setLiveProgress] = useState<{
    claimId: string;
    phase: LiveStreamPhase;
    detail: string;
  } | null>(null);
  const [pollingFallbackClaim, setPollingFallbackClaim] = useState<string | null>(null);
  const [openSnapshots, setOpenSnapshots] = useState<Record<string, boolean>>({});
  const [snapshotsById, setSnapshotsById] = useState<Record<string, EvidenceSnapshot>>({});
  const [snapshotLoadingById, setSnapshotLoadingById] = useState<Record<string, boolean>>({});
  const [snapshotErrorById, setSnapshotErrorById] = useState<Record<string, string>>({});
  const [copiedSnapshotId, setCopiedSnapshotId] = useState<string | null>(null);

  const mounted = useRef(false);
  const generation = useRef(0);
  const action = useRef(0);
  const controller = useRef<AbortController | null>(null);
  const lastEventIdByClaimRef = useRef<Record<string, number>>({});
  const fileInputRef = useRef<HTMLInputElement | null>(null);
  const imageInputRef = useRef<HTMLInputElement | null>(null);
  const imagePreviewUrlRef = useRef<string | null>(null);

  const updateImageSelection = useCallback((nextFile: File | null) => {
    if (imagePreviewUrlRef.current && typeof URL !== "undefined" && typeof URL.revokeObjectURL === "function") {
      URL.revokeObjectURL(imagePreviewUrlRef.current);
      imagePreviewUrlRef.current = null;
    }
    setImageFile(nextFile);
    if (nextFile && typeof URL !== "undefined" && typeof URL.createObjectURL === "function") {
      const nextUrl = URL.createObjectURL(nextFile);
      imagePreviewUrlRef.current = nextUrl;
      setImagePreviewUrl(nextUrl);
    } else {
      setImagePreviewUrl(null);
    }
  }, []);

  const refresh = useCallback(async () => {
    const [items, status] = await Promise.all([
      api<Summary[]>("/investigations"),
      api<Learning>("/learning"),
    ]);
    if (mounted.current) {
      setHistory(items);
      setLearning(status);
      setConnectionFailed(false);
    }
  }, []);

  const load = useCallback(async (id: string) => {
    const request = generation.current;
    const item = await api<Investigation>(
      `/investigations/${id}`,
      "GET",
      undefined,
      undefined,
      controller.current?.signal,
    );
    if (mounted.current && request === generation.current) {
      setCurrent(item);
      setEdits(item.assertions.map(a => a.assertion_text));
      setAddingImageAssertion(false);
      setConnectionFailed(false);
      window.history.replaceState(null, "", `?investigation=${id}`);
    }
  }, []);

  const invalidate = useCallback(() => {
    ++action.current;
    controller.current?.abort();
    return ++generation.current;
  }, []);

  const navigate = useCallback(async (id: string | null) => {
    const request = invalidate();
    controller.current = new AbortController();
    setCurrent(null);
    setEdits([]);
    setBusy(false);
    setExportingFormat(null);
    setTranscribing(false);
    setAnalyzingImage(false);
    setAddingImageAssertion(false);
    setLoading(Boolean(id));
    setError("");
    setConnectionFailed(false);
    setNotice("");
    setLiveProgress(null);
    setPollingFallbackClaim(null);
    setOpenSnapshots({});
    setSnapshotsById({});
    setSnapshotLoadingById({});
    setSnapshotErrorById({});
    setCopiedSnapshotId(null);
    window.history.replaceState(null, "", id ? `?investigation=${id}` : "/");
    if (!id) return;
    try {
      await load(id);
    } catch (e) {
      if (mounted.current && request === generation.current) {
        setError((e as Error).message);
      }
    } finally {
      if (mounted.current && request === generation.current) {
        setLoading(false);
      }
    }
  }, [load, invalidate]);

  const retryConnection = useCallback(async () => {
    setError("");
    setConnectionFailed(false);
    try {
      await refresh();
      const id = new URLSearchParams(window.location.search).get("investigation");
      if (id && mounted.current) {
        await navigate(id);
      }
    } catch {
      if (mounted.current) {
        setConnectionFailed(true);
        setError("Unable to reach the verification service. Please ensure the server is running and try again.");
      }
    }
  }, [navigate, refresh]);

  useEffect(() => {
    mounted.current = true;
    let cancelled = false;
    refresh().catch(() => {
      if (!cancelled) {
        setConnectionFailed(true);
        setError("Unable to reach the verification service. Please ensure the server is running and try again.");
      }
    });
    const id = new URLSearchParams(window.location.search).get("investigation");
    if (id) {
      Promise.resolve().then(() => {
        if (!cancelled) void navigate(id);
      });
    }
    return () => {
      cancelled = true;
      mounted.current = false;
      if (imagePreviewUrlRef.current && typeof URL !== "undefined" && typeof URL.revokeObjectURL === "function") {
        URL.revokeObjectURL(imagePreviewUrlRef.current);
        imagePreviewUrlRef.current = null;
      }
      invalidate();
    };
  }, [navigate, refresh, invalidate]);

  const currentId = current?.claim_id;
  const currentStage = current?.stage;
  const isNonTerminalStage = Boolean(currentStage && ["queued", "retrieving"].includes(currentStage));
  const forcePollingForCurrent = Boolean(currentId && pollingFallbackClaim === currentId);
  const sseSupported =
    typeof window !== "undefined" &&
    typeof window.EventSource === "function" &&
    typeof getInvestigationStreamUrl === "function";
  const usingLiveSse = Boolean(isNonTerminalStage && sseSupported && !forcePollingForCurrent);

  useEffect(() => {
    if (!currentId || !isNonTerminalStage) return;
    const claimId = currentId;
    const request = generation.current;
    let cancelled = false;
    const active = () => !cancelled && mounted.current && request === generation.current;

    const canStream =
      !forcePollingForCurrent &&
      typeof window !== "undefined" &&
      typeof window.EventSource === "function" &&
      typeof getInvestigationStreamUrl === "function";

    if (!canStream) {
      const polling = new AbortController();
      let timer: ReturnType<typeof setTimeout>;
      async function poll() {
        try {
          const next = await api<Investigation>(
            `/investigations/${claimId}`,
            "GET",
            undefined,
            undefined,
            polling.signal,
          );
          if (active()) {
            setCurrent(next);
            if (!["queued", "retrieving"].includes(next.stage)) {
              setLiveProgress(null);
              await refresh();
              return;
            }
          }
        } catch (e) {
          if (active()) {
            setError(`Unable to refresh progress right now. ${(e as Error).message}`);
          }
        }
        if (active()) timer = setTimeout(poll, 2000);
      }
      timer = setTimeout(poll, 2000);
      return () => {
        cancelled = true;
        clearTimeout(timer);
        polling.abort();
      };
    }

    const syncController = new AbortController();
    let syncTimer: ReturnType<typeof setTimeout> | null = null;
    let syncInFlight = false;
    let syncPending = false;
    let closedIntentionally = false;
    let consecutiveErrors = 0;

    const startAfter = lastEventIdByClaimRef.current[claimId] ?? 0;
    const stream = new window.EventSource(getInvestigationStreamUrl(claimId, startAfter));

    async function runAuthoritativeSync() {
      if (!active()) return;
      if (syncInFlight) {
        syncPending = true;
        return;
      }
      syncInFlight = true;
      try {
        const next = await api<Investigation>(
          `/investigations/${claimId}`,
          "GET",
          undefined,
          undefined,
          syncController.signal,
        );
        if (active()) {
          setCurrent(next);
          if (!["queued", "retrieving"].includes(next.stage)) {
            closedIntentionally = true;
            stream.close();
            setLiveProgress(null);
            await refresh();
            return;
          }
        }
      } catch {
        // Keep streaming silently; terminal sync or fallback polling will reconcile if needed.
      } finally {
        syncInFlight = false;
        if (syncPending && active() && !closedIntentionally) {
          syncPending = false;
          void runAuthoritativeSync();
        }
      }
    }

    function scheduleProgressiveSync(immediate = false) {
      if (!active()) return;
      if (immediate) {
        if (syncTimer) {
          clearTimeout(syncTimer);
          syncTimer = null;
        }
        void runAuthoritativeSync();
        return;
      }
      if (syncTimer) return;
      syncTimer = setTimeout(() => {
        syncTimer = null;
        void runAuthoritativeSync();
      }, 180);
    }

    const handleEvent = (evt: Event) => {
      if (!active() || closedIntentionally) return;
      const msg = evt as MessageEvent;
      if (typeof msg.data !== "string" || !msg.data.trim()) return;
      consecutiveErrors = 0;

      let parsed: InvestigationStreamEvent;
      try {
        parsed = JSON.parse(msg.data) as InvestigationStreamEvent;
      } catch {
        return;
      }

      const rawId =
        typeof parsed.id === "number"
          ? parsed.id
          : msg.lastEventId
            ? Number.parseInt(msg.lastEventId, 10)
            : NaN;
      if (Number.isFinite(rawId) && rawId > (lastEventIdByClaimRef.current[claimId] ?? 0)) {
        lastEventIdByClaimRef.current[claimId] = rawId;
      }

      if (
        parsed.event_type === "complete" ||
        parsed.event_type === "partial" ||
        parsed.event_type === "failed"
      ) {
        closedIntentionally = true;
        stream.close();
        scheduleProgressiveSync(true);
        return;
      }

      const summary = describeStreamEvent(parsed);
      setLiveProgress({
        claimId,
        phase: summary.phase,
        detail: summary.detail,
      });

      if (
        parsed.event_type === "search_done" ||
        parsed.event_type === "evidence_added" ||
        parsed.event_type === "evidence_scored"
      ) {
        scheduleProgressiveSync(false);
      }
    };

    for (const eventName of STREAM_EVENT_NAMES) {
      stream.addEventListener(eventName, handleEvent);
    }
    stream.onmessage = handleEvent;

    stream.onerror = () => {
      if (!active() || closedIntentionally) return;
      consecutiveErrors += 1;
      if (consecutiveErrors >= 3) {
        closedIntentionally = true;
        stream.close();
        setPollingFallbackClaim(claimId);
      }
    };

    return () => {
      cancelled = true;
      closedIntentionally = true;
      if (syncTimer) clearTimeout(syncTimer);
      syncController.abort();
      stream.close();
    };
  }, [currentId, isNonTerminalStage, forcePollingForCurrent, refresh]);

  async function act(work: (active: () => boolean) => Promise<void>) {
    const request = generation.current;
    const operation = ++action.current;
    const active = () => mounted.current && request === generation.current && operation === action.current;
    setBusy(true);
    setError("");
    setConnectionFailed(false);
    setNotice("");
    try {
      await work(active);
    } catch (e) {
      if (active()) setError((e as Error).message);
    } finally {
      if (active()) {
        setBusy(false);
        setTranscribing(false);
        setAnalyzingImage(false);
      }
    }
  }

  function handleVideoFileSelect(selected: File | null) {
    setError("");
    if (!selected) {
      setVideoFile(null);
      return;
    }
    const lower = selected.name.toLowerCase();
    const hasAllowedExt = ALLOWED_MEDIA_EXTENSIONS.some(ext => lower.endsWith(ext));
    if (!hasAllowedExt) {
      setVideoFile(null);
      if (fileInputRef.current) fileInputRef.current.value = "";
      setError(`Unsupported file type. Allowed formats: ${ALLOWED_MEDIA_EXTENSIONS.join(", ")}.`);
      return;
    }
    if (selected.size > MAX_VIDEO_BYTES) {
      setVideoFile(null);
      if (fileInputRef.current) fileInputRef.current.value = "";
      setError("Selected file exceeds the 50 MB limit. Choose a smaller video or audio clip.");
      return;
    }
    setVideoFile(selected);
  }

  function handleImageFileSelect(selected: File | null) {
    setError("");
    if (!selected) {
      updateImageSelection(null);
      return;
    }
    const lower = selected.name.toLowerCase();
    const hasAllowedExt = ALLOWED_IMAGE_EXTENSIONS.some(ext => lower.endsWith(ext));
    if (!hasAllowedExt) {
      updateImageSelection(null);
      if (imageInputRef.current) imageInputRef.current.value = "";
      setError(`Unsupported image format. Allowed formats: ${ALLOWED_IMAGE_EXTENSIONS.join(", ")}.`);
      return;
    }
    if (selected.size > MAX_IMAGE_BYTES) {
      updateImageSelection(null);
      if (imageInputRef.current) imageInputRef.current.value = "";
      setError("Selected image exceeds the 20 MB limit. Choose a smaller image file.");
      return;
    }
    updateImageSelection(selected);
  }

  async function handleExport(claimId: string, format: ExportFormat) {
    setExportingFormat(format);
    setError("");
    setNotice("");
    try {
      const filename = await downloadInvestigationReport(claimId, format);
      if (mounted.current) {
        setNotice(`Report exported (${filename}).`);
      }
    } catch (e) {
      if (mounted.current) {
        setError((e as Error).message);
      }
    } finally {
      if (mounted.current) {
        setExportingFormat(null);
      }
    }
  }

  async function loadSnapshot(claimId: string, evidenceId: string) {
    const request = generation.current;
    setSnapshotLoadingById(prev => ({ ...prev, [evidenceId]: true }));
    setSnapshotErrorById(prev => {
      const next = { ...prev };
      delete next[evidenceId];
      return next;
    });
    try {
      const snap = await fetchEvidenceSnapshot(claimId, evidenceId, controller.current?.signal);
      if (mounted.current && request === generation.current) {
        setSnapshotsById(prev => ({ ...prev, [evidenceId]: snap }));
      }
    } catch (e) {
      if (mounted.current && request === generation.current) {
        setSnapshotErrorById(prev => ({
          ...prev,
          [evidenceId]: (e as Error).message || "Unable to load archived snapshot.",
        }));
      }
    } finally {
      if (mounted.current && request === generation.current) {
        setSnapshotLoadingById(prev => ({ ...prev, [evidenceId]: false }));
      }
    }
  }

  function toggleSnapshot(claimId: string, evidenceId: string) {
    const isCurrentlyOpen = Boolean(openSnapshots[evidenceId]);
    const nextOpen = !isCurrentlyOpen;
    setOpenSnapshots(prev => ({ ...prev, [evidenceId]: nextOpen }));
    if (nextOpen && !snapshotsById[evidenceId] && !snapshotLoadingById[evidenceId]) {
      void loadSnapshot(claimId, evidenceId);
    }
  }

  async function copySnapshotHash(evidenceId: string, sha256: string) {
    try {
      if (typeof navigator !== "undefined" && navigator.clipboard?.writeText) {
        await navigator.clipboard.writeText(sha256);
      }
      if (mounted.current) {
        setCopiedSnapshotId(evidenceId);
      }
    } catch {
      // Clipboard API may be restricted in non-HTTPS contexts; hash remains selectable in text.
    }
  }

  async function submitFeedback(evidence: Evidence, dimension: string, label: string, active: () => boolean) {
    let reviewer = localStorage.getItem("deepverify-reviewer");
    if (!reviewer) {
      reviewer = crypto.randomUUID();
      localStorage.setItem("deepverify-reviewer", reviewer);
    }
    await api(`/evidence/${evidence.id}/feedback`, "POST", { reviewer, dimension, label });
    if (active() && current) await load(current.claim_id);
    if (active()) setNotice("Feedback submitted for review.");
  }

  return (
    <div className={styles.workspace}>
      <header className={styles.header}>
        <Link href="/" className={styles.brand}>
          DeepVerify <span>RESEARCH</span>
        </Link>
        <nav className={styles.navLinks} aria-label="Primary navigation">
          <Link href="/">Investigate</Link>
          <Link href="/history">History</Link>
          <Link href="/review">Review</Link>
          <Link href="/evaluation">Evaluation</Link>
        </nav>
      </header>

      <main className={styles.grid}>
        <aside className={styles.sidebar}>
          <section>
            <h2>Recent investigations</h2>
            <p>Revisit prior claims, extracted assertions, and retrieved source evidence.</p>
            <button type="button" className={styles.secondary} onClick={() => void navigate(null)}>
              New investigation
            </button>
            <div className={styles.history}>
              {history.map(item => (
                <button
                  type="button"
                  key={item.claim_id}
                  className={current?.claim_id === item.claim_id ? styles.selected : ""}
                  onClick={() => void navigate(item.claim_id)}
                >
                  <strong>{item.memory_text.slice(0, 95)}</strong>
                  <small>
                    {item.stage} · {date(item.created_at)}
                  </small>
                </button>
              ))}
            </div>
            {history.length === 0 && <p style={{ marginTop: 14 }}>No investigations recorded yet.</p>}
          </section>

          {learning && (learning.memory || learning.stance) && (
            <section className={styles.learning} aria-label="Active models">
              <h2>Active models</h2>
              <div className={styles.modelPills}>
                {learning.memory && (
                  <span className={styles.modelPill}>
                    <span className={styles.statusDot} aria-hidden="true" />
                    {learning.memory}
                  </span>
                )}
                {learning.stance && (
                  <span className={styles.modelPill}>
                    <span className={styles.statusDot} aria-hidden="true" />
                    {learning.stance}
                  </span>
                )}
              </div>
              {learning.effective_ranker && (
                <p className={styles.hint} style={{ margin: 0 }}>
                  Ranker: {learning.effective_ranker}
                </p>
              )}
            </section>
          )}
        </aside>

        <div className={styles.content}>
          <div className={styles.intro}>
            <span className={styles.eyebrow}>EVIDENCE VERIFICATION</span>
            <h1>
              Investigate the claim.
              <br />
              Inspect the evidence.
            </h1>
            <p>
              Break complex claims, articles, or spoken video clips into verifiable assertions, retrieve live web
              sources, and inspect supporting or contradicting passages.
            </p>
          </div>

          {error && (
            <div role="alert" className={styles.error}>
              <div className={styles.errorRow}>
                <span>{error}</span>
                {connectionFailed && (
                  <button type="button" className={styles.secondary} onClick={() => void retryConnection()}>
                    Retry
                  </button>
                )}
              </div>
            </div>
          )}

          {loading && <p role="status">Loading investigation…</p>}
          {transcribing && (
            <div role="status" className={styles.notice}>
              Extracting audio and transcribing locally...
            </div>
          )}
          {analyzingImage && (
            <div role="status" className={styles.notice}>
              Running local image forensics (EXIF, ELA, sharpness, and noise-floor analysis)...
            </div>
          )}
          {notice && (
            <div role="status" className={styles.notice}>
              {notice}
            </div>
          )}

          <form
            className={styles.panel}
            onSubmit={event => {
              event.preventDefault();
              const activeProvider = learning?.default_provider || "duckduckgo";
              if (inputType === "image") {
                if (!imageFile) {
                  setError("Select an image file to inspect.");
                  return;
                }
                if (imageFile.size > MAX_IMAGE_BYTES) {
                  setError("Selected image exceeds the 20 MB limit. Choose a smaller image file.");
                  return;
                }
                const trimmedClaim = imageClaimText.trim();
                if (trimmedClaim.length > 0 && trimmedClaim.length < 5) {
                  setError("Accompanying claim must contain at least 5 characters, or leave it blank.");
                  return;
                }
                void act(async active => {
                  setAnalyzingImage(true);
                  const item = await createImageInvestigation(imageFile, {
                    provider: activeProvider,
                    claimText: trimmedClaim || undefined,
                  });
                  if (active()) {
                    setCurrent(item);
                    setEdits(item.assertions.map(a => a.assertion_text));
                    setAddingImageAssertion(false);
                    updateImageSelection(null);
                    setImageClaimText("");
                    if (imageInputRef.current) imageInputRef.current.value = "";
                    window.history.replaceState(null, "", `?investigation=${item.claim_id}`);
                  }
                  await refresh();
                });
                return;
              }
              if (inputType === "video") {
                if (!videoFile) {
                  setError("Select a video or audio file to transcribe.");
                  return;
                }
                if (videoFile.size > MAX_VIDEO_BYTES) {
                  setError("Selected file exceeds the 50 MB limit. Choose a smaller video or audio clip.");
                  return;
                }
                void act(async active => {
                  setTranscribing(true);
                  const hasCustomVideoOpts = translateToEnglish || videoLanguage !== "auto";
                  const item = hasCustomVideoOpts
                    ? await createVideoInvestigation(videoFile, {
                        provider: activeProvider,
                        task: translateToEnglish ? "translate" : "transcribe",
                        language: videoLanguage !== "auto" ? videoLanguage : undefined,
                      })
                    : await createVideoInvestigation(videoFile, activeProvider);
                  if (active()) {
                    setCurrent(item);
                    setEdits(item.assertions.map(a => a.assertion_text));
                    setVideoFile(null);
                    if (fileInputRef.current) fileInputRef.current.value = "";
                    window.history.replaceState(null, "", `?investigation=${item.claim_id}`);
                  }
                  await refresh();
                });
                return;
              }
              void act(async active => {
                const item = await api<Investigation>("/investigations", "POST", {
                  text,
                  input_type: inputType,
                  provider: activeProvider,
                });
                if (active()) await navigate(item.claim_id);
                await refresh();
              });
            }}
          >
            <h2>Start an investigation</h2>
            <div className={styles.tabs} role="tablist" aria-label="Input source type">
              <button
                type="button"
                role="tab"
                aria-selected={inputType === "text"}
                className={`${styles.tab} ${inputType === "text" ? styles.tabActive : ""}`}
                onClick={() => {
                  setError("");
                  setInputType("text");
                }}
              >
                Claim / Text
              </button>
              <button
                type="button"
                role="tab"
                aria-selected={inputType === "url"}
                className={`${styles.tab} ${inputType === "url" ? styles.tabActive : ""}`}
                onClick={() => {
                  setError("");
                  setInputType("url");
                }}
              >
                Article URL
              </button>
              <button
                type="button"
                role="tab"
                aria-selected={inputType === "video"}
                className={`${styles.tab} ${inputType === "video" ? styles.tabActive : ""}`}
                onClick={() => {
                  setError("");
                  setInputType("video");
                }}
              >
                Video File
              </button>
              <button
                type="button"
                role="tab"
                aria-selected={inputType === "image"}
                className={`${styles.tab} ${inputType === "image" ? styles.tabActive : ""}`}
                onClick={() => {
                  setError("");
                  setInputType("image");
                }}
              >
                Image File
              </button>
            </div>

            {inputType === "image" ? (
              <>
                <label htmlFor="image-upload">Local image file (up to 20 MB)</label>
                <div className={styles.filePicker}>
                  <input
                    ref={imageInputRef}
                    id="image-upload"
                    type="file"
                    accept=".jpg,.jpeg,.png,.webp,.bmp,.tiff,.tif"
                    disabled={busy}
                    onChange={e => handleImageFileSelect(e.target.files?.[0] ?? null)}
                  />
                  {imageFile && (
                    <div className={styles.imagePreviewRow}>
                      {imagePreviewUrl && (
                        <Image
                          src={imagePreviewUrl}
                          alt={`Preview of ${imageFile.name}`}
                          width={88}
                          height={66}
                          unoptimized
                          className={styles.imagePreviewThumb}
                        />
                      )}
                      <div className={styles.fileMeta} style={{ marginTop: 0 }}>
                        {imageFile.name} · {(imageFile.size / (1024 * 1024)).toFixed(2)} MB
                      </div>
                    </div>
                  )}
                </div>
                <label htmlFor="image-claim">Claim or caption to fact-check (optional)</label>
                <textarea
                  id="image-claim"
                  value={imageClaimText}
                  onChange={e => setImageClaimText(e.target.value)}
                  maxLength={12000}
                  rows={2}
                  disabled={busy}
                  placeholder="Optional: paste a caption or claim about this image to verify against live web sources…"
                />
                <p className={styles.hint}>
                  Supported formats: JPEG, PNG, WebP, BMP, TIFF. Runs 100% local EXIF/XMP/AI-provenance inspection,
                  JPEG Error Level Analysis (ELA), spatial focus consistency, and noise-floor dispersion.
                </p>
                <button disabled={busy || !imageFile} type="submit">
                  {busy
                    ? "Analyzing image…"
                    : imageClaimText.trim()
                      ? "Analyze image & extract assertions →"
                      : "Analyze image forensics →"}
                </button>
              </>
            ) : inputType === "video" ? (
              <>
                <label htmlFor="video-upload">Local video or audio file (up to 50 MB)</label>
                <div className={styles.filePicker}>
                  <input
                    ref={fileInputRef}
                    id="video-upload"
                    type="file"
                    accept=".mp4,.mov,.webm,.mkv,.mp3,.wav,.m4a"
                    disabled={busy}
                    onChange={e => handleVideoFileSelect(e.target.files?.[0] ?? null)}
                  />
                  {videoFile && (
                    <div className={styles.fileMeta}>
                      {videoFile.name} · {(videoFile.size / (1024 * 1024)).toFixed(2)} MB
                    </div>
                  )}
                </div>
                <div className={styles.videoOptions}>
                  <label className={styles.checkboxLabel} htmlFor="video-translate">
                    <input
                      id="video-translate"
                      type="checkbox"
                      checked={translateToEnglish}
                      disabled={busy}
                      onChange={e => setTranslateToEnglish(e.target.checked)}
                    />
                    <span>Translate non-English speech to English (recommended for web search)</span>
                  </label>
                  <div className={styles.languageField}>
                    <label htmlFor="video-language">Spoken language</label>
                    <select
                      id="video-language"
                      value={videoLanguage}
                      disabled={busy}
                      onChange={e => setVideoLanguage(e.target.value)}
                    >
                      <option value="auto">Auto-detect</option>
                      <option value="en">English</option>
                      <option value="hi">Hindi</option>
                      <option value="es">Spanish</option>
                      <option value="fr">French</option>
                      <option value="ar">Arabic</option>
                      <option value="de">German</option>
                      <option value="pt">Portuguese</option>
                      <option value="bn">Bengali</option>
                      <option value="ta">Tamil</option>
                      <option value="te">Telugu</option>
                      <option value="mr">Marathi</option>
                      <option value="ur">Urdu</option>
                    </select>
                  </div>
                </div>
                <p className={styles.hint}>
                  Supported formats: MP4, MOV, WebM, MKV, MP3, WAV, M4A. Audio is extracted and transcribed locally on
                  your machine before assertion review.
                </p>
                <button disabled={busy || !videoFile} type="submit">
                  {busy ? "Transcribing…" : "Transcribe & extract assertions →"}
                </button>
              </>
            ) : (
              <>
                <label htmlFor="claim">
                  {inputType === "text" ? "Claim or excerpt to verify" : "Public HTTP/HTTPS article URL"}
                </label>
                {inputType === "text" ? (
                  <textarea
                    id="claim"
                    value={text}
                    onChange={e => setText(e.target.value)}
                    required
                    minLength={5}
                    maxLength={12000}
                    rows={4}
                    placeholder="Paste a factual claim, quote, or paragraph to investigate…"
                  />
                ) : (
                  <input
                    id="claim"
                    type="url"
                    value={text}
                    onChange={e => setText(e.target.value)}
                    required
                    minLength={5}
                    maxLength={12000}
                    placeholder="https://example.com/news/article"
                  />
                )}
                <p className={styles.hint}>
                  Extracts editable assertions before searching live web sources so you can refine dates, names, and
                  locations.
                </p>
                <button disabled={busy} type="submit">
                  {busy ? "Extracting…" : "Extract assertions →"}
                </button>
              </>
            )}
          </form>

          {current && (
            <section className={styles.panel} aria-label="Investigation report">
              <div className={styles.rowBetween}>
                <div className={styles.reportTitleGroup}>
                  <h2 style={{ margin: 0 }}>Investigation report</h2>
                  <span className={styles.badge} style={{ marginBottom: 0 }}>
                    {current.stage}
                  </span>
                </div>
                <div className={styles.exportGroup} role="group" aria-label="Export report">
                  <span className={styles.exportLabel}>Export</span>
                  {(
                    [
                      ["markdown", "Markdown"],
                      ["json", "JSON"],
                      ["pdf", "PDF"],
                    ] as const
                  ).map(([fmt, label]) => (
                    <button
                      key={fmt}
                      type="button"
                      className={styles.exportButton}
                      disabled={exportingFormat !== null}
                      onClick={() => void handleExport(current.claim_id, fmt)}
                    >
                      {exportingFormat === fmt ? `${label}…` : label}
                    </button>
                  ))}
                </div>
              </div>
              <p className={styles.hint}>
                ID: {current.claim_id} · Created {date(current.created_at)} · Search:{" "}
                {formatProviderName(current.provider)}
                {current.media_filename ? ` · Source file: ${current.media_filename}` : ""}
                {typeof current.duration_seconds === "number" && current.duration_seconds > 0
                  ? ` (${current.duration_seconds.toFixed(1)}s)`
                  : ""}
              </p>

              {current.forensics && (() => {
                const fMeta = current.forensics.metadata;
                const isImageForensics =
                  current.forensics.media_type === "image" ||
                  fMeta.media_type === "image" ||
                  current.input_type === "IMAGE";
                return (
                  <section className={styles.forensicsCard} aria-label="Media forensics">
                    <div className={styles.forensicsHeader}>
                      <h3 className={styles.forensicsTitle}>Media Forensics</h3>
                      <span className={riskBadgeClass(current.forensics.overall_risk)}>
                        {formatRiskLabel(current.forensics.overall_risk)}
                      </span>
                    </div>
                    <p className={styles.forensicsSummary}>{current.forensics.summary}</p>

                    <div className={styles.techMetaBar}>
                      <span className={styles.techMetaItem}>
                        <strong>Resolution:</strong>
                        {fMeta.width && fMeta.height
                          ? `${fMeta.width}×${fMeta.height}`
                          : isImageForensics
                            ? "Unlisted"
                            : "Audio only"}
                      </span>
                      {isImageForensics ? (
                        <>
                          <span className={styles.techMetaItem}>
                            <strong>Format:</strong>
                            {fMeta.format ? fMeta.format.toUpperCase() : "Unlisted"}
                          </span>
                          <span className={styles.techMetaItem}>
                            <strong>Color Mode:</strong>
                            {fMeta.color_mode || "RGB"}
                          </span>
                          <span className={styles.techMetaItem}>
                            <strong>Camera:</strong>
                            {fMeta.camera_model || (fMeta.exif_present ? "Unlisted" : "EXIF: Stripped")}
                          </span>
                          <span className={styles.techMetaItem}>
                            <strong>Software:</strong>
                            {fMeta.ai_signature || fMeta.software || "Unlisted"}
                          </span>
                        </>
                      ) : (
                        <>
                          {fMeta.fps !== null && (
                            <span className={styles.techMetaItem}>
                              <strong>FPS:</strong>
                              {fMeta.fps}
                            </span>
                          )}
                          <span className={styles.techMetaItem}>
                            <strong>Codecs:</strong>
                            {[fMeta.video_codec, fMeta.audio_codec].filter(Boolean).join(" / ") || "Unlisted"}
                          </span>
                          <span className={styles.techMetaItem}>
                            <strong>Encoder:</strong>
                            {fMeta.encoder || "Unlisted"}
                          </span>
                          {fMeta.av_drift_ms !== null && (
                            <span className={styles.techMetaItem}>
                              <strong>A/V Drift:</strong>
                              {fMeta.av_drift_ms.toFixed(1)} ms
                            </span>
                          )}
                          {fMeta.sampled_frames > 0 && (
                            <span className={styles.techMetaItem}>
                              <strong>Frames:</strong>
                              {fMeta.sampled_frames} sampled
                            </span>
                          )}
                        </>
                      )}
                    </div>

                    <div className={styles.signalList}>
                      {current.forensics.signals.map((sig, idx) => (
                        <div key={`${sig.category}-${sig.name}-${idx}`} className={styles.signalRow}>
                          <div className={styles.signalTop}>
                            <div className={styles.signalTitleGroup}>
                              <span className={styles.categoryTag}>{formatSignalCategory(sig.category)}</span>
                              <span className={styles.signalName}>{sig.name}</span>
                            </div>
                            <span className={signalStatusClass(sig.status)}>{formatSignalStatus(sig.status)}</span>
                          </div>
                          <p className={styles.signalDetail}>{sig.detail}</p>
                        </div>
                      ))}
                    </div>
                  </section>
                );
              })()}

              {current.transcript && (() => {
                const detectedLanguage = current.language ?? current.transcript_quality?.language ?? null;
                const detectedLangProb =
                  current.language_probability ?? current.transcript_quality?.language_probability ?? null;
                const transcriptTask = current.task ?? current.transcript_quality?.task ?? "transcribe";
                const isLowConfidence = Boolean(
                  current.low_confidence ?? current.transcript_quality?.low_confidence,
                );
                const qualityNote = current.quality_note ?? current.transcript_quality?.quality_note ?? null;
                const hasRemediationGuidance = Boolean(
                  qualityNote && /translate|whisper_model/i.test(qualityNote),
                );
                return (
                  <>
                    {isLowConfidence && (
                      <div className={styles.warning} data-testid="transcript-quality-warning">
                        <strong>Review transcript before searching:</strong>{" "}
                        {qualityNote || "Low-confidence or non-English audio detected."}{" "}
                        {hasRemediationGuidance ? (
                          "Verify or edit the extracted assertions below before searching."
                        ) : (
                          <>
                            Verify or edit the extracted assertions below, or re-upload with{" "}
                            <strong>Translate non-English speech to English</strong> / a larger Whisper model (
                            <code>WHISPER_MODEL=small</code>).
                          </>
                        )}
                      </div>
                    )}
                    <details className={styles.transcriptBox} open={current.stage === "draft"}>
                      <summary className={styles.transcriptSummary}>
                        <span>
                          Local media transcript
                          {current.segments && current.segments.length > 0
                            ? ` (${current.segments.length} segments)`
                            : ""}
                        </span>
                        <span className={styles.transcriptBadges}>
                          {detectedLanguage && (
                            <span className={styles.metaPill}>
                              Language: {detectedLanguage.toUpperCase()}
                              {typeof detectedLangProb === "number"
                                ? ` (${Math.round(detectedLangProb * 100)}%)`
                                : ""}
                            </span>
                          )}
                          {transcriptTask === "translate" && (
                            <span className={`${styles.stanceBadge} ${styles.stanceSupporting}`}>
                              Translated to English
                            </span>
                          )}
                        </span>
                      </summary>
                      <p className={styles.transcriptText}>{current.transcript}</p>
                      {current.segments && current.segments.length > 0 && (
                        <ul className={styles.segmentList}>
                          {current.segments.map((seg, idx) => (
                            <li key={`${seg.start}-${idx}`} className={styles.segmentItem}>
                              <span className={styles.segmentTime}>
                                [{formatTimestamp(seg.start)}–{formatTimestamp(seg.end)}]
                              </span>
                              {seg.text}
                            </li>
                          ))}
                        </ul>
                      )}
                    </details>
                  </>
                );
              })()}

              {current.error && (
                <div className={styles.error}>
                  <div className={styles.errorRow}>
                    <span>{current.error}</span>
                    {current.provider === "serpapi" &&
                      (learning?.default_provider || "duckduckgo") === "duckduckgo" &&
                      ["partial", "draft"].includes(current.stage) && (
                        <button
                          type="button"
                          disabled={busy}
                          onClick={() =>
                            void act(async active => {
                              await api(`/investigations/${current.claim_id}/run`, "POST", {
                                provider: "duckduckgo",
                              });
                              if (active()) await load(current.claim_id);
                              await refresh();
                            })
                          }
                        >
                          Retry with DuckDuckGo
                        </button>
                      )}
                  </div>
                </div>
              )}

              {!current.error &&
                current.provider === "serpapi" &&
                (learning?.default_provider || "duckduckgo") === "duckduckgo" &&
                ["partial", "draft"].includes(current.stage) && (
                  <div className={styles.notice}>
                    <div className={styles.errorRow}>
                      <span>This investigation is configured for SerpAPI. You can switch it to keyless DuckDuckGo search.</span>
                      <button
                        type="button"
                        disabled={busy || (current.stage === "draft" && edits.some(x => x.trim().length < 5))}
                        onClick={() =>
                          void act(async active => {
                            if (current.stage === "draft") {
                              await api(`/investigations/${current.claim_id}/assertions`, "PUT", { assertions: edits });
                              if (!active()) return;
                            }
                            await api(`/investigations/${current.claim_id}/run`, "POST", {
                              provider: "duckduckgo",
                            });
                            if (active()) await load(current.claim_id);
                            await refresh();
                          })
                        }
                      >
                        Retry with DuckDuckGo
                      </button>
                    </div>
                  </div>
                )}

              {["queued", "retrieving"].includes(current.stage) && (() => {
                const scopedProgress =
                  liveProgress && liveProgress.claimId === current.claim_id ? liveProgress : null;
                const activePhase: LiveStreamPhase =
                  scopedProgress?.phase ?? (current.stage === "queued" ? "queued" : "searching");
                const phaseOrder: readonly { key: LiveStreamPhase; label: string }[] = [
                  { key: "searching", label: "Searching" },
                  { key: "extracting", label: "Extracting & archiving" },
                  { key: "scoring", label: "Scoring" },
                ];
                const rankMap: Record<LiveStreamPhase, number> = {
                  queued: 0,
                  searching: 1,
                  extracting: 2,
                  scoring: 3,
                };
                const currentRank = rankMap[activePhase];
                const completedSearches = current.searches.filter(s => s.state === "complete").length;
                const fallbackSummary =
                  current.stage === "queued"
                    ? "Queued for live web retrieval…"
                    : "Retrieving and analyzing source passages…";
                return (
                  <div role="status" className={styles.liveBanner} data-testid="live-progress-banner">
                    <div className={styles.liveHeaderRow}>
                      <div className={styles.liveSteps} aria-label="Retrieval pipeline stage">
                        {phaseOrder.map(step => {
                          const stepRank = rankMap[step.key];
                          const isStepActive = currentRank === stepRank;
                          const isStepDone = currentRank > stepRank;
                          return (
                            <span
                              key={step.key}
                              className={`${styles.liveStep} ${
                                isStepActive
                                  ? styles.liveStepActive
                                  : isStepDone
                                    ? styles.liveStepDone
                                    : ""
                              }`}
                            >
                              {step.label}
                            </span>
                          );
                        })}
                      </div>
                      <span className={styles.liveTransportPill}>
                        {usingLiveSse ? "Live stream" : "Auto-refresh"}
                      </span>
                    </div>
                    <p className={styles.liveDetailText}>
                      {scopedProgress?.detail || fallbackSummary} ({completedSearches}/
                      {current.assertions.length} assertions searched)
                    </p>
                  </div>
                );
              })()}

              {current.stage === "draft" || addingImageAssertion ? (
                <>
                  <p>
                    Review and refine the assertions below before running live search. Split compound claims so each
                    assertion tests one clear statement.
                  </p>
                  {edits.map((value, i) => (
                    <div key={i} className={styles.editor}>
                      <label htmlFor={`assertion-${i}`}>Assertion {i + 1}</label>
                      <textarea
                        id={`assertion-${i}`}
                        value={value}
                        minLength={5}
                        maxLength={1500}
                        onChange={e => setEdits(edits.map((s, n) => (n === i ? e.target.value : s)))}
                      />
                      <button
                        type="button"
                        className={styles.secondary}
                        disabled={edits.length === 1 && !addingImageAssertion}
                        onClick={() => {
                          if (edits.length === 1 && addingImageAssertion) {
                            setAddingImageAssertion(false);
                            setEdits([]);
                            return;
                          }
                          setEdits(edits.filter((_, n) => n !== i));
                        }}
                      >
                        {edits.length === 1 && addingImageAssertion ? "Cancel" : "Remove"}
                      </button>
                    </div>
                  ))}
                  <div className={styles.row}>
                    <button
                      type="button"
                      className={styles.secondary}
                      disabled={edits.length >= 20}
                      onClick={() => setEdits([...edits, ""])}
                    >
                      Add assertion
                    </button>
                    <button
                      type="button"
                      disabled={busy || edits.length === 0 || edits.some(x => x.trim().length < 5)}
                      onClick={() =>
                        void act(async active => {
                          await api(`/investigations/${current.claim_id}/assertions`, "PUT", { assertions: edits });
                          if (!active()) return;
                          await api(`/investigations/${current.claim_id}/run`, "POST");
                          if (active()) {
                            setAddingImageAssertion(false);
                            await load(current.claim_id);
                          }
                          await refresh();
                        })
                      }
                    >
                      Save assertions &amp; search sources
                    </button>
                  </div>
                </>
              ) : current.input_type === "IMAGE" && current.assertions.length === 0 ? (
                <div className={styles.forensicsOnlyBox}>
                  <p>
                    Local image forensic inspection is complete. No textual claim was attached for web fact-checking,
                    and you can export the full forensic report above in Markdown, JSON, or PDF.
                  </p>
                  <button
                    type="button"
                    className={styles.secondary}
                    disabled={busy}
                    onClick={() => {
                      setEdits([""]);
                      setAddingImageAssertion(true);
                    }}
                  >
                    Add claim assertion to fact-check
                  </button>
                </div>
              ) : (
                current.assertions.map((assertion, i) => (
                  <article key={assertion.id} className={styles.assertion}>
                    <span className={styles.eyebrow}>ASSERTION {i + 1}</span>
                    <h3>{assertion.assertion_text}</h3>
                    <p className={styles.hint}>
                      Entities: {labels(assertion.entity_names_json)} · Dates: {labels(assertion.dates)} · Locations:{" "}
                      {labels(assertion.locations)}
                    </p>
                    <div className={styles.stanceRow}>
                      <span className={stanceBadgeClass(assertion.assessment)}>
                        {formatStanceLabel(assertion.assessment)}
                      </span>
                    </div>
                    <p>{assertion.explanation}</p>

                    {assertion.evidence.length === 0 && <p>No sources retrieved for this assertion yet.</p>}

                    {assertion.evidence.map(evidence => {
                      const reviewedStance = evidence.feedback.some(
                        f => f.dimension === "stance" && f.approval === "approved",
                      );
                      const confidenceText = extractConfidence(evidence.explanation);
                      return (
                        <div className={styles.evidence} key={evidence.id}>
                          <span className={styles.eyebrow}>{formatPassageKind(evidence.passage_kind)}</span>
                          <h4>
                            <a href={evidence.source_url} target="_blank" rel="noopener noreferrer">
                              {evidence.source_name} ↗
                            </a>
                          </h4>
                          <p className={styles.url}>{evidence.source_url}</p>
                          <blockquote>{evidence.content_snippet}</blockquote>

                          {evidence.source && (
                            <>
                              {evidence.source.context && (
                                <details>
                                  <summary>Surrounding article context</summary>
                                  <blockquote>{evidence.source.context}</blockquote>
                                </details>
                              )}
                              {evidence.source.extraction_status === "extracted" && (
                                <details className={styles.audit}>
                                  <summary>Source details &amp; original search snippet</summary>
                                  <p className={styles.hint}>
                                    Final URL:{" "}
                                    <a href={evidence.source.final_url} target="_blank" rel="noopener noreferrer">
                                      {evidence.source.final_url} ↗
                                    </a>
                                    <br />
                                    Fetched: {date(evidence.source.source_retrieved_at)} · Offsets:{" "}
                                    {evidence.source.start_offset}–{evidence.source.end_offset}
                                  </p>
                                  <blockquote>{evidence.source.search_snippet}</blockquote>
                                </details>
                              )}
                            </>
                          )}

                          <div className={styles.stanceRow}>
                            <span className={stanceBadgeClass(evidence.effective_stance)}>
                              {formatStanceLabel(evidence.effective_stance)}
                            </span>
                            <span className={styles.metaPill}>
                              {reviewedStance ? "Reviewed stance" : evidence.classification_method}
                            </span>
                            {confidenceText && <span className={styles.metaPill}>{confidenceText}</span>}
                            {evidence.predicted_stance !== evidence.effective_stance && (
                              <span className={styles.metaPill}>
                                Model: {formatStanceLabel(evidence.predicted_stance)}
                              </span>
                            )}
                          </div>
                          <p style={{ fontSize: 13.5, margin: "6px 0 10px" }}>{evidence.explanation}</p>

                          <p className={styles.hint}>
                            Published: {evidence.publication_date || "Unlisted"} · Retrieved:{" "}
                            {date(evidence.retrieved_at)} · Ranker: {evidence.ranker}
                          </p>

                          {evidence.snapshot_status === "archived" && evidence.snapshot_sha256 ? (() => {
                            const isSnapshotOpen = Boolean(openSnapshots[evidence.id]);
                            const loadedSnapshot = snapshotsById[evidence.id];
                            const isLoadingSnapshot = Boolean(snapshotLoadingById[evidence.id]);
                            const snapshotErr = snapshotErrorById[evidence.id];
                            return (
                              <div className={styles.snapshotSection}>
                                <div className={styles.snapshotBar}>
                                  <div className={styles.snapshotMetaGroup}>
                                    <span className={styles.snapshotBadge}>
                                      Archived · SHA-256 {evidence.snapshot_sha256.slice(0, 12)}…
                                    </span>
                                    {evidence.snapshot_captured_at && (
                                      <span className={styles.snapshotTimestamp}>
                                        Captured {date(evidence.snapshot_captured_at)}
                                      </span>
                                    )}
                                    {typeof evidence.snapshot_byte_size === "number" && (
                                      <span className={styles.snapshotTimestamp}>
                                        · {formatBytes(evidence.snapshot_byte_size)}
                                      </span>
                                    )}
                                    {evidence.snapshot_truncated && (
                                      <span className={styles.snapshotTruncatedPill}>Truncated</span>
                                    )}
                                  </div>
                                  <button
                                    type="button"
                                    className={`${styles.secondary} ${styles.snapshotToggle}`}
                                    aria-expanded={isSnapshotOpen}
                                    onClick={() => toggleSnapshot(current.claim_id, evidence.id)}
                                  >
                                    {isSnapshotOpen ? "Hide snapshot" : "View snapshot"}
                                  </button>
                                </div>

                                {isSnapshotOpen && (
                                  <div
                                    className={styles.snapshotDrawer}
                                    role="region"
                                    aria-label={`Archived snapshot for ${evidence.source_name}`}
                                  >
                                    {isLoadingSnapshot && (
                                      <p className={styles.hint} style={{ margin: 0 }}>
                                        Loading archived snapshot…
                                      </p>
                                    )}
                                    {!isLoadingSnapshot && snapshotErr && (
                                      <div className={styles.snapshotErrorRow}>
                                        <span>{snapshotErr}</span>
                                        <button
                                          type="button"
                                          className={`${styles.secondary} ${styles.snapshotToggle}`}
                                          onClick={() => void loadSnapshot(current.claim_id, evidence.id)}
                                        >
                                          Retry snapshot
                                        </button>
                                      </div>
                                    )}
                                    {!isLoadingSnapshot && !snapshotErr && loadedSnapshot && (
                                      <>
                                        <div className={styles.snapshotHashRow}>
                                          <code className={styles.snapshotHash}>
                                            SHA-256: {loadedSnapshot.sha256}
                                          </code>
                                          <button
                                            type="button"
                                            className={`${styles.secondary} ${styles.snapshotCopyBtn}`}
                                            onClick={() =>
                                              void copySnapshotHash(evidence.id, loadedSnapshot.sha256)
                                            }
                                          >
                                            {copiedSnapshotId === evidence.id ? "Copied" : "Copy SHA-256"}
                                          </button>
                                        </div>
                                        <p className={styles.hint} style={{ margin: "6px 0 8px" }}>
                                          Captured {date(loadedSnapshot.captured_at)} ·{" "}
                                          {formatBytes(loadedSnapshot.byte_size)}
                                          {loadedSnapshot.content_type
                                            ? ` · ${loadedSnapshot.content_type}`
                                            : ""}
                                          {typeof loadedSnapshot.http_status === "number"
                                            ? ` · HTTP ${loadedSnapshot.http_status}`
                                            : ""}
                                        </p>
                                        {loadedSnapshot.truncated && (
                                          <p className={styles.snapshotTruncatedNotice}>
                                            Archived text was truncated at the workspace snapshot byte cap (
                                            {formatBytes(loadedSnapshot.byte_size)}). The SHA-256 digest above
                                            verifies this exact stored snapshot.
                                          </p>
                                        )}
                                        <pre className={styles.snapshotText}>{loadedSnapshot.text}</pre>
                                      </>
                                    )}
                                  </div>
                                )}
                              </div>
                            );
                          })() : (
                            <div className={styles.snapshotUnavailableRow}>
                              <span className={styles.snapshotUnavailable}>Snapshot unavailable</span>
                            </div>
                          )}

                          <div className={styles.row}>
                            <span style={{ fontSize: 13, fontWeight: 600 }}>Source relevance:</span>
                            {["relevant", "irrelevant"].map(label => (
                              <button
                                type="button"
                                className={styles.secondary}
                                key={label}
                                disabled={busy}
                                onClick={() => void act(active => submitFeedback(evidence, "relevance", label, active))}
                              >
                                {label === "relevant" ? "Relevant" : "Irrelevant"}
                              </button>
                            ))}
                          </div>

                          <label>
                            Propose stance review
                            <select
                              value=""
                              disabled={busy}
                              onChange={event => {
                                if (event.target.value) {
                                  void act(active => submitFeedback(evidence, "stance", event.target.value, active));
                                }
                              }}
                            >
                              <option value="">Select stance…</option>
                              {(["supporting", "contradicting", "unrelated", "needing review"] as const).map(s => (
                                <option key={s} value={s}>
                                  {formatStanceLabel(s)}
                                </option>
                              ))}
                            </select>
                          </label>

                          {evidence.feedback.map(f => (
                            <small className={styles.feedback} key={f.id}>
                              {f.dimension}: {formatStanceLabel(f.label)} ({f.approval})
                            </small>
                          ))}
                        </div>
                      );
                    })}
                  </article>
                ))
              )}

              {current.stage === "partial" && (
                <div className={styles.row}>
                  <button
                    type="button"
                    className={
                      current.provider === "serpapi" && (learning?.default_provider || "duckduckgo") === "duckduckgo"
                        ? styles.secondary
                        : undefined
                    }
                    disabled={busy}
                    onClick={() =>
                      void act(async active => {
                        await api(`/investigations/${current.claim_id}/run`, "POST");
                        if (active()) await load(current.claim_id);
                        await refresh();
                      })
                    }
                  >
                    Retry incomplete searches
                  </button>
                </div>
              )}

              <section className={styles.related}>
                <h3>Related investigations</h3>
                <p className={styles.hint}>
                  Semantically and lexically related prior research. Every new investigation retrieves fresh web
                  evidence.
                </p>
                {current.related.map(item => (
                  <button
                    type="button"
                    key={item.claim_id}
                    className={styles.secondary}
                    onClick={() => void navigate(item.claim_id)}
                  >
                    {item.memory_text.slice(0, 100)}
                    {typeof item.similarity === "number" ? ` · ${(item.similarity * 100).toFixed(0)}% match` : ""} ·{" "}
                    {date(item.created_at)}
                  </button>
                ))}
                {!current.related.length && <p className={styles.hint}>No related prior investigations yet.</p>}
              </section>

              <details className={styles.audit}>
                <summary>Search log &amp; processing trace</summary>
                {current.searches.map(s => (
                  <div key={s.id}>
                    <strong>{s.query}</strong>
                    <p>
                      {s.state} · {date(s.retrieved_at)}
                    </p>
                    {s.error && <p className={styles.error}>{s.error}</p>}
                  </div>
                ))}
                {current.audit.map(a => (
                  <div key={a.id}>
                    <strong>{a.stage_name}</strong>
                    <p>
                      {a.output_summary}
                      <br />
                      <small>{date(a.timestamp)}</small>
                    </p>
                  </div>
                ))}
              </details>
            </section>
          )}
        </div>
      </main>
    </div>
  );
}
