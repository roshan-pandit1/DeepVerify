"use client";

import { useState } from "react";
import Link from "next/link";
import { api } from "@/lib/investigation-api";
import styles from "@/components/InvestigationWorkspace.module.css";

type Metrics = { "precision@5": number; "ndcg@5": number; examples: number; assertions: number };
type Report = {
  report_id: string;
  dataset_id: string;
  dataset_version: string;
  partition: string;
  synthetic: boolean;
  model_id: string;
  seed: number;
  counts: { cases: number; evidence: number; groups: number };
  ranking: { status: string; baseline: Metrics | null; candidate: Metrics | null; promotion_gate_passed: boolean };
  limitations: string[];
};
type EvaluationData = {
  datasets: { id: string; name: string; version: string; state: string; synthetic: number }[];
  reports: Report[];
  promotion_decisions: { id: string; model_id: string; action: string; created_at: string }[];
  legacy_ranking_reports: unknown[];
};

export default function Evaluation() {
  const [token, setToken] = useState("");
  const [data, setData] = useState<EvaluationData | null>(null);
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);

  async function load() {
    setBusy(true);
    setError("");
    try {
      setData(await api<EvaluationData>("/admin/evaluations", "GET", undefined, token));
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

      <main style={{ maxWidth: 1000, margin: "0 auto", padding: "44px 32px 64px" }}>
        <span className={styles.eyebrow}>STAGE BENCHMARKS</span>
        <h1 style={{ fontSize: 34, fontWeight: 700, margin: "10px 0 12px" }}>
          Evidence quality &amp; ranking evaluation
        </h1>
        <p style={{ color: "#4c6057", lineHeight: 1.6, marginBottom: 24 }}>
          Relevance ranking, passage stance classification, article extraction, sufficiency, and citation support are
          measured independently across reviewed datasets.
        </p>

        <section className={styles.panel}>
          <label htmlFor="eval-admin-token">
            Administrator token
            <input
              id="eval-admin-token"
              type="password"
              autoComplete="off"
              value={token}
              onChange={e => setToken(e.target.value)}
            />
          </label>
          <p className={styles.hint}>Enter your administrator token to view benchmark datasets and evaluation reports.</p>
          <button type="button" disabled={busy || !token.trim()} onClick={() => void load()}>
            {busy ? "Loading…" : "Load evaluation reports"}
          </button>
        </section>

        {error && (
          <p className={styles.error} role="alert">
            {error}
          </p>
        )}

        {data && (
          <>
            <section className={styles.panel}>
              <h2>Datasets ({data.datasets.length})</h2>
              {data.datasets.map(d => (
                <p key={d.id}>
                  <strong>
                    {d.name} · v{d.version}
                  </strong>{" "}
                  — {d.state}
                  <br />
                  <small className={styles.hint}>{d.id}</small>
                </p>
              ))}
              {!data.datasets.length && <p className={styles.hint}>No reviewed datasets recorded yet.</p>}
            </section>

            {!data.reports.length && <p className={styles.hint}>No evaluation reports recorded yet.</p>}

            {data.reports.map(r => (
              <article key={r.report_id} className={styles.panel}>
                <span className={styles.eyebrow}>
                  {r.partition} partition · dataset v{r.dataset_version}
                </span>
                <h2 style={{ marginTop: 8 }}>Ranker: {r.model_id}</h2>
                <p>
                  {r.counts.cases} assertions · {r.counts.evidence} passages · {r.counts.groups} independent groups
                </p>
                <p className={styles.hint}>Dataset ID: {r.dataset_id}</p>

                <h3>Ranking metrics</h3>
                <p className={styles.hint}>{r.ranking.status}</p>
                <div style={{ overflowX: "auto" }}>
                  <table className="table">
                    <thead>
                      <tr>
                        <th>Ranker</th>
                        <th>Precision@5</th>
                        <th>NDCG@5</th>
                        <th>Examples</th>
                      </tr>
                    </thead>
                    <tbody>
                      {(
                        [
                          ["Baseline", r.ranking.baseline],
                          ["Candidate", r.ranking.candidate],
                        ] as const
                      ).map(([label, m]) => (
                        <tr key={label}>
                          <th>{label}</th>
                          <td>{m ? m["precision@5"].toFixed(3) : "Insufficient data"}</td>
                          <td>{m ? m["ndcg@5"].toFixed(3) : "Insufficient data"}</td>
                          <td>{m?.examples ?? 0}</td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>

                <p>
                  <strong>
                    {r.partition === "holdout"
                      ? "Holdout audit report"
                      : r.ranking.promotion_gate_passed
                        ? "Validation ranking gate passed"
                        : "Validation gate not passed — active model retained"}
                  </strong>
                </p>
                <details className={styles.audit}>
                  <summary>Full stage report JSON</summary>
                  <pre style={{ whiteSpace: "pre-wrap", overflowWrap: "anywhere", fontSize: 12 }}>
                    {JSON.stringify(r, null, 2)}
                  </pre>
                </details>
              </article>
            ))}

            <details className={styles.audit}>
              <summary>Promotion history ({data.promotion_decisions.length})</summary>
              {data.promotion_decisions.map(d => (
                <div key={d.id}>
                  <strong>{d.action}</strong> · {d.model_id} · {new Date(d.created_at).toLocaleString()}
                </div>
              ))}
            </details>
          </>
        )}
      </main>
    </div>
  );
}
