"use client";

import { useState } from "react";
import Link from "next/link";
import { api, type Feedback } from "@/lib/investigation-api";
import { formatStanceLabel, stanceBadgeClass } from "@/components/InvestigationWorkspace";
import styles from "@/components/InvestigationWorkspace.module.css";

type ReviewItem = Feedback & {
  assertion_text: string;
  content_snippet: string;
  source_url: string;
  reviewer: string;
  fixture: number;
  predicted_stance: string;
  passage_kind: string;
  classification_method: string;
  stance_explanation: string;
  context: string | null;
  extraction_status: string | null;
  extraction_error: string | null;
};
type History = { id: string; feedback_id: string; decision: string; reason: string; created_at: string };

export default function ReviewDesk() {
  const [token, setToken] = useState("");
  const [items, setItems] = useState<ReviewItem[]>([]);
  const [history, setHistory] = useState<History[]>([]);
  const [reason, setReason] = useState("");
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);

  async function load() {
    const data = await api<{ feedback: ReviewItem[]; review_history: History[] }>(
      "/admin/feedback",
      "GET",
      undefined,
      token,
    );
    setItems(data.feedback);
    setHistory(data.review_history);
  }

  async function act(work: () => Promise<void>) {
    setBusy(true);
    setError("");
    try {
      await work();
    } catch (e) {
      setError((e as Error).message);
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className={styles.workspace}>
      <header className={styles.header}>
        <Link className={styles.brand} href="/">
          DeepVerify <span>RESEARCH</span>
        </Link>
        <nav className={styles.navLinks} aria-label="Primary navigation">
          <Link href="/">Investigate</Link>
          <Link href="/history">History</Link>
          <Link href="/review">Review</Link>
          <Link href="/evaluation">Evaluation</Link>
        </nav>
      </header>

      <main style={{ maxWidth: 920, margin: "0 auto", padding: "44px 32px 64px" }}>
        <span className={styles.eyebrow}>HUMAN VERIFICATION</span>
        <h1 style={{ fontSize: 34, fontWeight: 700, margin: "10px 0 12px" }}>Evidence review desk</h1>
        <p style={{ color: "#4c6057", lineHeight: 1.6, marginBottom: 24 }}>
          Inspect the assertion and source passage before approving or rejecting proposed feedback. Approved stance
          reviews update assertion assessments, and approved relevance labels feed batch ranker updates.
        </p>

        <section className={styles.panel}>
          <label htmlFor="admin-token">
            Administrator token
            <input
              id="admin-token"
              type="password"
              autoComplete="off"
              value={token}
              onChange={e => setToken(e.target.value)}
            />
          </label>
          <p className={styles.hint}>Held in page memory for the active browser tab only.</p>
          <button type="button" disabled={busy || !token.trim()} onClick={() => void act(load)}>
            {busy ? "Loading…" : "Load review queue"}
          </button>
        </section>

        {error && (
          <p role="alert" className={styles.error}>
            {error}
          </p>
        )}

        <section className={styles.panel}>
          <label htmlFor="review-reason">
            Decision note (required, at least 5 characters)
            <textarea
              id="review-reason"
              value={reason}
              onChange={e => setReason(e.target.value)}
              minLength={5}
              maxLength={1000}
              placeholder="Summarize why this source supports, contradicts, or is unrelated to the assertion…"
            />
          </label>
        </section>

        {items.map(item => (
          <article className={styles.panel} key={item.id}>
            <span className={styles.eyebrow}>
              {item.dimension} review · {item.approval}
            </span>
            <h2 style={{ marginTop: 8 }}>{item.assertion_text}</h2>
            <blockquote>{item.content_snippet}</blockquote>
            <a href={item.source_url} target="_blank" rel="noopener noreferrer">
              Open original source ↗
            </a>
            <p className={styles.hint} style={{ marginTop: 8 }}>
              {item.passage_kind} · Extraction: {item.extraction_status || "not recorded"}
            </p>
            {item.context && (
              <details>
                <summary>Surrounding article context</summary>
                <blockquote>{item.context}</blockquote>
              </details>
            )}
            {item.extraction_error && <p className={styles.warning}>{item.extraction_error}</p>}

            <div className={styles.stanceRow}>
              <span className={stanceBadgeClass(item.predicted_stance)}>
                Model: {formatStanceLabel(item.predicted_stance)}
              </span>
              <span className={stanceBadgeClass(item.label)}>
                Proposed {item.dimension}: {formatStanceLabel(item.label)}
              </span>
              <span className={styles.metaPill}>{item.classification_method}</span>
            </div>
            <p className={styles.hint}>{item.stance_explanation}</p>

            <div className={styles.row}>
              {(["approved", "rejected"] as const).map(decision => (
                <button
                  type="button"
                  key={decision}
                  className={decision === "rejected" ? styles.secondary : ""}
                  disabled={busy || reason.trim().length < 5}
                  onClick={() =>
                    void act(async () => {
                      await api(`/admin/feedback/${item.id}/review`, "POST", { decision, reason }, token);
                      setReason("");
                      await load();
                    })
                  }
                >
                  {decision === "approved" ? "Approve" : "Reject"}
                </button>
              ))}
            </div>
          </article>
        ))}

        <details className={styles.audit}>
          <summary>Review history ({history.length})</summary>
          {history.map(item => (
            <div key={item.id}>
              <strong>{item.decision}</strong> — {item.reason}
              <br />
              <small>
                {item.feedback_id} · {new Date(item.created_at).toLocaleString()}
              </small>
            </div>
          ))}
        </details>
      </main>
    </div>
  );
}
