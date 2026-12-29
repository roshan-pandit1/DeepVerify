export const API_BASE = (process.env.NEXT_PUBLIC_API_BASE_URL || "http://127.0.0.1:8000").replace(/\/$/, "");

export class ApiConnectionError extends Error {
  constructor(message = "Unable to connect to the DeepVerify verification service. Ensure the backend service is running and try again.") {
    super(message);
    this.name = "ApiConnectionError";
  }
}

async function parseErrorResponse(response: Response): Promise<never> {
  const data = await response.json().catch(() => ({}));
  if (typeof data.detail === "string" && data.detail.trim()) {
    throw new Error(data.detail);
  }
  if (response.status === 413) {
    throw new Error("Uploaded file exceeds the workspace size limit.");
  }
  if (response.status === 404) {
    throw new Error("The requested verification endpoint or record could not be found.");
  }
  throw new Error(response.statusText || "Request could not be completed.");
}

export async function api<T>(path: string, method = "GET", body?: unknown, token?: string, signal?: AbortSignal): Promise<T> {
  let response: Response;
  try {
    response = await fetch(`${API_BASE}/api${path}`, {
      method,
      headers: { "Content-Type": "application/json", ...(token ? { Authorization: `Bearer ${token}` } : {}) },
      body: body === undefined ? undefined : JSON.stringify(body),
      signal: signal ? AbortSignal.any([signal, AbortSignal.timeout(30000)]) : AbortSignal.timeout(30000),
    });
  } catch (err) {
    if (err instanceof DOMException && err.name === "AbortError") {
      throw err;
    }
    throw new ApiConnectionError();
  }
  if (!response.ok) {
    await parseErrorResponse(response);
  }
  return response.json();
}

export type ExportFormat = "markdown" | "json" | "pdf";

export type SnapshotStatus = "archived" | "unavailable";

export type EvidenceSnapshot = {
  evidence_id: string;
  claim_id: string;
  status: "archived";
  url: string;
  final_url: string;
  captured_at: string;
  http_status: number | null;
  content_type: string | null;
  byte_size: number;
  truncated: boolean;
  sha256: string;
  text: string;
};

export type InvestigationStreamEventType =
  | "queued"
  | "stage"
  | "searching"
  | "search_done"
  | "extracting"
  | "archiving"
  | "evidence_added"
  | "evidence_scored"
  | "complete"
  | "partial"
  | "failed";

export type InvestigationStreamEvent = {
  id: number;
  claim_id: string;
  event_type: InvestigationStreamEventType;
  stage: string;
  created_at: string;
  payload: Record<string, unknown>;
};

export function getInvestigationStreamUrl(claimId: string, after = 0): string {
  const cursor = Number.isFinite(after) && after > 0 ? Math.floor(after) : 0;
  return `${API_BASE}/api/investigations/${encodeURIComponent(claimId)}/stream?after=${cursor}`;
}

export async function fetchEvidenceSnapshot(
  claimId: string,
  evidenceId: string,
  signal?: AbortSignal,
): Promise<EvidenceSnapshot> {
  return api<EvidenceSnapshot>(
    `/investigations/${encodeURIComponent(claimId)}/evidence/${encodeURIComponent(evidenceId)}/snapshot`,
    "GET",
    undefined,
    undefined,
    signal,
  );
}

export function getInvestigationExportUrl(claimId: string, format: ExportFormat = "markdown"): string {
  return `${API_BASE}/api/investigations/${encodeURIComponent(claimId)}/export?format=${encodeURIComponent(format)}`;
}

export async function downloadInvestigationReport(
  claimId: string,
  format: ExportFormat = "markdown",
  signal?: AbortSignal,
): Promise<string> {
  let response: Response;
  try {
    response = await fetch(getInvestigationExportUrl(claimId, format), {
      method: "GET",
      signal: signal ? AbortSignal.any([signal, AbortSignal.timeout(30000)]) : AbortSignal.timeout(30000),
    });
  } catch (err) {
    if (err instanceof DOMException && err.name === "AbortError") {
      throw err;
    }
    throw new ApiConnectionError();
  }
  if (!response.ok) {
    await parseErrorResponse(response);
  }
  const disposition = response.headers.get("Content-Disposition") || "";
  const match = disposition.match(/filename="?([^";]+)"?/i);
  const ext = format === "markdown" ? "md" : format;
  const shortId = claimId.replace(/[^A-Za-z0-9_-]/g, "").slice(0, 8) || "report";
  const filename = match?.[1] || `deepverify-${shortId}.${ext}`;

  const blob = await response.blob();
  const objectUrl = URL.createObjectURL(blob);
  try {
    const anchor = document.createElement("a");
    anchor.href = objectUrl;
    anchor.download = filename;
    anchor.style.display = "none";
    document.body.appendChild(anchor);
    anchor.click();
    anchor.remove();
  } finally {
    URL.revokeObjectURL(objectUrl);
  }
  return filename;
}

export type LiveSearchProvider = "duckduckgo" | "serpapi";

export async function runInvestigation(
  claimId: string,
  provider?: LiveSearchProvider,
  signal?: AbortSignal,
): Promise<Investigation> {
  return api<Investigation>(
    `/investigations/${encodeURIComponent(claimId)}/run`,
    "POST",
    provider ? { provider } : undefined,
    undefined,
    signal,
  );
}

export type WhisperTask = "transcribe" | "translate";

export type VideoInvestigationOptions = {
  provider?: string;
  task?: WhisperTask;
  language?: string;
  signal?: AbortSignal;
};

export async function createVideoInvestigation(
  file: File,
  providerOrOptions: string | VideoInvestigationOptions = "duckduckgo",
  signal?: AbortSignal,
): Promise<Investigation> {
  const opts: VideoInvestigationOptions =
    typeof providerOrOptions === "string"
      ? { provider: providerOrOptions, signal }
      : { ...providerOrOptions, signal: providerOrOptions.signal ?? signal };
  const form = new FormData();
  form.append("file", file);
  form.append("provider", opts.provider || "duckduckgo");
  if (opts.task) {
    form.append("task", opts.task);
  }
  if (opts.language && opts.language !== "auto") {
    form.append("language", opts.language);
  }
  const activeSignal = opts.signal;
  let response: Response;
  try {
    response = await fetch(`${API_BASE}/api/investigations/video`, {
      method: "POST",
      body: form,
      signal: activeSignal ? AbortSignal.any([activeSignal, AbortSignal.timeout(180000)]) : AbortSignal.timeout(180000),
    });
  } catch (err) {
    if (err instanceof DOMException && err.name === "AbortError") {
      throw err;
    }
    throw new ApiConnectionError();
  }
  if (!response.ok) {
    await parseErrorResponse(response);
  }
  return response.json();
}

export type ImageInvestigationOptions = {
  claimText?: string;
  provider?: string;
  signal?: AbortSignal;
};

export async function createImageInvestigation(
  file: File,
  options: ImageInvestigationOptions = {},
  signal?: AbortSignal,
): Promise<Investigation> {
  const form = new FormData();
  form.append("file", file);
  form.append("provider", options.provider || "duckduckgo");
  if (options.claimText && options.claimText.trim()) {
    form.append("claim_text", options.claimText.trim());
  }
  const activeSignal = options.signal ?? signal;
  let response: Response;
  try {
    response = await fetch(`${API_BASE}/api/investigations/image`, {
      method: "POST",
      body: form,
      signal: activeSignal ? AbortSignal.any([activeSignal, AbortSignal.timeout(60000)]) : AbortSignal.timeout(60000),
    });
  } catch (err) {
    if (err instanceof DOMException && err.name === "AbortError") {
      throw err;
    }
    throw new ApiConnectionError();
  }
  if (!response.ok) {
    await parseErrorResponse(response);
  }
  return response.json();
}

export type TranscriptQualityMetadata = {
  task?: WhisperTask;
  language?: string | null;
  language_probability?: number | null;
  avg_logprob?: number | null;
  no_speech_prob?: number | null;
  low_confidence?: boolean;
  quality_note?: string | null;
};
export type TranscriptSegment = { start: number; end: number; text: string };
export type ForensicSignal = {
  category: "metadata" | "audio_visual" | "visual";
  name: string;
  status: "normal" | "warning" | "elevated" | "unavailable";
  detail: string;
  metric: number | null;
};
export type MediaForensicsMetadata = {
  media_type?: "video" | "audio" | "image";
  format: string | null;
  color_mode?: string | null;
  camera_model?: string | null;
  software?: string | null;
  capture_date?: string | null;
  exif_present?: boolean;
  ai_signature?: string | null;
  video_codec: string | null;
  audio_codec: string | null;
  width: number | null;
  height: number | null;
  fps: number | null;
  duration_seconds: number | null;
  encoder: string | null;
  av_drift_ms: number | null;
  sampled_frames: number;
};
export type MediaForensicsReport = {
  overall_risk: "low" | "medium" | "high" | "inconclusive";
  media_type?: "video" | "audio" | "image";
  summary: string;
  metadata: MediaForensicsMetadata;
  signals: ForensicSignal[];
};
export type Feedback = { id: string; dimension: string; label: string; approval: string };
export type Evidence = {
  id: string; source_name: string; source_url: string; content_snippet: string;
  publication_date: string | null; retrieved_at: string; retrieval_method: string;
  passage_kind: string; predicted_stance: string; effective_stance: string;
  classification_method: string; explanation: string; fixture: number; ranker: string; feedback: Feedback[];
  snapshot_status?: SnapshotStatus;
  snapshot_sha256?: string | null;
  snapshot_captured_at?: string | null;
  snapshot_byte_size?: number | null;
  snapshot_truncated?: boolean;
  snapshot_error?: string | null;
  source: {
    source_id: string; final_url: string; source_retrieved_at: string; extraction_method: string;
    extraction_status: string; extraction_error: string | null; content_hash: string | null;
    body_hash: string | null; date_method: string | null; context: string; search_snippet: string;
    start_offset: number | null; end_offset: number | null; selection_method: string;
  } | null;
};
export type Assertion = {
  id: string; assertion_text: string; entity_names_json: string; dates: string; locations: string;
  assessment: string; explanation: string; evidence: Evidence[];
};
export type Summary = { claim_id: string; stage: string; provider: string; memory_text: string; created_at: string };
export type Investigation = Summary & {
  error: string | null; assertions: Assertion[];
  job: { state: string; attempts: number } | null;
  searches: { id: string; assertion_id: string; query: string; provider: string; retrieved_at: string; state: string; error: string | null }[];
  audit: { id: string; stage_name: string; output_summary: string; timestamp: string }[];
  related: (Summary & { method: string; reuse: string; similarity?: number })[];
  input_type?: string;
  media_filename?: string;
  claim_text?: string | null;
  transcript?: string;
  segments?: TranscriptSegment[];
  duration_seconds?: number;
  task?: WhisperTask;
  language?: string | null;
  language_probability?: number | null;
  avg_logprob?: number | null;
  no_speech_prob?: number | null;
  low_confidence?: boolean;
  quality_note?: string | null;
  transcript_quality?: TranscriptQualityMetadata | null;
  forensics?: MediaForensicsReport | null;
};
export type Learning = {
  status: string;
  active_ranker: string;
  effective_ranker: string;
  approved_live_examples: number;
  memory: string;
  stance?: string;
  default_provider?: string;
  training: string;
};
